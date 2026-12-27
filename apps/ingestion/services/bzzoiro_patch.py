"""Audited Bzzoiro historical patch for the 34 real missing API-Football fixtures."""
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone as dj_timezone

from apps.core.services import application_lock
from apps.football.models import (
    Fixture,
    Player,
    PlayerFixture,
    PlayerFixtureMetric,
    PlayerTeamSeason,
    Position,
    Season,
)
from apps.ingestion.models import FixtureStatReconstruction, PlayerIdentityAlias, RawProviderPayload
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.providers.positions import normalize_position
from apps.ingestion.services.positions import award_positions
from apps.rankings.models import RankingSnapshot
from apps.rankings.services.publish import publish
from apps.rankings.services.queries import latest_snapshot
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.elo import rebuild_elo

RECONSTRUCTION_VERSION = "bzzoiro-historical-patch-v1"
SOURCE_PROVIDER = "bzzoiro"

# Fixed audited scope: 5 missing Top-5 domestic league fixtures that exist on Bzzoiro.
# (api_football_fixture_id, bzzoiro_event_id)
DOMESTIC_FIXTURE_PAIRS = (
    ("192343", "386089"),  # 2015/16 PL 2015-09-12 Man Utd 3-1 Liverpool
    ("203365", "381045"),  # 2015/16 La Liga 2015-09-13 Malaga 0-0 Eibar
    ("27411", "332171"),   # 2018/19 La Liga 2019-03-17 Eibar 1-2 Valladolid
    ("29264", "337288"),   # 2018/19 Serie A 2019-03-17 Genoa 2-0 Juventus
    ("2796", "330761"),    # 2018/19 Bundesliga 2019-05-04 Bayern 3-1 Hannover 96
)

UCL_2017_18_STAGES = ("8th Finals", "Quarter-finals", "Semi-finals", "Final")
DOMESTIC_LEAGUE_NAMES = frozenset({"Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1"})

# Strictly after each season's latest existing snapshot cutoff (23:59:59.999999Z)
# so published snapshots remain immutable and the new correction becomes canonical.
CORRECTION_CUTOFFS = {
    "2015-16": datetime(2016, 7, 11, tzinfo=timezone.utc),
    "2017-18": datetime(2018, 7, 16, tzinfo=timezone.utc),
    "2018-19": datetime(2019, 7, 20, tzinfo=timezone.utc),
}

# Keep historical api_football seasons on their existing core metric schema;
# full 65-field Bzzoiro payloads remain preserved in RawProviderPayload.
CORE_API_FOOTBALL_METRICS = frozenset({
    "goals",
    "assists",
    "shots",
    "shots_on_target",
    "key_passes",
    "successful_dribbles",
    "dribble_attempts",
    "duels",
    "duels_won",
    "accurate_passes",
    "passes",
    "interceptions",
    "tackles",
    "saves",
    "goals_conceded",
    "penalties_saved",
})

TEAM_STOPWORDS = frozenset({
    "fc", "cf", "ac", "as", "sc", "cd", "ud", "rc", "rcd", "ss", "us", "ogc",
    "afc", "kv", "sk", "fk", "nk", "bc", "sv", "tsg", "vfl", "vfb", "fsv",
    "1", "04", "05", "96", "de", "real",
})


def _norm(value):
    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", ascii_text.casefold()).strip()


def _team_similarity(name_a, name_b):
    ta = set(_norm(name_a).split())
    tb = set(_norm(name_b).split())
    ta_core = ta - TEAM_STOPWORDS
    tb_core = tb - TEAM_STOPWORDS
    if ta_core and tb_core and (ta_core & tb_core):
        return len(ta_core & tb_core) / max(len(ta_core), len(tb_core))
    return len(ta & tb) / max(len(ta), len(tb), 1)


def _payload_digest(payload):
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _decimal_str(value):
    return str(value) if value is not None else None


def _retain_raw(resource_type, resource_id, request_path, payload):
    digest = _payload_digest(payload)
    existing = RawProviderPayload.objects.filter(
        provider=SOURCE_PROVIDER,
        resource_type=resource_type,
        provider_resource_id=str(resource_id),
        payload_sha256=digest,
    ).order_by("pk").first()
    if existing:
        return existing
    return RawProviderPayload.objects.create(
        provider=SOURCE_PROVIDER,
        resource_type=resource_type,
        provider_resource_id=str(resource_id),
        request_path=request_path,
        payload=payload,
        payload_sha256=digest,
        http_status=200,
    )


def _available_minutes(event):
    raw_status = str(event.get("status") or "").strip().lower()
    if raw_status == "aet" or event.get("extra_time_score") is not None:
        return 120
    return 90


def _validate_event_alignment(fixture, event, bzz_id):
    event_date = str(event.get("event_date") or "")[:10]
    fixture_date = fixture.starts_at.date().isoformat()
    if event_date != fixture_date:
        raise ValidationError(
            f"Date mismatch for api_football:{fixture.provider_id} ({fixture_date}) vs bzzoiro:{bzz_id} ({event_date})"
        )
    if (fixture.home_score, fixture.away_score) != (event.get("home_score"), event.get("away_score")):
        raise ValidationError(
            f"Score mismatch for api_football:{fixture.provider_id} "
            f"({fixture.home_score}-{fixture.away_score}) vs bzzoiro:{bzz_id} "
            f"({event.get('home_score')}-{event.get('away_score')})"
        )
    same_side = _team_similarity(fixture.home_team.name, event.get("home_team")) + _team_similarity(
        fixture.away_team.name, event.get("away_team")
    )
    flipped_side = _team_similarity(fixture.home_team.name, event.get("away_team")) + _team_similarity(
        fixture.away_team.name, event.get("home_team")
    )
    if same_side < flipped_side or same_side == 0:
        raise ValidationError(
            f"Team/side mismatch for api_football:{fixture.provider_id} "
            f"({fixture.home_team.name} vs {fixture.away_team.name}) vs bzzoiro:{bzz_id} "
            f"({event.get('home_team')} vs {event.get('away_team')})"
        )


def discover_target_pairs(provider):
    """Return all 34 validated (Fixture, bzz_id, event_dict) tuples."""
    s17 = Season.objects.get(slug="2017-18")
    ko_fixtures = list(
        Fixture.objects.filter(
            provider="api_football",
            competition_season__season=s17,
            competition_season__competition__provider_id="2",
            stage_name__in=UCL_2017_18_STAGES,
        )
        .select_related("home_team", "away_team", "competition_season__season", "competition_season__competition")
        .order_by("starts_at", "provider_id")
    )
    dom_ids = [api_id for api_id, _ in DOMESTIC_FIXTURE_PAIRS]
    dom_by_id = {
        f.provider_id: f
        for f in Fixture.objects.filter(provider="api_football", provider_id__in=dom_ids).select_related(
            "home_team", "away_team", "competition_season__season", "competition_season__competition"
        )
    }
    missing_dom = sorted(set(dom_ids) - set(dom_by_id))
    if missing_dom:
        raise ValidationError(f"Missing target domestic API-Football fixtures: {missing_dom}")
    if len(ko_fixtures) != 29:
        raise ValidationError(f"Expected 29 2017/18 UCL knockout fixtures, found {len(ko_fixtures)}")

    ko_payload = provider._request(
        "events/",
        {
            "league_id": "7",
            "season_id": "260",
            "date_from": "2018-02-01",
            "date_to": "2018-06-01",
            "limit": 100,
        },
    )
    if ko_payload.get("next") is not None:
        raise ValidationError("Unexpected pagination in 2017/18 UCL knockout event query")
    bzz_ko = [row for row in (ko_payload.get("results") or []) if not row.get("replaced_by")]

    pairs = []
    used_bzz_ids = set()
    for fixture in ko_fixtures:
        fdate = fixture.starts_at.date().isoformat()
        candidates = [
            ev
            for ev in bzz_ko
            if str(ev.get("event_date") or "")[:10] == fdate
            and ev.get("home_score") == fixture.home_score
            and ev.get("away_score") == fixture.away_score
            and str(ev.get("id")) not in used_bzz_ids
        ]
        if not candidates:
            raise ValidationError(
                f"No Bzzoiro match for api_football:{fixture.provider_id} "
                f"({fdate} {fixture.home_team.name} {fixture.home_score}-{fixture.away_score} {fixture.away_team.name})"
            )
        candidates.sort(
            key=lambda ev: (
                -(
                    _team_similarity(fixture.home_team.name, ev.get("home_team"))
                    + _team_similarity(fixture.away_team.name, ev.get("away_team"))
                ),
                str(ev.get("id")),
            )
        )
        best = candidates[0]
        if len(candidates) > 1:
            best_score = _team_similarity(fixture.home_team.name, best.get("home_team")) + _team_similarity(
                fixture.away_team.name, best.get("away_team")
            )
            second_score = _team_similarity(fixture.home_team.name, candidates[1].get("home_team")) + _team_similarity(
                fixture.away_team.name, candidates[1].get("away_team")
            )
            if best_score == second_score:
                raise ValidationError(f"Ambiguous Bzzoiro matches for api_football:{fixture.provider_id}")
        bzz_id = str(best["id"])
        _validate_event_alignment(fixture, best, bzz_id)
        used_bzz_ids.add(bzz_id)
        pairs.append((fixture, bzz_id, best))

    for api_id, bzz_id in DOMESTIC_FIXTURE_PAIRS:
        fixture = dom_by_id[api_id]
        event = provider._request(f"events/{bzz_id}/")
        if event.get("replaced_by"):
            raise ValidationError(f"Domestic Bzzoiro event {bzz_id} is marked replaced_by={event['replaced_by']}")
        _validate_event_alignment(fixture, event, bzz_id)
        pairs.append((fixture, str(bzz_id), event))

    return pairs


class HistoricalPlayerResolver:
    """Resolve Bzzoiro participants deterministically to canonical api_football Players."""

    def __init__(self):
        self._bzz_aliases = {
            row.alias_player.provider_id: row.canonical_player
            for row in PlayerIdentityAlias.objects.filter(alias_player__provider=SOURCE_PROVIDER).select_related(
                "alias_player", "canonical_player"
            )
        }
        self._api_aliases = {
            row.alias_player.provider_id: row.canonical_player
            for row in PlayerIdentityAlias.objects.filter(alias_player__provider="api_football").select_related(
                "alias_player", "canonical_player"
            )
        }
        self._lineup_pools = {}
        self._team_season_pools = {}

    @staticmethod
    def _player_names(player, extra_name=None):
        names = set()
        for raw in (player.name, player.common_name, f"{player.first_name or ''} {player.last_name or ''}", extra_name):
            norm = _norm(raw)
            if norm:
                names.add(norm)
        return names

    def _retained_lineup_pool(self, fixture, api_team):
        key = (fixture.pk, api_team.pk)
        if key in self._lineup_pools:
            return self._lineup_pools[key]
        raw = (
            RawProviderPayload.objects.filter(
                provider="api_football",
                resource_type="fixture",
                provider_resource_id=fixture.provider_id,
            )
            .order_by("-pk")
            .first()
        )
        lineups = ((raw.payload or {}).get("fixture") or {}).get("lineups") if raw else None
        if not lineups:
            self._lineup_pools[key] = None
            return None
        side = next((item for item in lineups if str((item.get("team") or {}).get("id")) == api_team.provider_id), None)
        if side is None:
            self._lineup_pools[key] = None
            return None
        entries = []
        raw_ids = []
        for grp in ("startXI", "substitutes"):
            for item in side.get(grp) or []:
                pdata = item.get("player") or {}
                pid = pdata.get("id")
                if pid is not None and str(pid) != "0":
                    raw_ids.append(str(pid))
                    entries.append((str(pid), pdata.get("name") or ""))
        db_players = {
            pl.provider_id: pl
            for pl in Player.objects.filter(provider="api_football", provider_id__in=raw_ids)
        }
        pool = []
        seen_pks = set()
        for pid, lineup_name in entries:
            player = self._api_aliases.get(pid) or db_players.get(pid)
            if player is None or player.pk in seen_pks:
                continue
            seen_pks.add(player.pk)
            pool.append((player, self._player_names(player, extra_name=lineup_name)))
        self._lineup_pools[key] = pool
        return pool

    def _team_season_pool(self, api_team, season):
        key = (api_team.pk, season.pk)
        if key not in self._team_season_pools:
            pids = set(
                PlayerTeamSeason.objects.filter(team=api_team, season=season).values_list("player_id", flat=True)
            )
            pids.update(
                PlayerFixture.objects.filter(
                    team=api_team,
                    fixture__competition_season__season=season,
                ).values_list("player_id", flat=True)
            )
            self._team_season_pools[key] = [
                (pl, self._player_names(pl))
                for pl in Player.objects.filter(pk__in=pids, provider="api_football")
            ]
        return self._team_season_pools[key]

    @staticmethod
    def _match_in_pool(pool, candidate_names, *, birth_date=None):
        if not pool:
            return None
        if birth_date:
            dob_hits = [pl for pl, _ in pool if pl.birth_date == birth_date]
            if len(dob_hits) == 1:
                return dob_hits[0]
        if not candidate_names:
            return None

        # Rule 1: Exact normalized name OR identical token set ("Son Heung-min" <-> "Heung-min Son").
        cand_token_sets = {frozenset(n.split()) for n in candidate_names if n}
        exact_hits = []
        for pl, pnames in pool:
            if (candidate_names & pnames) or any(frozenset(pn.split()) in cand_token_sets for pn in pnames):
                exact_hits.append(pl)
        if len(exact_hits) == 1:
            return exact_hits[0]

        # Rule 2: Exact (surname, first_initial) ("Fabian Frei" <-> "F. Frei").
        cand_si = {(n.split()[-1], n.split()[0][0]) for n in candidate_names if len(n.split()) >= 2}
        if cand_si:
            si_hits = []
            for pl, pnames in pool:
                p_si = {(pn.split()[-1], pn.split()[0][0]) for pn in pnames if len(pn.split()) >= 2}
                if cand_si & p_si:
                    si_hits.append(pl)
            if len(si_hits) == 1:
                return si_hits[0]

        # Rule 3: Unique surname (len >= 4) OR unique first/common token (len >= 4)
        # ("Majeed Waris" <-> "A. Waris", "Saúl Berjón" <-> "Saúl", "Antoñito Regal" <-> "Antoñito").
        cand_last = {n.split()[-1] for n in candidate_names if len(n.split()[-1]) >= 4}
        if cand_last:
            last_hits = [
                pl for pl, pnames in pool if any(pn.split()[-1] in cand_last for pn in pnames if pn)
            ]
            if len(last_hits) == 1:
                return last_hits[0]

        cand_first = {n.split()[0] for n in candidate_names if len(n.split()[0]) >= 4}
        if cand_first:
            first_hits = [
                pl
                for pl, pnames in pool
                if any(pn.split()[0] in cand_first for pn in pnames if pn)
            ]
            if len(first_hits) == 1:
                return first_hits[0]

        return None

    def resolve(self, fixture, api_team, bzz_player_id, meta):
        bpid = str(bzz_player_id)
        if bpid in self._bzz_aliases:
            return self._bzz_aliases[bpid]

        candidate_names = {_norm(meta.get("name")), _norm(meta.get("short_name"))} - {""}
        lineup_pool = self._retained_lineup_pool(fixture, api_team)
        if lineup_pool is not None:
            hit = self._match_in_pool(lineup_pool, candidate_names)
            if hit is not None:
                return hit

        ts_pool = self._team_season_pool(api_team, fixture.competition_season.season)
        return self._match_in_pool(ts_pool, candidate_names)


def stage_bzzoiro_patch(provider, *, stage=False, pairs=None, expected_count=34):
    """Validate (and optionally stage) Bzzoiro evidence for the target historical fixtures."""
    if pairs is None:
        pairs = discover_target_pairs(provider)
    if expected_count is not None and len(pairs) != expected_count:
        raise ValidationError(f"Expected {expected_count} fixture pairs, got {len(pairs)}")

    resolver = HistoricalPlayerResolver()
    staged_items = []
    unresolved = []
    all_resolved_ids = set()

    for fixture, bzz_id, event in pairs:
        bzz_id = str(bzz_id)
        ps_payload = provider._request(f"events/{bzz_id}/player-stats/")
        lu_payload = provider._request(f"events/{bzz_id}/lineups/")
        lineup_map = BzzoiroProvider._lineup_lookup(lu_payload)
        bzz_home_id = str(event["home_team_id"])
        bzz_away_id = str(event["away_team_id"])
        avail_min = _available_minutes(event)

        participants = []
        seen_player_ids = set()
        teams_seen = set()
        for row in (ps_payload or {}).get("player_stats") or []:
            raw_minutes = int(row.get("minutes_played") or 0)
            if raw_minutes <= 0:
                continue
            btid = str(row.get("team_id"))
            if btid == bzz_home_id:
                team_side = "home"
                api_team = fixture.home_team
            elif btid == bzz_away_id:
                team_side = "away"
                api_team = fixture.away_team
            else:
                raise ValidationError(
                    f"Participant team {btid} is not in Bzzoiro event {bzz_id} ({bzz_home_id}, {bzz_away_id})"
                )

            bpid = str(row["player_id"])
            meta = lineup_map.get(bpid) or {}
            player = resolver.resolve(fixture, api_team, bpid, meta)
            if player is None:
                unresolved.append(
                    {
                        "season": fixture.competition_season.season.name,
                        "api_fixture_id": fixture.provider_id,
                        "bzzoiro_event_id": bzz_id,
                        "team": api_team.name,
                        "bzzoiro_player_id": bpid,
                        "name": meta.get("name"),
                        "short_name": meta.get("short_name"),
                    }
                )
                continue
            if player.pk in seen_player_ids:
                raise ValidationError(
                    f"Duplicate canonical player {player.name} (pk={player.pk}) in fixture api_football:{fixture.provider_id}"
                )
            seen_player_ids.add(player.pk)
            all_resolved_ids.add(player.pk)
            teams_seen.add(team_side)

            raw_metrics = provider._metrics(row)
            metrics = [
                {
                    "key": metric.key,
                    "value": _decimal_str(metric.value),
                    "numerator": _decimal_str(metric.numerator),
                    "denominator": _decimal_str(metric.denominator),
                    "available": bool(metric.available),
                }
                for metric in raw_metrics
                if metric.key in CORE_API_FOOTBALL_METRICS
            ]
            participants.append(
                {
                    "player_id": player.pk,
                    "player_provider_id": player.provider_id,
                    "bzzoiro_player_id": bpid,
                    "team_side": team_side,
                    "position": meta.get("position") or None,
                    "started": bool(meta.get("started", False)),
                    "minutes": min(raw_minutes, avail_min),
                    "metrics": metrics,
                }
            )

        if teams_seen != {"home", "away"} or len(participants) < 22:
            if not unresolved:
                raise ValidationError(
                    f"Incomplete Bzzoiro player coverage for api_football:{fixture.provider_id} / bzzoiro:{bzz_id}: "
                    f"teams={sorted(teams_seen)}, rows={len(participants)}"
                )

        normalized = {
            "api_football_fixture_id": fixture.provider_id,
            "bzzoiro_event_id": bzz_id,
            "season_slug": fixture.competition_season.season.slug,
            "date": fixture.starts_at.date().isoformat(),
            "home_score": fixture.home_score,
            "away_score": fixture.away_score,
            "available_minutes": avail_min,
            "participants": sorted(participants, key=lambda item: (item["team_side"], item["player_id"])),
            "verification": {
                "player_rows": len(participants),
                "teams_covered": sorted(teams_seen),
                "core_metrics_filter": sorted(CORE_API_FOOTBALL_METRICS),
                "complete": True,
            },
        }
        raw_bundle = {"event": event, "player_stats": ps_payload, "lineups": lu_payload}
        staged_items.append((fixture, bzz_id, normalized, raw_bundle))

    if unresolved:
        sample = "; ".join(
            f"{u['name']} ({u['team']}, bzz:{u['bzzoiro_player_id']}, fix:{u['api_fixture_id']})"
            for u in unresolved[:15]
        )
        raise ValidationError(f"{len(unresolved)} Bzzoiro player identities unresolved: {sample}")

    profiles = award_positions(all_resolved_ids, reviewed=True)
    unknown_profiles = sorted(
        f"pk={pid}" for pid, info in profiles.items() if info["position"] == Position.UNKNOWN
    )
    if unknown_profiles:
        raise ValidationError(
            f"{len(unknown_profiles)} resolved players have UNKNOWN position profile: {', '.join(unknown_profiles[:15])}"
        )

    if stage:
        with transaction.atomic():
            for fixture, bzz_id, normalized, raw_bundle in staged_items:
                digest = _payload_digest(normalized)
                existing = FixtureStatReconstruction.objects.filter(
                    version=RECONSTRUCTION_VERSION,
                    fixture=fixture,
                ).first()
                if existing and existing.status == FixtureStatReconstruction.Status.APPLIED:
                    continue
                if existing and existing.payload_sha256 != digest:
                    raise ValidationError(
                        f"Staged evidence changed for fixture api_football:{fixture.provider_id}; bump reconstruction version"
                    )
                raw = _retain_raw(
                    "historical_patch_fixture",
                    bzz_id,
                    f"events/{bzz_id};events/{bzz_id}/player-stats/;events/{bzz_id}/lineups/",
                    raw_bundle,
                )
                FixtureStatReconstruction.objects.update_or_create(
                    version=RECONSTRUCTION_VERSION,
                    fixture=fixture,
                    defaults={
                        "source_provider": SOURCE_PROVIDER,
                        "source_fixture_id": bzz_id,
                        "status": FixtureStatReconstruction.Status.VERIFIED,
                        "normalized_payload": normalized,
                        "verification": normalized["verification"],
                        "payload_sha256": digest,
                        "raw_payload_ids": [raw.pk],
                    },
                )

    seasons = sorted({item[0].competition_season.season.slug for item in staged_items})
    return {
        "fixtures": len(staged_items),
        "player_rows": sum(len(item[2]["participants"]) for item in staged_items),
        "unique_players": len(all_resolved_ids),
        "seasons": seasons,
        "staged": stage,
        "requests_made": getattr(provider, "requests_made", None),
    }


def apply_bzzoiro_patch(*, publish_corrections=True, expected_count=34):
    """Apply staged VERIFIED reconstructions and publish additive season corrections."""
    with application_lock("season_backfill") as acquired:
        if not acquired:
            raise ValidationError("Archive backfill or weekly replay owns the shared lock")

        snapshots_published = []
        applied_fixtures = 0
        applied_rows = 0
        affected_seasons = {}

        with transaction.atomic():
            rows = list(
                FixtureStatReconstruction.objects.filter(version=RECONSTRUCTION_VERSION)
                .select_related(
                    "fixture__home_team",
                    "fixture__away_team",
                    "fixture__competition_season__season",
                    "fixture__competition_season__competition",
                )
                .order_by("fixture__starts_at", "pk")
            )
            if expected_count is not None and len(rows) != expected_count:
                raise ValidationError(
                    f"Expected {expected_count} staged reconstructions for {RECONSTRUCTION_VERSION}, found {len(rows)}"
                )

            now = dj_timezone.now()
            for row in rows:
                digest = _payload_digest(row.normalized_payload)
                if row.payload_sha256 != digest:
                    raise ValidationError(
                        f"Checksum mismatch on FixtureStatReconstruction pk={row.pk} (fixture {row.fixture.provider_id})"
                    )
                season = row.fixture.competition_season.season
                affected_seasons[season.slug] = season
                if row.status == FixtureStatReconstruction.Status.APPLIED:
                    continue
                if row.status != FixtureStatReconstruction.Status.VERIFIED:
                    raise ValidationError(
                        f"Reconstruction pk={row.pk} has non-verified status {row.status}"
                    )
                fixture = row.fixture
                if fixture.stats_ingested_at is not None:
                    raise ValidationError(
                        f"Fixture api_football:{fixture.provider_id} already has stats_ingested_at set"
                    )

                payload = row.normalized_payload
                bzz_id = str(row.source_fixture_id)
                participants = payload["participants"]
                players = {
                    pl.pk: pl
                    for pl in Player.objects.filter(pk__in=[p["player_id"] for p in participants])
                }
                for participant in participants:
                    player = players[participant["player_id"]]
                    is_home = participant["team_side"] == "home"
                    team = fixture.home_team if is_home else fixture.away_team
                    opponent = fixture.away_team if is_home else fixture.home_team
                    pf, _ = PlayerFixture.objects.update_or_create(
                        fixture=fixture,
                        player=player,
                        defaults={
                            "team": team,
                            "opponent": opponent,
                            "position": normalize_position(participant.get("position"), None, player.primary_position),
                            "started": bool(participant["started"]),
                            "minutes": int(participant["minutes"]),
                        },
                    )
                    metrics_objs = [
                        PlayerFixtureMetric(
                            player_fixture=pf,
                            metric_key=m["key"],
                            value=Decimal(m["value"]) if m["value"] is not None else None,
                            numerator=Decimal(m["numerator"]) if m["numerator"] is not None else None,
                            denominator=Decimal(m["denominator"]) if m["denominator"] is not None else None,
                            is_available=bool(m.get("available", True)),
                            source_type_id=f"bzzoiro_patch:{bzz_id}:{m['key']}",
                        )
                        for m in participant["metrics"]
                        if m["key"] in CORE_API_FOOTBALL_METRICS
                    ]
                    PlayerFixtureMetric.objects.bulk_create(
                        metrics_objs,
                        update_conflicts=True,
                        unique_fields=["player_fixture", "metric_key"],
                        update_fields=["value", "numerator", "denominator", "is_available", "source_type_id", "updated_at"],
                    )
                    applied_rows += 1

                fixture.stats_ingested_at = now
                fixture.player_data_unavailable_at = None
                update_fields = ["stats_ingested_at", "player_data_unavailable_at", "updated_at"]
                if fixture.available_minutes is None:
                    fixture.available_minutes = int(payload["available_minutes"])
                    update_fields.append("available_minutes")
                fixture.save(update_fields=update_fields)

                row.status = FixtureStatReconstruction.Status.APPLIED
                row.applied_at = now
                row.save(update_fields=["status", "applied_at"])
                applied_fixtures += 1

            if publish_corrections:
                for slug in sorted(affected_seasons):
                    season = affected_seasons[slug]
                    cutoff = CORRECTION_CUTOFFS.get(slug)
                    if cutoff is None:
                        raise ValidationError(f"No correction cutoff configured for season {slug}")
                    old_snap = latest_snapshot(season)
                    if old_snap is None:
                        raise ValidationError(f"No existing public snapshot for season {slug}")
                    formula = old_snap.formula
                    existing_corr = RankingSnapshot.objects.filter(
                        season=season,
                        formula=formula,
                        cutoff_at=cutoff,
                        is_public=True,
                    ).first()
                    if existing_corr:
                        snapshots_published.append(
                            {
                                "season": slug,
                                "snapshot_id": existing_corr.pk,
                                "formula": formula.version,
                                "percent": (existing_corr.coverage_summary or {}).get("percent"),
                                "skipped": True,
                            }
                        )
                        continue
                    rebuild_elo(season)
                    recompute_scores(season, formula, cutoff)
                    snapshot = publish(season, formula, cutoff, allow_unavailable=True)
                    gaps = (snapshot.coverage_summary or {}).get("gaps") or []
                    if slug == "2017-18":
                        bad_gaps = [g for g in gaps if g.get("stage") in UCL_2017_18_STAGES]
                    else:
                        bad_gaps = [g for g in gaps if g.get("competition") in DOMESTIC_LEAGUE_NAMES]
                    if bad_gaps:
                        raise ValidationError(
                            f"Correction snapshot {snapshot.pk} ({slug}) still reports repaired gaps: {bad_gaps}"
                        )
                    snapshots_published.append(
                        {
                            "season": slug,
                            "snapshot_id": snapshot.pk,
                            "formula": formula.version,
                            "percent": (snapshot.coverage_summary or {}).get("percent"),
                            "skipped": False,
                        }
                    )

        # Page-cache keys are hashed; clear after the transaction commits.
        if applied_fixtures or any(not item["skipped"] for item in snapshots_published):
            cache.clear()

        return {
            "applied_fixtures": applied_fixtures,
            "applied_rows": applied_rows,
            "snapshots": snapshots_published,
        }
