import copy
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from django.apps import apps
from django.db import connection

from apps.football.models import (
    CampaignPolicy,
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
from apps.ingestion.models import PlayerPositionProfile, RawProviderPayload
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.rankings.services.awards import _format_metric_value
from apps.scoring.models import PlayerSeasonScore, ScoringFormula
from apps.scoring.services.achievements import prepare_season_achievements
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.elo import rebuild_elo
from apps.scoring.services.formulas import validate_formula
from apps.scoring.services.quality import check_quality


def _load_v3():
    return json.loads(Path("scoring_formulas/v3_0.json").read_text(encoding="utf-8"))


def _load_v3_1():
    return json.loads(Path("scoring_formulas/v3_1.json").read_text(encoding="utf-8"))


def test_v3_formula_validates_and_rejects_context_adjust_on_signed_metrics():
    cfg = _load_v3()
    checksum = validate_formula(cfg)
    assert len(checksum) == 64
    assert len(cfg["position_overrides"]) == 16
    assert len(cfg["achievements"]["policy_versions"]) == 26
    for pos, data in cfg["positions"].items():
        total = sum(Decimal(str(m["weight"])) for m in data["metrics"])
        assert total == Decimal("1"), f"{pos} sums to {total}"

    bad_signed = copy.deepcopy(cfg)
    bad_signed["positions"]["GK"]["metrics"][0]["context_adjust"] = True
    with pytest.raises(ValueError, match="context_adjust is forbidden on SIGNED_PER90"):
        validate_formula(bad_signed)

    bad_neg = copy.deepcopy(cfg)
    bad_neg["positions"]["FWD"]["metrics"][-1]["context_adjust"] = True
    with pytest.raises(ValueError, match="context_adjust is forbidden on NEGATIVE_COUNT_PER90"):
        validate_formula(bad_neg)

    bad_tracked = copy.deepcopy(cfg)
    bad_tracked["positions"]["FWD"]["metrics"][0]["tracked_minutes_denominator"] = "yes"
    with pytest.raises(ValueError, match="tracked_minutes_denominator must be a boolean"):
        validate_formula(bad_tracked)


def test_v3_1_formula_validates_and_marks_only_enrichment_tracked():
    cfg = _load_v3_1()
    checksum = validate_formula(cfg)
    assert len(checksum) == 64
    assert cfg["version"] == "3.1"
    expected = {
        "expected_goals_per90",
        "goals_minus_xg_per90",
        "expected_assists_per90",
        "total_progression_per90",
        "goals_prevented_per90",
    }
    found = []
    for pos, data in cfg["positions"].items():
        total = sum(Decimal(str(m["weight"])) for m in data["metrics"])
        assert total == Decimal("1"), f"{pos} sums to {total}"
        for metric in data["metrics"]:
            if metric.get("tracked_minutes_denominator"):
                assert metric["key"] in expected, f"Unexpected flag on {pos}.{metric['key']}"
                found.append((pos, metric["key"]))
    assert set(k for _, k in found) == expected
    assert len(found) == 7


def test_bzzoiro_normalize_fixture_emits_v3_metrics_and_handles_untracked_xg():
    normalizer = BzzoiroProvider.__new__(BzzoiroProvider)
    event = {
        "id": 9001,
        "event_date": "2026-10-15T20:00:00Z",
        "league_id": 1,
        "season_id": 1058,
        "home_team_id": 10,
        "away_team_id": 20,
        "home_team": "Home FC",
        "away_team": "Away FC",
        "home_score": 2,
        "away_score": 1,
        "status": "finished",
    }
    lineups = {
        "lineups": {
            "home": {
                "players": [
                    {"id": 101, "name": "Striker", "position": "F"},
                    {"id": 102, "name": "Keeper", "position": "G"},
                ]
            },
            "away": {
                "players": [
                    {"id": 201, "name": "Defender", "position": "D"},
                ]
            },
        }
    }
    ps = {
        "player_stats": [
            {
                "player_id": 101,
                "team_id": 10,
                "minutes_played": 90,
                "goals": 2,
                "total_shots": 4,
                "expected_goals": 1.25,
                "expected_assists": 0.30,
                "total_progression": 18,
                "won_tackle": 1,
                "outfielder_block": 0,
                "challenge_lost": 0,
                "yellow_card": 1,
                "red_card": 0,
                "penalty_faced": 0,
                "penalty_save": 0,
            },
            {
                "player_id": 102,
                "team_id": 10,
                "minutes_played": 90,
                "goals": 0,
                "saves": 4,
                "goals_conceded": 1,
                "goals_prevented": 0.85,
                "total_progression": -5,
                "penalty_faced": 2,
                "penalty_save": 1,
                "yellow_card": 0,
                "red_card": 1,
            },
            {
                "player_id": 201,
                "team_id": 20,
                "minutes_played": 90,
                "goals": 0,
                "total_shots": 0,
                # Bzzoiro leaves expected_goals=None for 0-shot players in tracked matches
                "expected_goals": None,
                "expected_assists": 0.05,
                "total_progression": 40,
                "won_tackle": 3,
                "outfielder_block": 2,
                "challenge_lost": 1,
                "yellow_card": 0,
                "red_card": 0,
            },
        ]
    }
    bundle = normalizer.normalize_fixture({"event": event, "player_stats": ps, "lineups": lineups})
    by_pid = {p.player.id: {m.key: m for m in p.metrics} for p in bundle.participations}

    assert by_pid["101"]["expected_goals"].value == Decimal("1.25")
    assert by_pid["101"]["goals_minus_xg"].value == Decimal("0.75")
    assert by_pid["101"]["expected_assists"].value == Decimal("0.30")
    assert by_pid["101"]["card_points"].value == Decimal("1")

    assert by_pid["102"]["goals_prevented"].value == Decimal("0.85")
    assert by_pid["102"]["total_progression"].value == Decimal("-5")
    assert by_pid["102"]["penalty_saves"].numerator == Decimal("1")
    assert by_pid["102"]["penalty_saves"].denominator == Decimal("2")
    assert by_pid["102"]["card_points"].value == Decimal("3")

    # 0-shot player in an xG-tracked match gets explicit xG=0 and G-xG=0
    assert by_pid["201"]["expected_goals"].value == Decimal("0")
    assert by_pid["201"]["goals_minus_xg"].value == Decimal("0")
    assert by_pid["201"]["tackles_won"].value == Decimal("3")
    assert by_pid["201"]["blocks"].value == Decimal("2")
    assert by_pid["201"]["challenges_lost"].value == Decimal("1")

    # xA-tracked match zero-fills None expected_assists; untracked omits it
    ps_xa_none = copy.deepcopy(ps)
    ps_xa_none["player_stats"][2]["expected_assists"] = None
    bundle_xa = normalizer.normalize_fixture({"event": event, "player_stats": ps_xa_none, "lineups": lineups})
    xa_by_pid = {p.player.id: {m.key: m for m in p.metrics} for p in bundle_xa.participations}
    assert xa_by_pid["201"]["expected_assists"].value == Decimal("0")

    ps_no_xa = copy.deepcopy(ps)
    for row in ps_no_xa["player_stats"]:
        row["expected_assists"] = None
    bundle_no_xa = normalizer.normalize_fixture({"event": event, "player_stats": ps_no_xa, "lineups": lineups})
    for part in bundle_no_xa.participations:
        assert "expected_assists" not in {m.key for m in part.metrics}

    # Non-xG qualifying match: no player has expected_goals -> MUST NOT emit expected_goals/goals_minus_xg
    ps_no_xg = copy.deepcopy(ps)
    for row in ps_no_xg["player_stats"]:
        row["expected_goals"] = None
    bundle_no_xg = normalizer.normalize_fixture({"event": event, "player_stats": ps_no_xg, "lineups": lineups})
    for part in bundle_no_xg.participations:
        keys = {m.key for m in part.metrics}
        assert "expected_goals" not in keys
        assert "goals_minus_xg" not in keys


@pytest.mark.django_db
def test_quality_allows_signed_metrics_but_rejects_negative_unsigned_counts():
    season = Season.objects.create(
        name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31)
    )
    comp = Competition.objects.create(
        provider="bzzoiro", provider_id="1", name="Premier League", slug="pl",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="1:1058")
    t1 = Team.objects.create(provider="bzzoiro", provider_id="10", name="Team A", slug="team-a")
    t2 = Team.objects.create(provider="bzzoiro", provider_id="20", name="Team B", slug="team-b")
    fix = Fixture.objects.create(
        provider="bzzoiro", provider_id="1001", competition_season=cs, home_team=t1, away_team=t2,
        starts_at=datetime(2026, 9, 1, 15, 0, tzinfo=timezone.utc), status=Fixture.Status.FINISHED,
        home_score=1, away_score=0, stats_ingested_at=datetime(2026, 9, 2, tzinfo=timezone.utc), available_minutes=90,
    )
    pl = Player.objects.create(provider="bzzoiro", provider_id="501", name="Keeper", primary_position=Position.GK)
    pf = PlayerFixture.objects.create(fixture=fix, player=pl, team=t1, opponent=t2, position=Position.GK, started=True, minutes=90)
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals_prevented", value=Decimal("-1.25"))
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="total_progression", value=Decimal("-12"))
    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals_minus_xg", value=Decimal("-0.55"))

    issues = check_quality(season)
    assert not any(code == "negative_count_statistics" for _, code, _ in issues)

    PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals", value=Decimal("-1"))
    issues2 = check_quality(season)
    assert any(level == "ERROR" and code == "negative_count_statistics" for level, code, _ in issues2)


@pytest.mark.django_db
def test_v3_scoring_engine_shrinkage_blended_z_preferred_source_and_tracked_minutes():
    season = Season.objects.create(
        name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31)
    )
    dom = Competition.objects.create(
        provider="bzzoiro", provider_id="1", name="Premier League", slug="pl",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    ucl = Competition.objects.create(
        provider="bzzoiro", provider_id="7", name="Champions League", slug="ucl",
        competition_type=Competition.Type.UCL, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.CUP, scope=Competition.Scope.CONTINENTAL, is_tracked=True,
    )
    cs_dom = CompetitionSeason.objects.create(competition=dom, season=season, provider_season_id="1:1058")
    cs_ucl = CompetitionSeason.objects.create(competition=ucl, season=season, provider_season_id="7:1112")
    t1 = Team.objects.create(provider="bzzoiro", provider_id="10", name="Team A", slug="team-a")
    t2 = Team.objects.create(provider="bzzoiro", provider_id="20", name="Team B", slug="team-b")
    TeamCompetitionSeason.objects.create(team=t1, competition_season=cs_dom)
    TeamCompetitionSeason.objects.create(team=t2, competition_season=cs_dom)

    raw_src = RawProviderPayload.objects.create(
        provider="bzzoiro", resource_type="player_profile", provider_resource_id="1",
        request_path="players/1/", payload={}, payload_sha256="a" * 64, http_status=200,
    )

    def mk_player(pid, name, pos):
        pl = Player.objects.create(provider="bzzoiro", provider_id=pid, name=name, primary_position=pos)
        PlayerPositionProfile.objects.create(
            player=pl, position=pos, provider_position=pos, source_payload=raw_src,
            checked_at=datetime(2026, 9, 1, tzinfo=timezone.utc), reason="",
        )
        return pl

    # FWDs: Outlier #9 vs Average wing vs Lower-minute starter
    fwd_star = mk_player("1", "Star Striker", Position.FWD)
    fwd_mid = mk_player("2", "Mid Forward", Position.FWD)
    fwd_low = mk_player("3", "Low Forward", Position.FWD)
    # MIDs to verify preferred_source tackles_won
    mid_1 = mk_player("4", "Mid Winner", Position.MID)
    # GKs to verify penalty_save_rate neutral prior for 0-faced GK
    gk_faced = mk_player("5", "GK Faced", Position.GK)
    gk_zero = mk_player("6", "GK Zero", Position.GK)

    # 30 domestic matches (2,700m) + 12 extra domestic matches (1,080m) for availability test
    # Plus 1 UCL qualifying match without xG to verify tracked-minutes denominator
    for i in range(1, 31):
        fix = Fixture.objects.create(
            provider="bzzoiro", provider_id=f"d-{i}", competition_season=cs_dom, home_team=t1, away_team=t2,
            starts_at=datetime(2026, 8 + (i // 10), (i % 28) + 1, 15, 0, tzinfo=timezone.utc),
            status=Fixture.Status.FINISHED, home_score=2, away_score=0,
            stats_ingested_at=datetime(2026, 12, 1, tzinfo=timezone.utc), available_minutes=90,
        )
        # Star striker scores 1.5 goals/game with 1.0 xG/game
        pf_s = PlayerFixture.objects.create(fixture=fix, player=fwd_star, team=t1, opponent=t2, position=Position.FWD, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_s, metric_key="goals", value=Decimal("1.5"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_s, metric_key="expected_goals", value=Decimal("1.0"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_s, metric_key="goals_minus_xg", value=Decimal("0.5"))

        pf_m = PlayerFixture.objects.create(fixture=fix, player=fwd_mid, team=t2, opponent=t1, position=Position.FWD, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_m, metric_key="goals", value=Decimal("0.5"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_m, metric_key="expected_goals", value=Decimal("0.5"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_m, metric_key="goals_minus_xg", value=Decimal("0.0"))

        pf_l = PlayerFixture.objects.create(fixture=fix, player=fwd_low, team=t2, opponent=t1, position=Position.FWD, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_l, metric_key="goals", value=Decimal("0.2"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_l, metric_key="expected_goals", value=Decimal("0.2"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_l, metric_key="goals_minus_xg", value=Decimal("0.0"))

        pf_mid = PlayerFixture.objects.create(fixture=fix, player=mid_1, team=t1, opponent=t2, position=Position.MID, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_mid, metric_key="tackles", value=Decimal("5"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_mid, metric_key="tackles_won", value=Decimal("2"))

        pf_gf = PlayerFixture.objects.create(fixture=fix, player=gk_faced, team=t1, opponent=t2, position=Position.GK, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_gf, metric_key="saves", value=Decimal("3"), numerator=Decimal("3"), denominator=Decimal("4"))
        PlayerFixtureMetric.objects.create(player_fixture=pf_gf, metric_key="penalty_saves", value=Decimal("1" if i == 1 else "0"), numerator=Decimal("1" if i == 1 else "0"), denominator=Decimal("1" if i <= 2 else "0"))

        pf_gz = PlayerFixture.objects.create(fixture=fix, player=gk_zero, team=t2, opponent=t1, position=Position.GK, started=True, minutes=90)
        PlayerFixtureMetric.objects.create(player_fixture=pf_gz, metric_key="saves", value=Decimal("3"), numerator=Decimal("3"), denominator=Decimal("4"))

    # Add 1 UCL qualifying match without xG for fwd_star (must NOT dilute xG/90!)
    q_fix = Fixture.objects.create(
        provider="bzzoiro", provider_id="q-1", competition_season=cs_ucl, home_team=t1, away_team=t2,
        starts_at=datetime(2026, 8, 5, 19, 0, tzinfo=timezone.utc), status=Fixture.Status.FINISHED,
        stage_name="qualification-round-2", home_score=1, away_score=0,
        stats_ingested_at=datetime(2026, 12, 1, tzinfo=timezone.utc), available_minutes=90,
    )
    pf_q = PlayerFixture.objects.create(fixture=q_fix, player=fwd_star, team=t1, opponent=t2, position=Position.FWD, started=True, minutes=90)
    PlayerFixtureMetric.objects.create(player_fixture=pf_q, metric_key="goals", value=Decimal("1"))

    # Add 1 UCL final match for fwd_star to verify F3 context override doesn't mutate PlayerFixture.context_factor
    fin_fix = Fixture.objects.create(
        provider="bzzoiro", provider_id="f-1", competition_season=cs_ucl, home_team=t1, away_team=t2,
        starts_at=datetime(2027, 5, 25, 19, 0, tzinfo=timezone.utc), status=Fixture.Status.FINISHED,
        stage_name="final", home_score=2, away_score=0,
        stats_ingested_at=datetime(2027, 5, 26, tzinfo=timezone.utc), available_minutes=90,
    )
    pf_fin = PlayerFixture.objects.create(fixture=fin_fix, player=fwd_star, team=t1, opponent=t2, position=Position.FWD, started=True, minutes=90)
    PlayerFixtureMetric.objects.create(player_fixture=pf_fin, metric_key="goals", value=Decimal("1"))
    PlayerFixtureMetric.objects.create(player_fixture=pf_fin, metric_key="expected_goals", value=Decimal("1.0"))
    PlayerFixtureMetric.objects.create(player_fixture=pf_fin, metric_key="goals_minus_xg", value=Decimal("0.0"))

    rebuild_elo(season)
    saved_cf = PlayerFixture.objects.get(pk=pf_fin.pk).context_factor

    cfg = _load_v3_1()
    cfg["achievements"] = {"enabled": False, "weight": 0, "points_cap": None, "policy_versions": {}}
    formula = ScoringFormula.objects.create(
        version="3.1", name=cfg["name"], config=cfg, checksum_sha256=validate_formula(cfg), is_active=True
    )
    as_of = datetime(2027, 5, 31, tzinfo=timezone.utc)
    recompute_scores(season, formula, as_of)

    # 1. Context factor on PlayerFixture stays untouched (F3 applies purely inside v3.0 calculation)
    assert PlayerFixture.objects.get(pk=pf_fin.pk).context_factor == saved_cf

    # 2. Star Striker's tracked-minutes xG/90 is NOT diluted by the qualifying match (q-1) without xG
    sc_star = PlayerSeasonScore.objects.get(season=season, player=fwd_star, formula=formula, as_of=as_of)
    xg_raw = sc_star.metric_breakdown["expected_goals_per90"]["raw_value"]
    assert xg_raw > 0.95  # 31 xG-tracked matches of ~1.0 xG/90 (context adjusted >= 1.0)

    # 3. Piecewise availability rewards > 2,700m (2,880m > 2,700m -> > 85)
    sc_mid_fwd = PlayerSeasonScore.objects.get(season=season, player=fwd_mid, formula=formula, as_of=as_of)
    assert float(sc_mid_fwd.availability_score) == pytest.approx(85.0, abs=0.01)
    assert float(sc_star.availability_score) > 85.0

    # 4. preferred_source tackles_won activated for MID instead of total tackles
    sc_m1 = PlayerSeasonScore.objects.get(season=season, player=mid_1, formula=formula, as_of=as_of)
    assert sc_m1.metric_breakdown["tackles_per90"]["source_used"] == "tackles_won"
    assert sc_m1.metric_breakdown["tackles_per90"]["raw_value"] < 3.0  # tackles_won=2, NOT tackles=5

    # 5. GK with 0 penalties faced receives neutral Bayesian prior credit (NOT None and NOT 0)
    sc_gz = PlayerSeasonScore.objects.get(season=season, player=gk_zero, formula=formula, as_of=as_of)
    assert sc_gz.metric_breakdown["penalty_save_rate"]["percentile"] is not None
    assert sc_gz.metric_breakdown["penalty_save_rate"]["percentile"] >= 40.0

    # 6. Historical formatting helper adds + on signed positive metrics
    assert _format_metric_value("goals_prevented_per90", 0.45) == "+0.45"
    assert _format_metric_value("goals_prevented_per90", -0.20) == "-0.20"
    assert _format_metric_value("penalty_save_rate", 0.5) == "50.0%"


@pytest.mark.django_db
def test_multi_provider_achievements_filters_to_season_provider():
    season = Season.objects.create(
        name="2025/26", slug="2025-26", starts_on=date(2025, 8, 1), ends_on=date(2026, 5, 31)
    )
    comp = Competition.objects.create(
        provider="api_football", provider_id="39", name="Premier League", slug="pl",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="39:2025", ends_on=date(2026, 6, 30))
    cfg = {
        "enabled": True,
        "weight": 0.05,
        "points_cap": 10,
        "policy_versions": {
            "api_football:39": "domestic-title-2.0",
            "bzzoiro:1": "bzzoiro-domestic-1.0",
        },
    }
    # Does NOT complain about missing bzzoiro:1 on an api_football season!
    assert prepare_season_achievements(season, datetime(2026, 5, 1, tzinfo=timezone.utc), cfg) == []


@pytest.mark.django_db
def test_roadmap_v3_migration_is_reversible():
    import importlib
    mig = importlib.import_module("apps.core.migrations.0004_roadmap_v3_update")
    Item = apps.get_model("core", "RoadmapItem")
    # Ensure baseline items exist
    Item.objects.get_or_create(title="Post-shot expected goals and goalkeeper goals prevented", defaults={"section": "scoring", "implemented": False})
    Item.objects.get_or_create(title="Expected goals and expected assists enrichment", defaults={"section": "scoring", "implemented": False})
    Item.objects.get_or_create(title="Yellow and red card impact on scores", defaults={"section": "scoring", "implemented": False})

    class FakeEditor:
        connection = connection

    mig.forwards(apps, FakeEditor())
    assert Item.objects.filter(
        title__in=[
            "Post-shot expected goals and goalkeeper goals prevented",
            "Expected goals and expected assists enrichment",
            "Yellow and red card impact on scores",
        ],
        implemented=True,
    ).count() == 3
    mig.backwards(apps, FakeEditor())
    assert Item.objects.filter(
        title__in=[
            "Post-shot expected goals and goalkeeper goals prevented",
            "Expected goals and expected assists enrichment",
            "Yellow and red card impact on scores",
        ],
        implemented=False,
    ).count() == 3


@pytest.mark.django_db
def test_v31_historical_sparse_zero_denominator_and_zero_row_fill():
    season = Season.objects.create(
        name="2022/23", slug="2022-23", starts_on=date(2022, 8, 1), ends_on=date(2023, 5, 31)
    )
    dom = Competition.objects.create(
        provider="api_football", provider_id="140", name="La Liga", slug="la-liga",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    cs_dom = CompetitionSeason.objects.create(competition=dom, season=season, provider_season_id="140:2022")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Team A", slug="team-a")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Team B", slug="team-b")
    TeamCompetitionSeason.objects.create(team=t1, competition_season=cs_dom)
    TeamCompetitionSeason.objects.create(team=t2, competition_season=cs_dom)
    raw_src = RawProviderPayload.objects.create(
        provider="api_football", resource_type="player_profile", provider_resource_id="1",
        request_path="players/profiles", payload={}, payload_sha256="b" * 64, http_status=200,
    )

    def mk_fwd(pid, name):
        pl = Player.objects.create(provider="api_football", provider_id=pid, name=name, primary_position=Position.FWD)
        PlayerPositionProfile.objects.create(
            player=pl, position=Position.FWD, provider_position="Attacker", source_payload=raw_src,
            checked_at=datetime(2023, 6, 1, tzinfo=timezone.utc), reason="",
        )
        return pl

    pl_a = mk_fwd("1", "One Assist")
    pl_b = mk_fwd("2", "Zero Assist")
    pl_c = mk_fwd("3", "Ten Assists")

    for i in range(1, 31):
        fix = Fixture.objects.create(
            provider="api_football", provider_id=f"hist-{i}", competition_season=cs_dom,
            home_team=t1, away_team=t2,
            starts_at=datetime(2022, 8 + (i // 10), (i % 28) + 1, 15, 0, tzinfo=timezone.utc),
            status=Fixture.Status.FINISHED, home_score=2, away_score=0,
            stats_ingested_at=datetime(2023, 6, 1, tzinfo=timezone.utc), available_minutes=90,
        )
        for pl in (pl_a, pl_b, pl_c):
            pf = PlayerFixture.objects.create(
                fixture=fix, player=pl, team=t1, opponent=t2, position=Position.FWD, started=True, minutes=90
            )
            # Identical baseline goals (no context factor) so score gap comes strictly from assists
            PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals", value=Decimal("0"))
            # Sparse api_football behavior: ONLY emit assists row when value > 0
            if pl == pl_a and i == 1:
                PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="assists", value=Decimal("1"))
            elif pl == pl_c and i <= 10:
                PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="assists", value=Decimal("1"))

    cfg = _load_v3_1()
    cfg["achievements"] = {"enabled": False, "weight": 0, "points_cap": None, "policy_versions": {}}
    formula = ScoringFormula.objects.create(
        version="3.1", name=cfg["name"], config=cfg, checksum_sha256=validate_formula(cfg), is_active=True
    )
    as_of = datetime(2023, 5, 31, tzinfo=timezone.utc)
    recompute_scores(season, formula, as_of)

    sa = PlayerSeasonScore.objects.get(season=season, player=pl_a, formula=formula, as_of=as_of)
    sb = PlayerSeasonScore.objects.get(season=season, player=pl_b, formula=formula, as_of=as_of)
    sc = PlayerSeasonScore.objects.get(season=season, player=pl_c, formula=formula, as_of=as_of)

    assert sa.metric_breakdown["assists_per90"]["active"] is True
    assert sa.metric_breakdown["assists_per90"]["raw_value"] == pytest.approx(1 / 30, abs=0.002)
    assert sb.metric_breakdown["assists_per90"]["raw_value"] == 0.0
    assert sc.metric_breakdown["assists_per90"]["raw_value"] == pytest.approx(10 / 30, abs=0.01)
    assert sb.metric_breakdown["assists_per90"]["percentile"] is not None
    assert sb.performance_score < sa.performance_score < sc.performance_score
