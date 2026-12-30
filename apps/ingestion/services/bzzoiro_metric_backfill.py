"""Resumable Bzzoiro backfill for the 3 historical API-Football missing metric cells.

Targets strictly:
- 2015-16: tackles (7 non-PL tracked competitions; PL already matches Bzzoiro 1:1)
- 2016-17: tackles (5 non-PL tracked competitions; PL already matches Bzzoiro 1:1)
- 2019-20: duels + duels_won (5 non-PL tracked competitions; PL already matches Bzzoiro 1:1)
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q

from apps.core.services import application_lock
from apps.football.models import (
    Competition,
    Fixture,
    PlayerFixture,
    PlayerFixtureMetric,
    Season,
)
from apps.ingestion.models import PlayerIdentityAlias, RawProviderPayload
from apps.ingestion.providers.base import ProviderRequestLimitReached
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.bzzoiro_patch import (
    HistoricalPlayerResolver,
    _norm,
    _retain_raw,
    _team_similarity,
)
from apps.rankings.models import RankingSnapshot
from apps.rankings.services.publish import publish
from apps.scoring.models import ScoringFormula
from apps.scoring.services.calculate import recompute_scores

logger = logging.getLogger(__name__)
SOURCE_PROVIDER = "bzzoiro"
QUOTA_RESERVE_DEFAULT = 500
BATCH_FIXTURE_SIZE = 100

TARGET_SPECS = {
    "2015-16": {
        "metric_group": "tackles",
        "correction_cutoff": datetime(2016, 7, 12, tzinfo=timezone.utc),
        "competitions": (
            ("140", "3", "284"),    # La Liga
            ("135", "4", "348"),    # Serie A
            ("78", "5", "218"),     # Bundesliga
            ("61", "6", "307"),     # Ligue 1
            ("2", "7", "258"),      # UEFA Champions League
            ("4", "66", "1415"),    # Euro 2016
            ("9", "67", "1133"),    # Copa America 2016
        ),
    },
    "2016-17": {
        "metric_group": "tackles",
        "correction_cutoff": datetime(2017, 6, 12, tzinfo=timezone.utc),
        "competitions": (
            ("140", "3", "285"),    # La Liga
            ("135", "4", "349"),    # Serie A
            ("78", "5", "219"),     # Bundesliga
            ("61", "6", "308"),     # Ligue 1
            ("2", "7", "259"),      # UEFA Champions League
        ),
    },
    "2019-20": {
        "metric_group": "duels",
        "correction_cutoff": datetime(2020, 8, 24, tzinfo=timezone.utc),
        "competitions": (
            ("140", "3", "288"),    # La Liga
            ("135", "4", "352"),    # Serie A
            ("78", "5", "222"),     # Bundesliga
            ("61", "6", "311"),     # Ligue 1
            ("2", "7", "262"),      # UEFA Champions League
        ),
    },
}


def _to_int(val):
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return int(Decimal(str(val)))
    except Exception:
        return None


def _get_cached_or_fetch(provider, resource_type, resource_id, fetch_fn, request_path):
    existing = (
        RawProviderPayload.objects.filter(
            provider=SOURCE_PROVIDER,
            resource_type=resource_type,
            provider_resource_id=str(resource_id),
        )
        .order_by("-pk")
        .first()
    )
    if existing is not None:
        return existing.payload, False
    payload = fetch_fn()
    _retain_raw(resource_type, str(resource_id), request_path, payload)
    return payload, True


def missing_fixtures_queryset(season_slug, af_comp_id, metric_group):
    """Finished, ingested api_football fixtures lacking the target metric."""
    min_rows = 5 if metric_group == "duels" else 1
    qs = Fixture.objects.filter(
        provider="api_football",
        competition_season__season__slug=season_slug,
        competition_season__competition__provider_id=af_comp_id,
        competition_season__competition__is_tracked=True,
        status=Fixture.Status.FINISHED,
        stats_ingested_at__isnull=False,
    ).select_related("home_team", "away_team", "competition_season__competition")
    return qs.annotate(
        target_cnt=Count(
            "playerfixture__metrics",
            filter=Q(
                playerfixture__metrics__metric_key=metric_group,
                playerfixture__metrics__is_available=True,
            ),
        )
    ).filter(target_cnt__lt=min_rows).order_by("starts_at", "pk")


def _match_event_for_fixture(fixture, bzz_events, used_ids):
    fdate = fixture.starts_at.date()
    hs, as_ = fixture.home_score, fixture.away_score

    def _candidates(dates_allowed):
        out = []
        for ev in bzz_events:
            bid = str(ev.get("id"))
            if bid in used_ids or ev.get("replaced_by"):
                continue
            if ev.get("home_score") != hs or ev.get("away_score") != as_:
                continue
            edate_str = str(ev.get("event_date") or "")[:10]
            if edate_str not in dates_allowed:
                continue
            same = _team_similarity(fixture.home_team.name, ev.get("home_team")) + _team_similarity(
                fixture.away_team.name, ev.get("away_team")
            )
            flip = _team_similarity(fixture.home_team.name, ev.get("away_team")) + _team_similarity(
                fixture.away_team.name, ev.get("home_team")
            )
            if same <= 0 or same < flip:
                continue
            out.append((same, bid, ev))
        return out

    cands = _candidates({fdate.isoformat()})
    if not cands:
        alt_dates = {(fdate - timedelta(days=1)).isoformat(), (fdate + timedelta(days=1)).isoformat()}
        cands = _candidates(alt_dates)
    if not cands:
        return None
    cands.sort(key=lambda item: (-item[0], item[1]))
    if len(cands) > 1 and cands[0][0] == cands[1][0]:
        return None
    return cands[0][1], cands[0][2]


def _af_stats(pf):
    mm = {}
    pass_denom = 0
    for m in pf.metrics.all():
        if not m.is_available:
            continue
        if m.metric_key == "passes" and m.denominator is not None:
            pass_denom = int(m.denominator)
        else:
            mm[m.metric_key] = int(m.value or 0)
    return (
        int(pf.minutes or 0),
        mm.get("goals", 0),
        mm.get("assists", 0),
        pass_denom,
        mm.get("accurate_passes", 0),
        mm.get("interceptions", 0),
        mm.get("shots_on_target", 0),
    )


def _bz_stats(row):
    return (
        int(row.get("minutes_played") or 0),
        int(row.get("goals") or 0),
        int(row.get("goal_assist") or 0),
        int(row.get("accurate_pass") or 0),
        int(row.get("interception") or 0),
        int(row.get("shots_on_target") or 0),
    )


def _match_unique_by_key(rem_bz, rem_af, bz_key_fn, af_key_fn):
    bz_by_k = defaultdict(list)
    for r in rem_bz:
        bz_by_k[bz_key_fn(r)].append(r)
    af_by_k = defaultdict(list)
    for pf in rem_af:
        af_by_k[af_key_fn(pf)].append(pf)
    pairs = []
    for k, blist in bz_by_k.items():
        alist = af_by_k.get(k)
        if alist and len(blist) == 1 and len(alist) == 1:
            pairs.append((blist[0], alist[0]))
    return pairs


def _has_nonzero_target(row, metric_group):
    if metric_group == "tackles":
        return (_to_int(row.get("total_tackle")) or 0) > 0
    dw = _to_int(row.get("duel_won")) or 0
    dl = _to_int(row.get("duel_lost")) or 0
    return (dw + dl) > 0


def match_fixture_players(
    af_fixture,
    af_pfs,
    ps_rows,
    bzz_home_id,
    bzz_pid_cache,
    *,
    metric_group,
    lineup_fetcher=None,
):
    """4-tier deterministic matcher returning ([(bz_row, pf)], tier_counts, unmatched_bz_rows)."""
    played_bz = [r for r in ps_rows if int(r.get("minutes_played") or 0) > 0]
    af_by_side = {"H": [], "A": []}
    for pf in af_pfs:
        side = "H" if pf.team_id == af_fixture.home_team_id else "A"
        af_by_side[side].append(pf)
    bz_by_side = {"H": [], "A": []}
    for r in played_bz:
        side = "H" if str(r.get("team_id")) == str(bzz_home_id) else "A"
        bz_by_side[side].append(r)

    af_stat_map = {pf.pk: _af_stats(pf) for pf in af_pfs}
    matched_all = []
    tier_counts = {"tier1": 0, "tier2": 0, "tier3": 0, "tier4": 0}
    unmatched_bz = []
    lineup_map = None
    lineup_attempted = False

    def _remove_pairs(rem_bz, rem_af, pairs, tier_key, record_cache=False):
        if not pairs:
            return rem_bz, rem_af
        used_bz = {id(r) for r, _ in pairs}
        used_af = {pf.pk for _, pf in pairs}
        for r, pf in pairs:
            matched_all.append((r, pf))
            tier_counts[tier_key] += 1
            if record_cache and r.get("player_id") is not None:
                bzz_pid_cache.setdefault(str(r["player_id"]), pf.player_id)
        return (
            [r for r in rem_bz if id(r) not in used_bz],
            [pf for pf in rem_af if pf.pk not in used_af],
        )

    for side in ("H", "A"):
        rem_bz = list(bz_by_side[side])
        rem_af = list(af_by_side[side])

        # Tier 1: known Bzzoiro player_id -> canonical player_id (alias or prior exact Tier 2 match)
        t1_pairs = []
        af_by_pid = {pf.player_id: pf for pf in rem_af}
        used_af_t1 = set()
        for r in rem_bz:
            bpid = str(r.get("player_id") or "")
            canon_pid = bzz_pid_cache.get(bpid)
            pf = af_by_pid.get(canon_pid) if canon_pid is not None else None
            if pf is not None and pf.pk not in used_af_t1:
                t1_pairs.append((r, pf))
                used_af_t1.add(pf.pk)
        rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t1_pairs, "tier1")

        # Tier 2a: exact Opta fingerprint with af passes.denominator == bzz accurate_pass
        t2a = _match_unique_by_key(
            rem_bz,
            rem_af,
            _bz_stats,
            lambda pf: (
                af_stat_map[pf.pk][0],
                af_stat_map[pf.pk][1],
                af_stat_map[pf.pk][2],
                af_stat_map[pf.pk][3],
                af_stat_map[pf.pk][5],
                af_stat_map[pf.pk][6],
            ),
        )
        rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t2a, "tier2", record_cache=True)

        # Tier 2b: exact Opta fingerprint with af accurate_passes == bzz accurate_pass
        t2b = _match_unique_by_key(
            rem_bz,
            rem_af,
            _bz_stats,
            lambda pf: (
                af_stat_map[pf.pk][0],
                af_stat_map[pf.pk][1],
                af_stat_map[pf.pk][2],
                af_stat_map[pf.pk][4],
                af_stat_map[pf.pk][5],
                af_stat_map[pf.pk][6],
            ),
        )
        rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t2b, "tier2", record_cache=True)

        # Tier 3a: relaxed unique match on (goals, assists, sot, int) with |dmin|<=2 and |dpass|<=2
        if rem_bz and rem_af:
            t3a = []
            used_af = set()
            for r in rem_bz:
                bm, bg, ba, bap, bint, bsot = _bz_stats(r)
                cands = []
                for pf in rem_af:
                    if pf.pk in used_af:
                        continue
                    am, ag, aa, apden, aap, aint, asot = af_stat_map[pf.pk]
                    if (bg, ba, bint, bsot) != (ag, aa, aint, asot):
                        continue
                    if abs(bm - am) <= 2 and min(abs(bap - apden), abs(bap - aap)) <= 2:
                        cands.append(pf)
                if len(cands) == 1:
                    t3a.append((r, cands[0]))
                    used_af.add(cands[0].pk)
            rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t3a, "tier3")

        # Tier 3b: unique remaining minute_played on that side
        if rem_bz and rem_af:
            t3b = _match_unique_by_key(
                rem_bz,
                rem_af,
                lambda r: int(r.get("minutes_played") or 0),
                lambda pf: af_stat_map[pf.pk][0],
            )
            rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t3b, "tier3")

        # Tier 4: on-demand lineups/ name match fallback ONLY when unmatched rows have nonzero target stat
        if rem_bz and rem_af and lineup_fetcher is not None and any(_has_nonzero_target(r, metric_group) for r in rem_bz):
            if not lineup_attempted:
                lineup_attempted = True
                lu_payload = lineup_fetcher()
                lineup_map = BzzoiroProvider._lineup_lookup(lu_payload) if lu_payload else {}
            if lineup_map:
                pool = [(pf.player, HistoricalPlayerResolver._player_names(pf.player)) for pf in rem_af]
                pf_by_pid = {pf.player_id: pf for pf in rem_af}
                t4 = []
                used_af = set()
                for r in rem_bz:
                    meta = lineup_map.get(str(r.get("player_id") or "")) or {}
                    cnames = {_norm(meta.get("name")), _norm(meta.get("short_name"))} - {""}
                    hit_pl = HistoricalPlayerResolver._match_in_pool(pool, cnames)
                    if hit_pl is not None and hit_pl.pk in pf_by_pid and hit_pl.pk not in used_af:
                        t4.append((r, pf_by_pid[hit_pl.pk]))
                        used_af.add(hit_pl.pk)
                        if r.get("player_id") is not None:
                            bzz_pid_cache.setdefault(str(r["player_id"]), hit_pl.pk)
                rem_bz, rem_af = _remove_pairs(rem_bz, rem_af, t4, "tier4")

        unmatched_bz.extend(rem_bz)

    return matched_all, tier_counts, unmatched_bz


def _build_metric_rows(pf, bz_row, bzz_id, metric_group):
    out = []
    if metric_group == "tackles":
        tackle = _to_int(bz_row.get("total_tackle"))
        if tackle is not None and tackle >= 0:
            out.append(
                PlayerFixtureMetric(
                    player_fixture_id=pf.pk,
                    metric_key="tackles",
                    value=Decimal(tackle),
                    numerator=None,
                    denominator=None,
                    is_available=True,
                    source_type_id=f"bzzoiro_metric_backfill:{bzz_id}:tackles",
                )
            )
    elif metric_group == "duels":
        dw = _to_int(bz_row.get("duel_won"))
        dl = _to_int(bz_row.get("duel_lost"))
        if dw is not None and dl is not None and dw >= 0 and dl >= 0:
            tot = dw + dl
            out.append(
                PlayerFixtureMetric(
                    player_fixture_id=pf.pk,
                    metric_key="duels",
                    value=Decimal(tot),
                    numerator=Decimal(dw) if tot > 0 else None,
                    denominator=Decimal(tot) if tot > 0 else None,
                    is_available=True,
                    source_type_id=f"bzzoiro_metric_backfill:{bzz_id}:duels",
                )
            )
            out.append(
                PlayerFixtureMetric(
                    player_fixture_id=pf.pk,
                    metric_key="duels_won",
                    value=Decimal(dw),
                    numerator=None,
                    denominator=None,
                    is_available=True,
                    source_type_id=f"bzzoiro_metric_backfill:{bzz_id}:duels_won",
                )
            )
    return out


def _flush_metrics(rows):
    if not rows:
        return 0
    with transaction.atomic():
        PlayerFixtureMetric.objects.bulk_create(
            rows,
            batch_size=2000,
            update_conflicts=True,
            unique_fields=["player_fixture", "metric_key"],
            update_fields=["value", "numerator", "denominator", "is_available", "source_type_id", "updated_at"],
        )
    count = len(rows)
    rows.clear()
    return count


def dry_run_summary(seasons):
    lines = []
    grand_total = 0
    for slug in seasons:
        spec = TARGET_SPECS[slug]
        mgroup = spec["metric_group"]
        season_tot = 0
        comp_parts = []
        for af_cid, bzz_lid, bzz_sid in spec["competitions"]:
            cnt = missing_fixtures_queryset(slug, af_cid, mgroup).count()
            season_tot += cnt
            comp_parts.append(f"af:{af_cid}->{bzz_lid}:{bzz_sid}={cnt}")
        grand_total += season_tot
        lines.append({"season": slug, "metric": mgroup, "missing": season_tot, "details": comp_parts})
    return {"total_missing": grand_total, "seasons": lines}


def run_backfill(provider, seasons, *, stdout=None):
    """Fetch & upsert missing target metrics resumable batch-by-batch."""
    provider.quota_reserve = min(getattr(provider, "quota_reserve", 0) or QUOTA_RESERVE_DEFAULT, QUOTA_RESERVE_DEFAULT)
    if getattr(provider, "quota_reserve", 0) == 0:
        provider.quota_reserve = QUOTA_RESERVE_DEFAULT

    bzz_pid_cache = {
        row.alias_player.provider_id: row.canonical_player_id
        for row in PlayerIdentityAlias.objects.filter(alias_player__provider=SOURCE_PROVIDER).select_related("alias_player")
    }

    stats = {
        "seasons": {},
        "requests_made": 0,
        "quota_stopped": False,
        "metrics_upserted": 0,
    }

    def _log(msg):
        if stdout is not None:
            stdout.write(msg + "\n")

    try:
        for slug in seasons:
            spec = TARGET_SPECS[slug]
            mgroup = spec["metric_group"]
            s_stat = {
                "metric": mgroup,
                "missing_fixtures": 0,
                "event_matched": 0,
                "event_unmatched": 0,
                "players_total": 0,
                "players_matched": 0,
                "tiers": {"tier1": 0, "tier2": 0, "tier3": 0, "tier4": 0},
                "metrics_upserted": 0,
            }
            stats["seasons"][slug] = s_stat
            pending = []
            since_flush = 0

            for af_cid, bzz_lid, bzz_sid in spec["competitions"]:
                fixtures = list(missing_fixtures_queryset(slug, af_cid, mgroup))
                if not fixtures:
                    continue
                s_stat["missing_fixtures"] += len(fixtures)
                events_key = f"{bzz_lid}:{bzz_sid}"
                events_payload, _ = _get_cached_or_fetch(
                    provider,
                    "historical_metric_events",
                    events_key,
                    lambda lid=bzz_lid, sid=bzz_sid: provider._all("events/", {"league_id": lid, "season_id": sid}),
                    f"events/?league_id={bzz_lid}&season_id={bzz_sid}",
                )
                bzz_events = events_payload if isinstance(events_payload, list) else (events_payload.get("results") or [])
                used_event_ids = set()
                comp_matched = 0
                comp_unmatched = 0

                for fixture in fixtures:
                    ev_match = _match_event_for_fixture(fixture, bzz_events, used_event_ids)
                    if ev_match is None:
                        s_stat["event_unmatched"] += 1
                        comp_unmatched += 1
                        continue
                    bzz_id, event = ev_match
                    used_event_ids.add(bzz_id)
                    s_stat["event_matched"] += 1
                    comp_matched += 1

                    ps_payload, _ = _get_cached_or_fetch(
                        provider,
                        "historical_metric_ps",
                        bzz_id,
                        lambda eid=bzz_id: provider._request(f"events/{eid}/player-stats/"),
                        f"events/{bzz_id}/player-stats/",
                    )
                    ps_rows = (ps_payload or {}).get("player_stats") or []
                    af_pfs = list(
                        PlayerFixture.objects.filter(fixture=fixture)
                        .select_related("player")
                        .prefetch_related("metrics")
                    )

                    def _fetch_lineup(eid=bzz_id):
                        lu_p, _ = _get_cached_or_fetch(
                            provider,
                            "historical_metric_lineups",
                            eid,
                            lambda x=eid: provider._request(f"events/{x}/lineups/"),
                            f"events/{eid}/lineups/",
                        )
                        return lu_p

                    pairs, tcounts, unmatched = match_fixture_players(
                        fixture,
                        af_pfs,
                        ps_rows,
                        event.get("home_team_id"),
                        bzz_pid_cache,
                        metric_group=mgroup,
                        lineup_fetcher=_fetch_lineup,
                    )
                    s_stat["players_matched"] += len(pairs)
                    s_stat["players_total"] += len(pairs) + len(unmatched)
                    for tk, tv in tcounts.items():
                        s_stat["tiers"][tk] += tv

                    for bz_row, pf in pairs:
                        pending.extend(_build_metric_rows(pf, bz_row, bzz_id, mgroup))

                    since_flush += 1
                    if since_flush >= BATCH_FIXTURE_SIZE:
                        flushed = _flush_metrics(pending)
                        s_stat["metrics_upserted"] += flushed
                        stats["metrics_upserted"] += flushed
                        since_flush = 0

                if pending:
                    flushed = _flush_metrics(pending)
                    s_stat["metrics_upserted"] += flushed
                    stats["metrics_upserted"] += flushed
                    since_flush = 0
                _log(
                    f"  {slug} af:{af_cid} (bzz:{bzz_lid}:{bzz_sid}): "
                    f"matched={comp_matched}/{len(fixtures)} (unmatched={comp_unmatched}), "
                    f"requests_made={getattr(provider, 'requests_made', 0)}, "
                    f"quota_remaining={getattr(provider, 'quota_remaining', None)}"
                )
    except ProviderRequestLimitReached as exc:
        if pending:
            flushed = _flush_metrics(pending)
            s_stat["metrics_upserted"] += flushed
            stats["metrics_upserted"] += flushed
        stats["quota_stopped"] = True
        stats["stop_reason"] = str(exc)
        _log(f"Paused cleanly on quota/budget guard: {exc}")

    stats["requests_made"] = getattr(provider, "requests_made", 0)
    stats["quota_remaining"] = getattr(provider, "quota_remaining", None)
    return stats


def _domestic_metric_coverage(season, metric_key):
    leagues = list(
        Competition.objects.filter(
            competitionseason__season=season,
            competition_type=Competition.Type.DOMESTIC_LEAGUE,
            participant_type=Competition.Participants.CLUB,
            is_tracked=True,
        ).distinct()
    )
    if not leagues:
        return 0.0, 0, 0
    ok = 0
    for comp in leagues:
        tot_pf = PlayerFixture.objects.filter(
            fixture__competition_season__season=season,
            fixture__competition_season__competition=comp,
            fixture__status=Fixture.Status.FINISHED,
            fixture__stats_ingested_at__isnull=False,
        ).count()
        if tot_pf == 0:
            continue
        m_pf = PlayerFixtureMetric.objects.filter(
            player_fixture__fixture__competition_season__season=season,
            player_fixture__fixture__competition_season__competition=comp,
            player_fixture__fixture__status=Fixture.Status.FINISHED,
            player_fixture__fixture__stats_ingested_at__isnull=False,
            metric_key=metric_key,
            is_available=True,
        ).count()
        if (m_pf / tot_pf) >= 0.01:
            ok += 1
    return ok / len(leagues), ok, len(leagues)


def publish_backfilled_seasons(seasons, *, formula_version="4.0", stdout=None):
    """Publish additive immutable v4.0 snapshots once domestic league coverage >= 80%."""
    formula = ScoringFormula.objects.filter(version=formula_version).first()
    if formula is None:
        raise ValidationError(f"Formula v{formula_version} does not exist")

    published = []
    with application_lock("season_backfill") as acquired:
        if not acquired:
            raise ValidationError("Archive backfill or weekly replay owns the shared lock")

        for slug in seasons:
            spec = TARGET_SPECS[slug]
            season = Season.objects.get(slug=slug)
            mgroup = spec["metric_group"]
            ratio, ok, tot = _domestic_metric_coverage(season, mgroup)
            if ratio < 0.80:
                raise ValidationError(
                    f"{slug} domestic coverage for '{mgroup}' is only {ok}/{tot} ({ratio*100:.1f}% < 80%)"
                )

            cutoff = spec["correction_cutoff"]
            existing = RankingSnapshot.objects.filter(
                season=season, formula=formula, cutoff_at=cutoff, is_public=True
            ).first()
            if existing is not None:
                published.append({"season": slug, "snapshot_id": existing.pk, "skipped": True, "coverage": f"{ok}/{tot}"})
                continue

            base_snap = (
                RankingSnapshot.objects.filter(season=season, is_public=True)
                .order_by("-cutoff_at", "-published_at", "-pk")
                .first()
            )
            allow_unavail = (base_snap.coverage_summary or {}).get("policy") == "covered_matches" if base_snap else True
            with transaction.atomic():
                recompute_scores(season, formula, cutoff)
                snap = publish(season, formula, cutoff, allow_unavailable=allow_unavail)
            published.append({"season": slug, "snapshot_id": snap.pk, "skipped": False, "coverage": f"{ok}/{tot}"})
            if stdout is not None:
                stdout.write(
                    f"  {slug}: published v{formula_version} snapshot {snap.pk} "
                    f"(domestic {mgroup} {ok}/{tot}, entries={snap.entries.count()})\n"
                )

        if any(not item["skipped"] for item in published):
            cache.clear()
    return published
