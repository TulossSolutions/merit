import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from apps.football.models import (
    Competition,
    CompetitionSeason,
    Fixture,
    Player,
    PlayerFixture,
    PlayerFixtureMetric,
    Position,
    Season,
    Team,
    TeamCompetitionSeason,
)
from apps.ingestion.models import PlayerIdentityAlias, PlayerPositionProfile, RawProviderPayload
from apps.ingestion.services.bzzoiro_metric_backfill import (
    _build_metric_rows,
    match_fixture_players,
    run_backfill,
)
from apps.scoring.models import PlayerSeasonScore, ScoringFormula
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.formulas import validate_formula


def _mk_pf(fixture, player, team, opp, minutes, *, goals=0, assists=0, acc_pass=20, tot_pass=25, ints=1, sot=0):
    pf = PlayerFixture.objects.create(
        fixture=fixture, player=player, team=team, opponent=opp,
        position=player.primary_position, started=True, minutes=minutes,
    )
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals", value=Decimal(goals))
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="assists", value=Decimal(assists))
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="accurate_passes", value=Decimal(acc_pass))
    PlayerFixtureMetric.objects.create(
        player_fixture=pf, metric_key="passes", value=Decimal(tot_pass),
        numerator=Decimal(acc_pass), denominator=Decimal(tot_pass),
    )
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="interceptions", value=Decimal(ints))
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="shots_on_target", value=Decimal(sot))
    return pf


@pytest.mark.django_db
def test_four_tier_matcher_covers_all_tiers():
    season = Season.objects.create(
        name="2015/16", slug="2015-16", starts_on=date(2015, 8, 1), ends_on=date(2016, 5, 31)
    )
    comp = Competition.objects.create(
        provider="api_football", provider_id="140", name="La Liga", slug="la-liga",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="140:2015")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Home FC", slug="home-fc")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Away FC", slug="away-fc")
    now = datetime(2016, 5, 1, tzinfo=timezone.utc)
    fx = Fixture.objects.create(
        provider="api_football", provider_id="f1", competition_season=cs, home_team=t1, away_team=t2,
        starts_at=datetime(2016, 4, 10, 18, 0, tzinfo=timezone.utc), status=Fixture.Status.FINISHED,
        home_score=1, away_score=0, stats_ingested_at=now, available_minutes=90,
    )

    p_alias = Player.objects.create(provider="api_football", provider_id="10", name="Alias Player", primary_position=Position.DEF)
    p_fp = Player.objects.create(provider="api_football", provider_id="11", name="Exact FP", primary_position=Position.MID)
    p_min = Player.objects.create(provider="api_football", provider_id="12", name="Unique Min", primary_position=Position.FWD)
    p_lu = Player.objects.create(provider="api_football", provider_id="13", name="Sergio Ramos", primary_position=Position.DEF)
    p_lu2 = Player.objects.create(provider="api_football", provider_id="14", name="Pepe Lima", primary_position=Position.DEF)

    # Note: af passes.denominator stores 52 while accurate_passes is 44 (real historical API-Football quirk)
    pf_alias = _mk_pf(fx, p_alias, t1, t2, 90, acc_pass=30, tot_pass=40, ints=2)
    pf_fp = _mk_pf(fx, p_fp, t1, t2, 90, goals=1, acc_pass=44, tot_pass=52, ints=3, sot=2)
    pf_min = _mk_pf(fx, p_min, t1, t2, 17, acc_pass=5, tot_pass=8, ints=0)
    pf_lu = _mk_pf(fx, p_lu, t1, t2, 75, acc_pass=10, tot_pass=18, ints=0)
    pf_lu2 = _mk_pf(fx, p_lu2, t1, t2, 75, acc_pass=30, tot_pass=40, ints=0)

    ps_rows = [
        {"player_id": 9001, "team_id": 500, "minutes_played": 90, "goals": 0, "goal_assist": 0, "accurate_pass": 99, "interception": 9, "shots_on_target": 0, "total_tackle": 3},
        {"player_id": 9002, "team_id": 500, "minutes_played": 90, "goals": 1, "goal_assist": 0, "accurate_pass": 52, "interception": 3, "shots_on_target": 2, "total_tackle": 2},
        {"player_id": 9003, "team_id": 500, "minutes_played": 17, "goals": 0, "goal_assist": 0, "accurate_pass": 20, "interception": 4, "shots_on_target": 0, "total_tackle": 1},
        {"player_id": 9004, "team_id": 500, "minutes_played": 75, "goals": 0, "goal_assist": 0, "accurate_pass": 1, "interception": 5, "shots_on_target": 0, "total_tackle": 4},
    ]
    lu_payload = {"lineups": {"home": {"players": [{"id": 9004, "name": "Sergio Ramos", "short_name": "S. Ramos"}]}}}

    af_pfs = list(PlayerFixture.objects.filter(fixture=fx).select_related("player").prefetch_related("metrics"))
    cache = {"9001": p_alias.pk}
    pairs, tiers, unmatched = match_fixture_players(
        fx, af_pfs, ps_rows, 500, cache,
        metric_group="tackles", lineup_fetcher=lambda: lu_payload,
    )
    by_bzz = {str(r["player_id"]): pf.pk for r, pf in pairs}
    assert by_bzz == {"9001": pf_alias.pk, "9002": pf_fp.pk, "9003": pf_min.pk, "9004": pf_lu.pk}
    assert tiers == {"tier1": 1, "tier2": 1, "tier3": 1, "tier4": 1}
    assert unmatched == []
    assert cache["9002"] == p_fp.pk
    assert cache["9004"] == p_lu.pk
    assert pf_lu2.pk not in by_bzz.values()


@pytest.mark.django_db
def test_backfill_caches_payloads_preserves_other_metrics_and_activates_gate():
    season = Season.objects.create(
        name="2015/16", slug="2015-16", starts_on=date(2015, 8, 1), ends_on=date(2016, 5, 31)
    )
    comp_map = [
        ("140", "3", "284", "La Liga"),
        ("135", "4", "348", "Serie A"),
        ("78", "5", "218", "Bundesliga"),
        ("61", "6", "307", "Ligue 1"),
        ("39", "1", "327", "Premier League"),
    ]
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Alpha FC", slug="alpha-fc")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Beta FC", slug="beta-fc")
    raw_prof = RawProviderPayload.objects.create(
        provider="api_football", resource_type="player_profile", provider_resource_id="1",
        request_path="players/profiles", payload={}, payload_sha256="a" * 64, http_status=200,
    )
    now = datetime(2016, 6, 1, tzinfo=timezone.utc)
    p1 = Player.objects.create(provider="api_football", provider_id="1", name="Alpha CB", primary_position=Position.DEF)
    p2 = Player.objects.create(provider="api_football", provider_id="2", name="Beta CB", primary_position=Position.DEF)
    for pl in (p1, p2):
        PlayerPositionProfile.objects.create(player=pl, position=Position.DEF, provider_position="Defender", source_payload=raw_prof, checked_at=now, reason="")

    # Fake Bzzoiro provider holding 1 fixture per non-PL league
    class FakeProvider:
        def __init__(self):
            self.requests_made = 0
            self.quota_remaining = 7000
            self.quota_reserve = 500
            self.events = {}
            self.ps = {}

        def _all(self, path, params=None):
            self.requests_made += 1
            return self.events[f"{params['league_id']}:{params['season_id']}"]

        def _request(self, path, params=None):
            self.requests_made += 1
            eid = path.split("/")[1]
            return self.ps[eid]

    fake = FakeProvider()
    for idx, (af_cid, bzz_lid, bzz_sid, cname) in enumerate(comp_map):
        c = Competition.objects.create(
            provider="api_football", provider_id=af_cid, name=cname, slug=cname.lower().replace(" ", "-"),
            competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
            format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
        )
        cs = CompetitionSeason.objects.create(competition=c, season=season, provider_season_id=f"{af_cid}:2015")
        TeamCompetitionSeason.objects.create(team=t1, competition_season=cs)
        TeamCompetitionSeason.objects.create(team=t2, competition_season=cs)
        dt = datetime(2016, 1, 10 + idx, 15, 0, tzinfo=timezone.utc)
        fx = Fixture.objects.create(
            provider="api_football", provider_id=f"fx-{af_cid}", competition_season=cs,
            home_team=t1, away_team=t2, starts_at=dt, status=Fixture.Status.FINISHED,
            home_score=1, away_score=0, stats_ingested_at=now, available_minutes=90,
        )
        pf1 = _mk_pf(fx, p1, t1, t2, 90, acc_pass=30, tot_pass=40, ints=2)
        pf2 = _mk_pf(fx, p2, t2, t1, 90, acc_pass=25, tot_pass=35, ints=1)
        if af_cid == "39":
            # PL already has tackles
            PlayerFixtureMetric.objects.create(player_fixture=pf1, metric_key="tackles", value=Decimal("2"))
            PlayerFixtureMetric.objects.create(player_fixture=pf2, metric_key="tackles", value=Decimal("1"))
        else:
            eid = str(7000 + idx)
            fake.events[f"{bzz_lid}:{bzz_sid}"] = [{
                "id": int(eid), "event_date": dt.isoformat(),
                "home_team_id": 100, "away_team_id": 200,
                "home_team": "Alpha FC", "away_team": "Beta FC",
                "home_score": 1, "away_score": 0, "status": "finished",
            }]
            fake.ps[eid] = {"player_stats": [
                {"player_id": 501, "team_id": 100, "minutes_played": 90, "goals": 0, "goal_assist": 0, "accurate_pass": 40, "interception": 2, "shots_on_target": 0, "total_tackle": 4},
                {"player_id": 502, "team_id": 200, "minutes_played": 90, "goals": 0, "goal_assist": 0, "accurate_pass": 35, "interception": 1, "shots_on_target": 0, "total_tackle": 2},
            ]}

    # Before backfill: under v4.0, tackles is disabled (1/5 domestic leagues)
    cfg = json.loads(Path("scoring_formulas/v4_0.json").read_text(encoding="utf-8"))
    cfg["achievements"] = {"enabled": False, "weight": 0, "points_cap": None, "policy_versions": {}}
    cfg["position_overrides"] = {}
    formula = ScoringFormula.objects.create(
        version="4.0", name=cfg["name"], config=cfg, checksum_sha256=validate_formula(cfg), is_active=True
    )
    as_of_before = datetime(2016, 5, 30, tzinfo=timezone.utc)
    recompute_scores(season, formula, as_of_before)
    sc_before = PlayerSeasonScore.objects.get(season=season, player=p1, formula=formula, as_of=as_of_before)
    assert sc_before.metric_breakdown["tackles_per90"]["active"] is False

    # Run backfill: fetches 4 events lists + 4 player-stats payloads = 8 calls
    res = run_backfill(fake, ["2015-16"])
    assert res["requests_made"] == 8
    assert res["seasons"]["2015-16"]["event_matched"] == 4
    assert res["seasons"]["2015-16"]["players_matched"] == 8
    assert res["metrics_upserted"] == 8
    # Existing interceptions metric untouched
    assert PlayerFixtureMetric.objects.filter(player_fixture__player=p1, metric_key="interceptions").first().value == Decimal("2")

    # Second run makes 0 API calls (all fixtures now have tackles)
    fake2 = FakeProvider()
    res2 = run_backfill(fake2, ["2015-16"])
    assert res2["requests_made"] == 0
    assert res2["metrics_upserted"] == 0

    # After backfill: under v4.0, tackles is now ACTIVE (5/5 domestic leagues)!
    as_of_after = datetime(2016, 5, 31, tzinfo=timezone.utc)
    recompute_scores(season, formula, as_of_after)
    sc_after = PlayerSeasonScore.objects.get(season=season, player=p1, formula=formula, as_of=as_of_after)
    assert sc_after.metric_breakdown["tackles_per90"]["active"] is True


@pytest.mark.django_db
def test_build_duels_metric_handles_zero_zero_safely():
    season = Season.objects.create(
        name="2019/20", slug="2019-20", starts_on=date(2019, 8, 1), ends_on=date(2020, 8, 23)
    )
    comp = Competition.objects.create(
        provider="api_football", provider_id="61", name="Ligue 1", slug="ligue-1",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="61:2019")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="A", slug="a")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="B", slug="b")
    fx = Fixture.objects.create(
        provider="api_football", provider_id="fx-d", competition_season=cs, home_team=t1, away_team=t2,
        starts_at=datetime(2020, 3, 1, tzinfo=timezone.utc), status=Fixture.Status.FINISHED,
        home_score=0, away_score=0, stats_ingested_at=datetime(2020, 3, 2, tzinfo=timezone.utc), available_minutes=90,
    )
    pl = Player.objects.create(provider="api_football", provider_id="1", name="GK", primary_position=Position.GK)
    pf = PlayerFixture.objects.create(fixture=fx, player=pl, team=t1, opponent=t2, position=Position.GK, started=True, minutes=90)

    rows_zero = _build_metric_rows(pf, {"duel_won": 0, "duel_lost": 0}, "123", "duels")
    duel_row = next(r for r in rows_zero if r.metric_key == "duels")
    assert duel_row.value == Decimal("0")
    assert duel_row.numerator is None and duel_row.denominator is None

    rows_nz = _build_metric_rows(pf, {"duel_won": 5, "duel_lost": 3}, "123", "duels")
    duel_nz = next(r for r in rows_nz if r.metric_key == "duels")
    assert duel_nz.value == Decimal("8") and duel_nz.numerator == Decimal("5") and duel_nz.denominator == Decimal("8")
