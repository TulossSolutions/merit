import copy
import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError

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
    WinningCampaign,
)
from apps.ingestion.models import PlayerIdentityAlias, PlayerPositionProfile, RawProviderPayload
from apps.ingestion.services.positions import award_positions
from apps.scoring.models import PlayerSeasonScore, ScoringFormula
from apps.scoring.services.achievements import season_achievement, validate_achievement_config
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.elo import rebuild_elo
from apps.scoring.services.formulas import validate_formula


def _load(version_file):
    return json.loads(Path("scoring_formulas", version_file).read_text(encoding="utf-8"))


def test_v4_formula_and_legacy_formulas_validate():
    v30 = _load("v3_0.json")
    v31 = _load("v3_1.json")
    v40 = _load("v4_0.json")
    assert len(validate_formula(v30)) == 64
    assert len(validate_formula(v31)) == 64
    assert len(validate_formula(v40)) == 64
    assert v40["version"] == "4.0"
    assert v40["position_source"] == "consensus_profile_with_reviewed_fallback"
    assert len(v40["position_overrides"]) == 24
    assert len(v40["achievements"]["policy_versions"]) == 26
    assert v40["achievements"]["weight"] == 0.1
    assert v40["achievements"]["points_cap"] == 12
    assert v40["achievements"]["title_points_overrides"] == {"api_football:5": 2, "bzzoiro:64": 2}
    assert v40["min_domestic_league_coverage"] == 0.8
    for pos, data in v40["positions"].items():
        total = sum(Decimal(str(m["weight"])) for m in data["metrics"])
        assert total == Decimal("1"), f"{pos} sums to {total}"

    # Verify docs/position_overrides_v4.md LF SHA-256 matches formula pin
    doc_path = Path("docs/position_overrides_v4.md")
    lf_sha = hashlib.sha256(doc_path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    for ident in (
        "api_football:1496",
        "api_football:186",
        "api_football:2489",
        "api_football:19281",
        "api_football:157997",
        "api_football:183799",
        "api_football:1422",
        "api_football:30488",
    ):
        assert v40["position_overrides"][ident]["source_path"] == "docs/position_overrides_v4.md"
        assert v40["position_overrides"][ident]["source_sha256"] == lf_sha

    # Invalid configs rejected
    bad_cov = copy.deepcopy(v40)
    bad_cov["min_domestic_league_coverage"] = 1.5
    with pytest.raises(ValueError, match="min_domestic_league_coverage"):
        validate_formula(bad_cov)

    bad_div = copy.deepcopy(v40)
    bad_div["context_overrides"]["opponent_elo_divisor"] = 0
    with pytest.raises(ValueError, match="opponent_elo_divisor"):
        validate_formula(bad_div)

    bad_flag = copy.deepcopy(v40)
    bad_flag["positions"]["GK"]["metrics"][0]["stage_weighted"] = "true"
    with pytest.raises(ValueError, match="stage_weighted must be a boolean"):
        validate_formula(bad_flag)


def test_achievement_title_points_overrides_validation():
    cfg = {
        "enabled": True,
        "weight": 0.1,
        "points_cap": 12,
        "policy_versions": {"api_football:5": "national-major-title-2.0"},
        "title_points_overrides": {"api_football:5": 2},
    }
    validate_achievement_config(cfg)

    bad_key = copy.deepcopy(cfg)
    bad_key["title_points_overrides"] = {"nocolon": 2}
    with pytest.raises(ValidationError, match="Invalid title_points_overrides"):
        validate_achievement_config(bad_key)

    bad_val = copy.deepcopy(cfg)
    bad_val["title_points_overrides"] = {"api_football:5": 0}
    with pytest.raises(ValidationError, match="must be positive"):
        validate_achievement_config(bad_val)

    bad_extra = copy.deepcopy(cfg)
    bad_extra["unknown_key"] = True
    with pytest.raises(ValidationError):
        validate_achievement_config(bad_extra)


@pytest.mark.django_db
def test_achievement_override_applies_without_mutating_policy():
    season = Season.objects.create(
        name="2021/22", slug="2021-22", starts_on=date(2021, 8, 1), ends_on=date(2022, 6, 30)
    )
    comp = Competition.objects.create(
        provider="api_football", provider_id="5", name="UEFA Nations League", slug="unl",
        competition_type=Competition.Type.CUP, participant_type=Competition.Participants.NATIONAL,
        format=Competition.Format.CUP, scope=Competition.Scope.CONTINENTAL, is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(
        competition=comp, season=season, provider_season_id="5:2021",
        starts_on=date(2021, 10, 1), ends_on=date(2021, 10, 15),
    )
    t1 = Team.objects.create(provider="api_football", provider_id="2", name="France", slug="france")
    t2 = Team.objects.create(provider="api_football", provider_id="9", name="Spain", slug="spain")
    fix = Fixture.objects.create(
        provider="api_football", provider_id="unl-f1", competition_season=cs,
        home_team=t1, away_team=t2, starts_at=datetime(2021, 10, 10, 19, 0, tzinfo=timezone.utc),
        status=Fixture.Status.FINISHED, stage_name="Final", home_score=2, away_score=1,
        winner_team=t1, stats_ingested_at=datetime(2021, 10, 11, tzinfo=timezone.utc), available_minutes=90,
    )
    pl = Player.objects.create(provider="api_football", provider_id="278", name="Mbappe Test", primary_position=Position.FWD)
    PlayerFixture.objects.create(fixture=fix, player=pl, team=t1, opponent=t2, position=Position.FWD, started=True, minutes=90)

    policy = CampaignPolicy.objects.create(
        version="national-major-title-2.0",
        config={"title_points": 5, "stage_weights": {"final": 1.75}, "stage_aliases": {"final": "final"}},
        checksum_sha256="c" * 64,
    )
    WinningCampaign.objects.create(
        edition=cs, winner=t1, policy=policy,
        awarded_at=datetime(2021, 10, 10, 22, 0, tzinfo=timezone.utc),
        verified_at=datetime(2021, 10, 12, tzinfo=timezone.utc),
        evidence="Verified final", expected_matches=1, is_complete=True,
    )
    cfg = {
        "enabled": True,
        "weight": 0.1,
        "points_cap": 12,
        "policy_versions": {"api_football:5": "national-major-title-2.0"},
        "title_points_overrides": {"api_football:5": 2},
    }
    as_of = datetime(2022, 6, 30, tzinfo=timezone.utc)
    score, breakdown = season_achievement(pl, season, as_of, cfg)
    assert float(score) == pytest.approx(2 / 12 * 100, abs=0.01)
    assert Decimal(breakdown["campaigns"][0]["title_points"]) == Decimal("2")
    assert CampaignPolicy.objects.get(pk=policy.pk).config["title_points"] == 5


@pytest.mark.django_db
def test_consensus_positions_precedence_and_guards():
    season = Season.objects.create(
        name="2023/24", slug="2023-24", starts_on=date(2023, 8, 1), ends_on=date(2024, 5, 31)
    )
    comp = Competition.objects.create(
        provider="api_football", provider_id="140", name="La Liga", slug="la-liga",
        competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="140:2023")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Team A", slug="team-a")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Team B", slug="team-b")
    raw_af = RawProviderPayload.objects.create(
        provider="api_football", resource_type="player_profile", provider_resource_id="1",
        request_path="players/profiles", payload={}, payload_sha256="a" * 64, http_status=200,
    )
    raw_bz = RawProviderPayload.objects.create(
        provider="bzzoiro", resource_type="player_profile", provider_resource_id="1",
        request_path="players/1/", payload={}, payload_sha256="b" * 64, http_status=200,
    )
    now = datetime(2024, 6, 1, tzinfo=timezone.utc)

    def mk_player(prov, pid, name, prof_pos, raw):
        pl = Player.objects.create(provider=prov, provider_id=pid, name=name, primary_position=prof_pos)
        PlayerPositionProfile.objects.create(
            player=pl, position=prof_pos, provider_position=prof_pos,
            source_payload=raw, checked_at=now, reason="",
        )
        return pl

    def add_minutes(pl, pos, count):
        for i in range(count):
            fix, _ = Fixture.objects.get_or_create(
                provider="api_football", provider_id=f"fx-{pl.provider_id}-{pos}-{i}",
                defaults={
                    "competition_season": cs, "home_team": t1, "away_team": t2,
                    "starts_at": datetime(2023, 9, 1 + (i % 28), 18, 0, tzinfo=timezone.utc),
                    "status": Fixture.Status.FINISHED, "home_score": 1, "away_score": 0,
                    "stats_ingested_at": now, "available_minutes": 90,
                },
            )
            PlayerFixture.objects.create(fixture=fix, player=pl, team=t1, opponent=t2, position=pos, started=True, minutes=90)

    # 1. Bzzoiro 2-of-3 consensus flips (af=MID, bz=FWD, career=FWD >=900m)
    p_flip = mk_player("api_football", "762", "Vini Test", Position.MID, raw_af)
    bz_flip = mk_player("bzzoiro", "595", "Vini Bzz", Position.FWD, raw_bz)
    PlayerIdentityAlias.objects.create(
        canonical_player=p_flip, alias_player=bz_flip, reviewer="owner",
        reviewed_at=now, source_path="docs/test.md", source_sha256="d" * 64,
    )
    add_minutes(p_flip, Position.FWD, 11)

    # 2. Bzzoiro disagrees with BOTH af_prof and career -> keeps af_prof
    p_keep = mk_player("api_football", "1496", "Winger Test", Position.FWD, raw_af)
    bz_keep = mk_player("bzzoiro", "747", "Winger Bzz", Position.MID, raw_bz)
    PlayerIdentityAlias.objects.create(
        canonical_player=p_keep, alias_player=bz_keep, reviewer="owner",
        reviewed_at=now, source_path="docs/test.md", source_sha256="d" * 64,
    )
    add_minutes(p_keep, Position.FWD, 11)

    # 3. Unlinked DEF->MID >=70% flips
    p_unl_dm = mk_player("api_football", "747", "Casemiro Test", Position.DEF, raw_af)
    add_minutes(p_unl_dm, Position.MID, 8)
    add_minutes(p_unl_dm, Position.DEF, 3)

    # 4. Unlinked FWD->MID at 85% (<95% guard) -> STAYS FWD
    p_unl_winger = mk_player("api_football", "9991", "Wide Test", Position.FWD, raw_af)
    add_minutes(p_unl_winger, Position.MID, 17)
    add_minutes(p_unl_winger, Position.FWD, 3)

    # 5. Unlinked FWD->MID at 100% (>=95% guard) -> FLIPS to MID
    p_unl_cm = mk_player("api_football", "273", "Verratti Test", Position.FWD, raw_af)
    add_minutes(p_unl_cm, Position.MID, 11)

    # 6. Owner override wins over everything
    p_ovr = mk_player("api_football", "186", "Son Test", Position.MID, raw_af)
    add_minutes(p_ovr, Position.MID, 11)
    overrides = {
        "api_football:186": {
            "position": "FWD", "reviewer": "owner",
            "source_path": "docs/position_overrides_v4.md", "source_sha256": "e" * 64,
        }
    }

    res = award_positions(
        [p_flip.pk, p_keep.pk, p_unl_dm.pk, p_unl_winger.pk, p_unl_cm.pk, p_ovr.pk],
        reviewed=True, overrides=overrides, consensus=True,
    )
    assert res[p_flip.pk]["position"] == Position.FWD
    assert res[p_flip.pk]["source"] == "bzzoiro_consensus_profile"
    assert res[p_keep.pk]["position"] == Position.FWD
    assert res[p_unl_dm.pk]["position"] == Position.MID
    assert res[p_unl_dm.pk]["source"] == "career_match_consensus"
    assert res[p_unl_winger.pk]["position"] == Position.FWD
    assert res[p_unl_cm.pk]["position"] == Position.MID
    assert res[p_ovr.pk]["position"] == Position.FWD
    assert res[p_ovr.pk]["source"] == "manual_position_override"


@pytest.mark.django_db
def test_v4_domestic_gate_def_outcomes_and_gk_stage_weights():
    season = Season.objects.create(
        name="2015/16", slug="2015-16", starts_on=date(2015, 8, 1), ends_on=date(2016, 5, 31)
    )
    leagues = []
    for i in range(5):
        c = Competition.objects.create(
            provider="api_football", provider_id=str(100 + i), name=f"League {i}", slug=f"league-{i}",
            competition_type=Competition.Type.DOMESTIC_LEAGUE, participant_type=Competition.Participants.CLUB,
            format=Competition.Format.LEAGUE, scope=Competition.Scope.DOMESTIC, is_tracked=True,
        )
        cs = CompetitionSeason.objects.create(competition=c, season=season, provider_season_id=f"{100+i}:2015")
        leagues.append(cs)
    ucl = Competition.objects.create(
        provider="api_football", provider_id="2", name="UCL", slug="ucl",
        competition_type=Competition.Type.UCL, participant_type=Competition.Participants.CLUB,
        format=Competition.Format.CUP, scope=Competition.Scope.CONTINENTAL, is_tracked=True,
    )
    cs_ucl = CompetitionSeason.objects.create(competition=ucl, season=season, provider_season_id="2:2015")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Team A", slug="team-a")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Team B", slug="team-b")
    for cs in leagues:
        TeamCompetitionSeason.objects.create(team=t1, competition_season=cs)
        TeamCompetitionSeason.objects.create(team=t2, competition_season=cs)
    raw = RawProviderPayload.objects.create(
        provider="api_football", resource_type="player_profile", provider_resource_id="1",
        request_path="players/profiles", payload={}, payload_sha256="a" * 64, http_status=200,
    )
    now = datetime(2016, 6, 1, tzinfo=timezone.utc)

    def mk_pl(pid, name, pos):
        pl = Player.objects.create(provider="api_football", provider_id=pid, name=name, primary_position=pos)
        PlayerPositionProfile.objects.create(player=pl, position=pos, provider_position=pos, source_payload=raw, checked_at=now, reason="")
        return pl

    d_solid = mk_pl("1", "Solid CB", Position.DEF)
    d_leaky = mk_pl("2", "Leaky CB", Position.DEF)
    gk_clutch = mk_pl("3", "Clutch GK", Position.GK)
    gk_flat = mk_pl("4", "Flat GK", Position.GK)

    # 25 domestic matches (5 per league) = 2,250m each
    for li, cs in enumerate(leagues):
        for j in range(5):
            idx = li * 5 + j
            fix = Fixture.objects.create(
                provider="api_football", provider_id=f"d-{li}-{j}", competition_season=cs,
                home_team=t1, away_team=t2,
                starts_at=datetime(2015, 8 + (idx // 8), (idx % 28) + 1, 15, 0, tzinfo=timezone.utc),
                status=Fixture.Status.FINISHED, home_score=2, away_score=0,
                stats_ingested_at=now, available_minutes=90,
            )
            pf1 = PlayerFixture.objects.create(fixture=fix, player=d_solid, team=t1, opponent=t2, position=Position.DEF, started=True, minutes=90)
            pf2 = PlayerFixture.objects.create(fixture=fix, player=d_leaky, team=t2, opponent=t1, position=Position.DEF, started=True, minutes=90)
            # Goals/interceptions in all 5 leagues (5/5 = 100% -> active), tackles ONLY in league 0 (1/5 = 20% < 80% -> disabled!)
            PlayerFixtureMetric.objects.create(player_fixture=pf1, metric_key="interceptions", value=Decimal("2"))
            PlayerFixtureMetric.objects.create(player_fixture=pf2, metric_key="interceptions", value=Decimal("2"))
            PlayerFixtureMetric.objects.create(player_fixture=pf1, metric_key="goals", value=Decimal("1" if j == 0 else "0"))
            PlayerFixtureMetric.objects.create(player_fixture=pf1, metric_key="assists", value=Decimal("1" if j == 1 else "0"))
            if li == 0:
                PlayerFixtureMetric.objects.create(player_fixture=pf2, metric_key="tackles", value=Decimal("5"))

            pg1 = PlayerFixture.objects.create(fixture=fix, player=gk_clutch, team=t1, opponent=t2, position=Position.GK, started=True, minutes=90)
            pg2 = PlayerFixture.objects.create(fixture=fix, player=gk_flat, team=t2, opponent=t1, position=Position.GK, started=True, minutes=90)
            # Identical domestic baseline
            PlayerFixtureMetric.objects.create(player_fixture=pg1, metric_key="saves", value=Decimal("2"), numerator=Decimal("2"), denominator=Decimal("4"))
            PlayerFixtureMetric.objects.create(player_fixture=pg2, metric_key="saves", value=Decimal("2"), numerator=Decimal("2"), denominator=Decimal("4"))
            PlayerFixtureMetric.objects.create(player_fixture=pg1, metric_key="goals_conceded", value=Decimal("1"))
            PlayerFixtureMetric.objects.create(player_fixture=pg2, metric_key="goals_conceded", value=Decimal("1"))
            PlayerFixtureMetric.objects.create(player_fixture=pg1, metric_key="key_passes", value=Decimal("1" if j == 0 else "0"))

    # Add UCL Final: gk_clutch gets 100% save rate (4/4) and clean sheet; gk_flat gets 0% (0/4)
    fin = Fixture.objects.create(
        provider="api_football", provider_id="ucl-fin", competition_season=cs_ucl,
        home_team=t1, away_team=t2, starts_at=datetime(2016, 5, 28, 19, 0, tzinfo=timezone.utc),
        status=Fixture.Status.FINISHED, stage_name="Final", home_score=2, away_score=0,
        stats_ingested_at=now, available_minutes=90,
    )
    pgf1 = PlayerFixture.objects.create(fixture=fin, player=gk_clutch, team=t1, opponent=t2, position=Position.GK, started=True, minutes=90)
    pgf2 = PlayerFixture.objects.create(fixture=fin, player=gk_flat, team=t2, opponent=t1, position=Position.GK, started=True, minutes=90)
    PlayerFixtureMetric.objects.create(player_fixture=pgf1, metric_key="saves", value=Decimal("4"), numerator=Decimal("4"), denominator=Decimal("4"))
    PlayerFixtureMetric.objects.create(player_fixture=pgf2, metric_key="saves", value=Decimal("0"), numerator=Decimal("0"), denominator=Decimal("4"))
    PlayerFixtureMetric.objects.create(player_fixture=pgf1, metric_key="goals_conceded", value=Decimal("0"))
    PlayerFixtureMetric.objects.create(player_fixture=pgf2, metric_key="goals_conceded", value=Decimal("2"))

    rebuild_elo(season)
    cfg = _load("v4_0.json")
    cfg["achievements"] = {"enabled": False, "weight": 0, "points_cap": None, "policy_versions": {}}
    cfg["position_overrides"] = {}
    formula = ScoringFormula.objects.create(
        version="4.0", name=cfg["name"], config=cfg, checksum_sha256=validate_formula(cfg), is_active=True
    )
    as_of = datetime(2016, 5, 31, tzinfo=timezone.utc)
    recompute_scores(season, formula, as_of)

    s_solid = PlayerSeasonScore.objects.get(season=season, player=d_solid, formula=formula, as_of=as_of)
    s_leaky = PlayerSeasonScore.objects.get(season=season, player=d_leaky, formula=formula, as_of=as_of)
    # 1. Domestic league gate disables tackles (only 1/5 leagues)
    assert s_solid.metric_breakdown["tackles_per90"]["active"] is False
    # 2. DEF outcome metrics + goal involvements active and separate solid vs leaky CB
    assert s_solid.metric_breakdown["team_goals_conceded_per_match"]["active"] is True
    assert s_solid.metric_breakdown["clean_sheet_rate"]["active"] is True
    assert s_solid.metric_breakdown["goal_involvements_per90"]["active"] is True
    assert s_solid.metric_breakdown["goal_involvements_per90"]["raw_value"] > 0
    assert s_solid.performance_score > s_leaky.performance_score

    # 3. GK stage-weighted save% & clean sheet + chances_created active
    sg1 = PlayerSeasonScore.objects.get(season=season, player=gk_clutch, formula=formula, as_of=as_of)
    sg2 = PlayerSeasonScore.objects.get(season=season, player=gk_flat, formula=formula, as_of=as_of)
    assert sg1.metric_breakdown["chances_created_per90"]["active"] is True
    assert sg1.metric_breakdown["chances_created_per90"]["raw_value"] > 0
    assert sg1.metric_breakdown["save_percentage"]["raw_value"] > sg2.metric_breakdown["save_percentage"]["raw_value"]
    assert sg1.performance_score > sg2.performance_score
