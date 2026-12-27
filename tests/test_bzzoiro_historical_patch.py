from datetime import date, datetime, timezone
from decimal import Decimal
import json

import pytest
from django.core.exceptions import ValidationError

from apps.football.models import (
    Competition,
    CompetitionSeason,
    Fixture,
    Player,
    PlayerFixture,
    PlayerFixtureMetric,
    PlayerTeamSeason,
    Position,
    Season,
    Team,
    TeamCompetitionSeason,
)
from apps.ingestion.models import (
    FixtureStatReconstruction,
    PlayerIdentityAlias,
    PlayerPositionProfile,
    RawProviderPayload,
)
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.bzzoiro_patch import (
    CORE_API_FOOTBALL_METRICS,
    CORRECTION_CUTOFFS,
    RECONSTRUCTION_VERSION,
    _validate_event_alignment,
    apply_bzzoiro_patch,
    stage_bzzoiro_patch,
)
from apps.rankings.models import RankingSnapshot
from apps.rankings.services.publish import publish
from apps.rankings.services.queries import latest_snapshot
from apps.scoring.models import ScoringFormula
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.elo import rebuild_elo
from apps.scoring.services.formulas import validate_formula


class FakeBzzoiroProvider:
    def __init__(self, responses):
        self.responses = responses
        self.requests_made = 0

    def _request(self, path, params=None):
        self.requests_made += 1
        return self.responses[path]

    def _metrics(self, stats):
        return BzzoiroProvider._metrics(self, stats)


def _formula_config():
    return {
        "version": "1.5",
        "name": "Test formula v1.5",
        "coverage_threshold": 0.15,
        "performance_weight": 0.92,
        "availability_weight": 0.08,
        "position_source": "api_football_profile_with_reviewed_fallback",
        "positions": {
            "FWD": {
                "metrics": [
                    {
                        "key": "goals_per90",
                        "label": "Goals / 90",
                        "source": "goals",
                        "weight": 1.0,
                        "aggregation": "COUNT_PER90",
                        "direction": "positive",
                        "context_adjust": True,
                    }
                ]
            },
            "MID": {
                "metrics": [
                    {
                        "key": "accurate_passes_per90",
                        "label": "Accurate passes / 90",
                        "source": "accurate_passes",
                        "weight": 1.0,
                        "aggregation": "COUNT_PER90",
                        "direction": "positive",
                        "context_adjust": True,
                    }
                ]
            },
            "DEF": {
                "metrics": [
                    {
                        "key": "tackles_per90",
                        "label": "Tackles / 90",
                        "source": "tackles",
                        "weight": 1.0,
                        "aggregation": "COUNT_PER90",
                        "direction": "positive",
                        "context_adjust": True,
                    }
                ]
            },
            "GK": {
                "metrics": [
                    {
                        "key": "saves_per90",
                        "label": "Saves / 90",
                        "source": "saves",
                        "weight": 1.0,
                        "aggregation": "COUNT_PER90",
                        "direction": "positive",
                        "context_adjust": True,
                    }
                ]
            },
        },
        "achievements": {
            "enabled": False,
            "weight": 0,
            "points_cap": None,
            "policy_versions": {},
        },
    }


def _make_profile(player, position, payload):
    return PlayerPositionProfile.objects.create(
        player=player,
        position=position,
        provider_position=position,
        source_payload=payload,
        checked_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        reason="",
    )


def _setup_fixture_env():
    season = Season.objects.create(
        name="2017/18",
        slug="2017-18",
        starts_on=date(2017, 8, 1),
        ends_on=date(2018, 5, 31),
        is_published=True,
    )
    comp = Competition.objects.create(
        provider="api_football",
        provider_id="2",
        name="UEFA Champions League",
        slug="ucl",
        competition_type=Competition.Type.UCL,
        participant_type=Competition.Participants.CLUB,
        format=Competition.Format.CUP,
        scope=Competition.Scope.CONTINENTAL,
        is_tracked=True,
    )
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="2:2017")
    home = Team.objects.create(provider="api_football", provider_id="541", name="Real Madrid", slug="real-madrid")
    away = Team.objects.create(provider="api_football", provider_id="85", name="Paris Saint Germain", slug="psg")
    TeamCompetitionSeason.objects.create(team=home, competition_season=cs)
    TeamCompetitionSeason.objects.create(team=away, competition_season=cs)

    raw_src = RawProviderPayload.objects.create(
        provider="api_football",
        resource_type="player_profile_page",
        provider_resource_id="1",
        request_path="players/profiles",
        payload={},
        payload_sha256="a" * 64,
        http_status=200,
    )

    home_players = []
    away_players = []
    # Named edge cases on home side + generic players to hit 22 total.
    home_specs = [
        ("101", "Heung-min Son", Position.FWD),          # reversed order: Son Heung-min
        ("102", "Fabian Frei", Position.MID),            # initial+surname: F. Frei
        ("103", "Majeed Waris", Position.FWD),           # lineup alias: A. Waris
        ("104", "Saúl", Position.FWD),                   # common name: Saúl Berjón
        ("105", "Alias Canonical", Position.MID),        # bridged via PlayerIdentityAlias
    ]
    for i in range(6, 12):
        home_specs.append((str(100 + i), f"Home Player{i}", Position.DEF if i <= 10 else Position.GK))

    for pid, name, pos in home_specs:
        pl = Player.objects.create(
            provider="api_football",
            provider_id=pid,
            name=name,
            primary_position=pos,
        )
        PlayerTeamSeason.objects.create(player=pl, team=home, season=season, competition_season=cs)
        _make_profile(pl, pos, raw_src)
        home_players.append(pl)

    # Create Bzzoiro alias for player 105.
    bzz_alias_player = Player.objects.create(
        provider="bzzoiro",
        provider_id="99905",
        name="Completely Different Alias Name",
        primary_position=Position.MID,
        active=False,
    )
    PlayerIdentityAlias.objects.create(
        alias_player=bzz_alias_player,
        canonical_player=home_players[4],
        source_path="docs/test.md",
        source_sha256="b" * 64,
        reviewer="test",
        reviewed_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        note="test alias",
    )

    for i in range(1, 12):
        pos = Position.GK if i == 11 else (Position.FWD if i <= 2 else Position.MID if i <= 6 else Position.DEF)
        pl = Player.objects.create(
            provider="api_football",
            provider_id=str(200 + i),
            name=f"Away Player{i}",
            primary_position=pos,
        )
        PlayerTeamSeason.objects.create(player=pl, team=away, season=season, competition_season=cs)
        _make_profile(pl, pos, raw_src)
        away_players.append(pl)

    # Create baseline ingested group matches (20 x 90 = 1800 min) so an initial eligible public snapshot exists before D1.
    for match_idx in range(1, 21):
        group_fix = Fixture.objects.create(
            provider="api_football",
            provider_id=str(900000 + match_idx),
            competition_season=cs,
            home_team=home,
            away_team=away,
            starts_at=datetime(2017, 10, match_idx, 20, 0, tzinfo=timezone.utc),
            status=Fixture.Status.FINISHED,
            stage_name="Group Stage",
            home_score=1,
            away_score=0,
            stats_ingested_at=datetime(2017, 11, 2, tzinfo=timezone.utc),
            available_minutes=90,
        )
        for pl in home_players[:2] + away_players[:2]:
            pf = PlayerFixture.objects.create(
                fixture=group_fix,
                player=pl,
                team=home if pl in home_players else away,
                opponent=away if pl in home_players else home,
                position=pl.primary_position,
                started=True,
                minutes=90,
            )
            PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="goals", value=Decimal("1") if pl == home_players[0] else Decimal("0"))
            PlayerFixtureMetric.objects.create(player_fixture=pf, metric_key="accurate_passes", value=Decimal("20"))

    ko_fix = Fixture.objects.create(
        provider="api_football",
        provider_id="152639",
        competition_season=cs,
        home_team=home,
        away_team=away,
        starts_at=datetime(2018, 2, 14, 20, 0, tzinfo=timezone.utc),
        status=Fixture.Status.FINISHED,
        stage_name="8th Finals",
        home_score=3,
        away_score=1,
        stats_ingested_at=None,
        player_data_unavailable_at=datetime(2026, 10, 24, tzinfo=timezone.utc),
        available_minutes=90,
    )
    # Retain api_football lineup with "A. Waris" so rule 3 tests lineup name resolution.
    RawProviderPayload.objects.create(
        provider="api_football",
        resource_type="fixture",
        provider_resource_id="152639",
        request_path="fixtures?id=152639",
        payload={
            "fixture": {
                "lineups": [
                    {
                        "team": {"id": 541},
                        "startXI": [
                            {"player": {"id": int(pl.provider_id), "name": "A. Waris" if pl.provider_id == "103" else pl.name}}
                            for pl in home_players
                        ],
                        "substitutes": [],
                    },
                    {
                        "team": {"id": 85},
                        "startXI": [{"player": {"id": int(pl.provider_id), "name": pl.name}} for pl in away_players],
                        "substitutes": [],
                    },
                ]
            }
        },
        payload_sha256="c" * 64,
        http_status=200,
    )

    cfg = _formula_config()
    formula = ScoringFormula.objects.create(
        version="1.5",
        name=cfg["name"],
        config=cfg,
        checksum_sha256=validate_formula(cfg),
        is_active=True,
    )
    old_cutoff = datetime(2018, 7, 15, 23, 59, 59, 999999, tzinfo=timezone.utc)
    rebuild_elo(season)
    recompute_scores(season, formula, old_cutoff)
    old_snap = publish(season, formula, old_cutoff, allow_unavailable=True)

    return season, ko_fix, old_snap, home_players, away_players


def _fake_bzz_payloads(home_players, away_players):
    event = {
        "id": 342910,
        "event_date": "2018-02-14T20:00:00Z",
        "home_team_id": 1001,
        "away_team_id": 1002,
        "home_team": "Real Madrid",
        "away_team": "Paris Saint-Germain",
        "home_score": 3,
        "away_score": 1,
        "status": "finished",
    }
    home_names = [
        ("9190", "Son Heung-min", "S. Heung-min"),
        ("99209", "Fabian Frei", "F. Frei"),
        ("134809", "Majeed Waris", "M. Waris"),
        ("129842", "Saúl Berjón", "S. Berjón"),
        ("99905", "Ignored Via Alias", "I. Alias"),
    ]
    for idx in range(5, len(home_players)):
        pl = home_players[idx]
        home_names.append((str(5000 + idx), pl.name, pl.name))

    lu_home = []
    lu_away = []
    ps_rows = []
    for (bpid, bname, bshort), pl in zip(home_names, home_players):
        lu_home.append({"id": int(bpid), "name": bname, "short_name": bshort, "position": pl.primary_position[0]})
        ps_rows.append(
            {
                "player_id": int(bpid),
                "team_id": 1001,
                "minutes_played": 90,
                "goals": 2 if bpid == "9190" else 0,
                "goal_assist": 1 if bpid == "99209" else 0,
                "total_shots": 4 if bpid == "9190" else 1,
                "shots_on_target": 2 if bpid == "9190" else 0,
                "key_pass": 1,
                "accurate_pass": 25,
                "total_pass": 30,
                "total_tackle": 2,
                "interception": 1,
                "won_contest": 1,
                "total_contest": 2,
                "duel_won": 3,
                "duel_lost": 2,
                "saves": 3 if pl.primary_position == Position.GK else 0,
                "goals_conceded": 1,
                "penalty_save": 0,
                # Bzzoiro-only fields that MUST be filtered out of PlayerFixtureMetric
                "aerial_won": 4,
                "aerial_lost": 1,
                "total_clearance": 5,
                "ball_recovery": 6,
                "accurate_long_balls": 3,
                "total_long_balls": 5,
                "error_lead_to_a_goal": 1,
            }
        )
    for idx, pl in enumerate(away_players):
        bpid = 6000 + idx
        lu_away.append({"id": bpid, "name": pl.name, "short_name": pl.name, "position": pl.primary_position[0]})
        ps_rows.append(
            {
                "player_id": bpid,
                "team_id": 1002,
                "minutes_played": 90,
                "goals": 1 if idx == 0 else 0,
                "goal_assist": 0,
                "total_shots": 2,
                "shots_on_target": 1,
                "key_pass": 0,
                "accurate_pass": 20,
                "total_pass": 28,
                "total_tackle": 1,
                "interception": 0,
                "won_contest": 0,
                "total_contest": 1,
                "duel_won": 2,
                "duel_lost": 3,
                "saves": 2 if pl.primary_position == Position.GK else 0,
                "goals_conceded": 3,
                "penalty_save": 0,
                "aerial_won": 2,
                "aerial_lost": 2,
                "total_clearance": 3,
                "ball_recovery": 4,
                "accurate_long_balls": 2,
                "total_long_balls": 4,
                "error_lead_to_a_goal": 0,
            }
        )
    return event, {"player_stats": ps_rows}, {"lineups": {"home": {"players": lu_home}, "away": {"players": lu_away}}}


@pytest.mark.django_db
def test_event_alignment_rejects_date_score_and_side_mismatch():
    season, ko_fix, *_ = _setup_fixture_env()
    assert season.slug == "2017-18"
    good = {
        "event_date": "2018-02-14T20:00:00Z",
        "home_team": "Real Madrid",
        "away_team": "Paris Saint-Germain",
        "home_score": 3,
        "away_score": 1,
    }
    _validate_event_alignment(ko_fix, good, "342910")

    with pytest.raises(ValidationError, match="Date mismatch"):
        _validate_event_alignment(ko_fix, {**good, "event_date": "2018-02-15T20:00:00Z"}, "342910")
    with pytest.raises(ValidationError, match="Score mismatch"):
        _validate_event_alignment(ko_fix, {**good, "home_score": 2}, "342910")
    with pytest.raises(ValidationError, match="Team/side mismatch"):
        _validate_event_alignment(
            ko_fix,
            {**good, "home_team": "Paris Saint-Germain", "away_team": "Real Madrid"},
            "342910",
        )


@pytest.mark.django_db
def test_stage_filters_core_metrics_and_apply_publishes_idempotently():
    season, ko_fix, old_snap, home_players, away_players = _setup_fixture_env()
    event, ps_payload, lu_payload = _fake_bzz_payloads(home_players, away_players)
    provider = FakeBzzoiroProvider(
        {
            "events/342910/player-stats/": ps_payload,
            "events/342910/lineups/": lu_payload,
        }
    )

    staged = stage_bzzoiro_patch(provider, stage=True, pairs=[(ko_fix, "342910", event)], expected_count=1)
    assert staged["fixtures"] == 1
    assert staged["player_rows"] == 22
    assert staged["staged"] is True
    recon = FixtureStatReconstruction.objects.get(version=RECONSTRUCTION_VERSION, fixture=ko_fix)
    assert recon.status == FixtureStatReconstruction.Status.VERIFIED
    # Raw 65-field bundle is retained intact.
    raw = RawProviderPayload.objects.get(pk=recon.raw_payload_ids[0])
    assert raw.payload["player_stats"]["player_stats"][0]["aerial_won"] == 4

    applied = apply_bzzoiro_patch(publish_corrections=True, expected_count=1)
    assert applied["applied_fixtures"] == 1
    assert applied["applied_rows"] == 22
    ko_fix.refresh_from_db()
    assert ko_fix.stats_ingested_at is not None
    assert ko_fix.player_data_unavailable_at is None
    recon.refresh_from_db()
    assert recon.status == FixtureStatReconstruction.Status.APPLIED

    # Only core metrics were written to PlayerFixtureMetric; the 6 Bzzoiro-only DEF/GK metrics are excluded.
    metric_keys = set(
        PlayerFixtureMetric.objects.filter(player_fixture__fixture=ko_fix).values_list("metric_key", flat=True)
    )
    assert metric_keys.issubset(CORE_API_FOOTBALL_METRICS)
    for excluded in ("aerial_duels", "clearances", "recoveries", "long_passes", "accurate_long_passes", "errors_leading_to_goal"):
        assert excluded not in metric_keys

    # Shot conversion ratio is correctly populated from goals/total_shots.
    son_pf = PlayerFixture.objects.get(fixture=ko_fix, player=home_players[0])
    shot_metric = PlayerFixtureMetric.objects.get(player_fixture=son_pf, metric_key="shots")
    assert shot_metric.numerator == Decimal("2")
    assert shot_metric.denominator == Decimal("4")

    # Additive correction snapshot is now canonical; old snapshot stays untouched.
    assert RankingSnapshot.objects.filter(pk=old_snap.pk, is_public=True).exists()
    new_snap = latest_snapshot(season)
    assert new_snap.pk != old_snap.pk
    assert new_snap.cutoff_at == CORRECTION_CUTOFFS["2017-18"]
    assert new_snap.coverage_summary["percent"] == 100.0
    assert new_snap.coverage_summary["gaps"] == []

    # Re-running apply is a clean idempotent no-op.
    second = apply_bzzoiro_patch(publish_corrections=True, expected_count=1)
    assert second["applied_fixtures"] == 0
    assert second["applied_rows"] == 0
    assert second["snapshots"][0]["skipped"] is True


@pytest.mark.django_db
def test_stage_blocks_unresolved_or_duplicate_player():
    _, ko_fix, _, home_players, away_players = _setup_fixture_env()
    event, ps_payload, lu_payload = _fake_bzz_payloads(home_players, away_players)

    # Unresolved player
    bad_lu = json.loads(json.dumps(lu_payload))
    bad_lu["lineups"]["home"]["players"][0]["name"] = "Zzz Totally Unknown"
    bad_lu["lineups"]["home"]["players"][0]["short_name"] = "Z. Unknown"
    provider = FakeBzzoiroProvider(
        {
            "events/342910/player-stats/": ps_payload,
            "events/342910/lineups/": bad_lu,
        }
    )
    with pytest.raises(ValidationError, match="unresolved"):
        stage_bzzoiro_patch(provider, stage=False, pairs=[(ko_fix, "342910", event)], expected_count=1)

    # Duplicate canonical player (two Bzzoiro players resolving to home_players[0])
    dup_lu = json.loads(json.dumps(lu_payload))
    dup_lu["lineups"]["home"]["players"][1]["name"] = "Son Heung-min"
    dup_lu["lineups"]["home"]["players"][1]["short_name"] = "S. Heung-min"
    provider_dup = FakeBzzoiroProvider(
        {
            "events/342910/player-stats/": ps_payload,
            "events/342910/lineups/": dup_lu,
        }
    )
    with pytest.raises(ValidationError, match="Duplicate canonical player"):
        stage_bzzoiro_patch(provider_dup, stage=False, pairs=[(ko_fix, "342910", event)], expected_count=1)
