import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from django.core.management import CommandError, call_command
from django.test import Client, override_settings
from django.urls import reverse

from apps.football.models import (
    CampaignPolicy,
    Competition,
    CompetitionSeason,
    Fixture,
    Player,
    PlayerFixture,
    PlayerTeamSeason,
    Position,
    Season,
    Team,
    TeamCompetitionSeason,
    WinningCampaign,
)
from apps.ingestion.models import PlayerIdentityAlias, PlayerPositionProfile, RawProviderPayload
from apps.ingestion.providers import get_provider
from apps.ingestion.providers.base import ProviderRequestLimitReached
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.bridge import (
    apply_bridge_matches,
    find_bridge_candidates,
    hydrate_api_football_player_metadata,
)
from apps.ingestion.services.profiles import sync_bzzoiro_profiles
from apps.ingestion.services.sync import ingest_fixture_bundle, replay_fixture, sync_fixtures
from apps.rankings.models import RankingEntry, RankingSnapshot
from apps.rankings.services.publish import publish
from apps.scoring.models import PlayerSeasonScore, ScoringFormula
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.campaigns import validate_campaign_policy
from apps.scoring.services.elo import rebuild_elo
from apps.scoring.services.formulas import validate_formula
from apps.scoring.services.quality import check_quality


def _sample_event(
    event_id=1112,
    league_id=4,
    season_id=1058,
    event_date="2026-09-20T18:45:00+00:00",
    status="finished",
    stage="regular-season",
    extra_time_score=None,
    penalty_shootout=None,
    replaced_by=None,
    is_neutral_ground=False,
):
    return {
        "id": event_id,
        "league_id": league_id,
        "season_id": season_id,
        "home_team_id": 73,
        "home_team": "Juventus",
        "away_team_id": 71,
        "away_team": "Atalanta",
        "event_date": event_date,
        "status": status,
        "stage": stage,
        "stage_name": stage.replace("-", " ").title(),
        "round_label": f"Matchday 1 · {stage}",
        "home_score": 1,
        "away_score": 1,
        "extra_time_score": extra_time_score,
        "penalty_shootout": penalty_shootout,
        "replaced_by": replaced_by,
        "is_neutral_ground": is_neutral_ground,
    }


def _sample_lineups():
    return {
        "event_id": 1112,
        "lineup_status": "confirmed",
        "lineups": {
            "home": {
                "players": [
                    {"id": 2177, "name": "Gleison Bremer", "short_name": "Bremer", "position": "D"},
                    {"id": 2191, "name": "Michele Di Gregorio", "short_name": "M. Di Gregorio", "position": "G"},
                ],
                "substitutes": [
                    {"id": 2189, "name": "Juan Cabal", "short_name": "J. Cabal", "position": "D"},
                    {"id": 2175, "name": "Unused Home Sub", "short_name": "U. Home", "position": "M"},
                ],
            },
            "away": {
                "players": [
                    {"id": 1297, "name": "Marco Carnesecchi", "short_name": "M. Carnesecchi", "position": "G"},
                    {"id": 1303, "name": "Marten de Roon", "short_name": "M. de Roon", "position": "M"},
                ],
                "substitutes": [
                    {"id": 1305, "name": "Charles De Ketelaere", "short_name": "C. De Ketelaere", "position": "F"},
                    {"id": 1306, "name": "Unused Away Sub", "short_name": "U. Away", "position": "F"},
                ],
            },
        },
    }


def _sample_player_stats():
    base = {
        "goals": 0,
        "goal_assist": 0,
        "total_shots": 0,
        "shots_on_target": 0,
        "key_pass": 0,
        "total_pass": 0,
        "accurate_pass": 0,
        "total_long_balls": 0,
        "accurate_long_balls": 0,
        "total_contest": 0,
        "won_contest": 0,
        "duel_won": 0,
        "duel_lost": 0,
        "aerial_won": 0,
        "aerial_lost": 0,
        "total_tackle": 0,
        "interception": 0,
        "total_clearance": 0,
        "ball_recovery": 0,
        "saves": 0,
        "goals_conceded": 0,
        "penalty_save": 0,
        "error_lead_to_a_goal": 0,
    }
    return {
        "event_id": 1112,
        "count": 6,
        "player_stats": [
            {
                **base,
                "player_id": 2177,
                "team_id": 73,
                "minutes_played": 96,  # Stoppage time: must clamp to 90
                "total_shots": 3,
                "shots_on_target": 1,
                "key_pass": 1,
                "total_pass": 70,
                "accurate_pass": 64,
                "total_long_balls": 13,
                "accurate_long_balls": 8,
                "duel_won": 4,
                "duel_lost": 0,
                "aerial_won": 3,
                "aerial_lost": 0,
                "total_tackle": 1,
                "total_clearance": 2,
                "interception": 1,
                "ball_recovery": 12,
                "error_lead_to_a_goal": 1,
            },
            {
                **base,
                "player_id": 2191,
                "team_id": 73,
                "minutes_played": 90,
                "total_pass": 29,
                "accurate_pass": 26,
                "total_long_balls": 8,
                "accurate_long_balls": 5,
                "saves": 1,
                "goals_conceded": 1,
                "error_lead_to_a_goal": 0,
            },
            {
                **base,
                "player_id": 2189,
                "team_id": 73,
                "minutes_played": 14,
                "goals": 1,
                "total_shots": 1,
                "shots_on_target": 1,
                "total_pass": 10,
                "accurate_pass": 10,
                "ball_recovery": 1,
            },
            {
                **base,
                "player_id": 2175,
                "team_id": 73,
                "minutes_played": 0,  # Unused sub: must be excluded
            },
            {
                **base,
                "player_id": 1297,
                "team_id": 71,
                "minutes_played": 90,
                "total_pass": 28,
                "accurate_pass": 16,
                "total_long_balls": 20,
                "accurate_long_balls": 8,
                "saves": 9,
                "goals_conceded": 1,
                "penalty_save": 1,
            },
            {
                **base,
                "player_id": 1303,
                "team_id": 71,
                "minutes_played": 80,
                "total_pass": 42,
                "accurate_pass": 36,
                "total_tackle": 1,
                "interception": 1,
                "duel_won": 1,
                "duel_lost": 4,
                "ball_recovery": 3,
                "total_contest": 2,
                "won_contest": 1,
            },
            {
                **base,
                "player_id": 1305,
                "team_id": 71,
                "minutes_played": 29,
                "total_pass": 8,
                "accurate_pass": 6,
                "key_pass": 1,
                "total_contest": 1,
                "won_contest": 1,
                "duel_won": 3,
                "duel_lost": 3,
                "aerial_won": 1,
                "aerial_lost": 0,
                "total_tackle": 1,
                "interception": 1,
                "ball_recovery": 2,
            },
            {
                **base,
                "player_id": 1306,
                "team_id": 71,
                "minutes_played": 0,  # Unused sub: must be excluded
            },
        ],
    }


def _load_formula(version="2.0"):
    path = Path("scoring_formulas") / f"v{version.replace('.', '_')}.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    checksum = validate_formula(config)
    return ScoringFormula.objects.create(
        version=config["version"],
        name=config["name"],
        config=config,
        checksum_sha256=checksum,
        is_active=version == "2.0",
    )


@override_settings(FOOTBALL_PROVIDER="bzzoiro", BZZOIRO_API_KEY="tok-secret")
def test_get_provider_returns_bzzoiro():
    provider = get_provider()
    assert isinstance(provider, BzzoiroProvider)
    assert provider.provider_name == "bzzoiro"


@override_settings(BZZOIRO_API_KEY="super-secret-bzz", BZZOIRO_BASE_URL="https://example.test/api/v2", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
@patch("apps.ingestion.providers.bzzoiro.time.sleep")
def test_auth_retries_redaction_and_ratelimit(sleep, caplog):
    req = httpx.Request("GET", "https://example.test/api/v2/events/")
    resp_429 = httpx.Response(429, request=req)
    resp_503 = httpx.Response(503, request=req)
    resp_200 = Mock(
        status_code=200,
        headers={"RateLimit": '"football";r=5;t=120'},
        json=lambda: {"count": 0, "next": None, "results": []},
    )
    resp_200.raise_for_status = Mock()
    client = Mock()
    client.get.side_effect = [resp_429, resp_503, resp_200]

    provider = BzzoiroProvider(client)
    provider.quota_reserve = 5
    assert provider._request("events/") == {"count": 0, "next": None, "results": []}
    assert client.get.call_count == 3
    assert client.get.call_args.kwargs["headers"] == {"Authorization": "Token super-secret-bzz"}
    assert "super-secret-bzz" not in caplog.text
    assert provider.quota_remaining == 5
    with pytest.raises(ProviderRequestLimitReached):
        provider._request("events/")


@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_BASE_URL="https://example.test/api/v2", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_no_retry_on_ordinary_4xx():
    req = httpx.Request("GET", "https://example.test/api/v2/missing/")
    client = Mock()
    client.get.return_value = httpx.Response(404, request=req)
    with pytest.raises(httpx.HTTPStatusError):
        BzzoiroProvider(client)._request("missing/")
    assert client.get.call_count == 1


@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_BASE_URL="https://example.test/api/v2", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_pagination_all():
    p1 = {"count": 3, "next": "https://example.test/api/v2/leagues/?limit=2&offset=2", "results": [{"id": 1}, {"id": 2}]}
    p2 = {"count": 3, "next": None, "results": [{"id": 3}]}
    client = Mock()
    client.get.side_effect = [
        Mock(status_code=200, headers={}, raise_for_status=Mock(), json=lambda: p1),
        Mock(status_code=200, headers={}, raise_for_status=Mock(), json=lambda: p2),
    ]
    rows = BzzoiroProvider(client)._all("leagues/", {"is_women": "false"}, page_size=2)
    assert [r["id"] for r in rows] == [1, 2, 3]
    assert client.get.call_args_list[0].kwargs["params"] == {"is_women": "false", "limit": 2, "offset": 0}
    assert client.get.call_args_list[1].kwargs["params"] == {"is_women": "false", "limit": 2, "offset": 2}


@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_competitions_seasons_and_fixture_traps():
    provider = BzzoiroProvider(Mock())
    provider._all = Mock(
        side_effect=[
            [
                {"id": 1, "name": "Premier League", "country": "England"},
                {"id": 7, "name": "Champions League", "country": "Europe"},
                {"id": 68, "name": "AFC Asian Cup 2023", "country": "Asia"},
            ],
            [
                _sample_event(1, league_id=7, season_id=1112, event_date="2026-06-28T18:00:00+00:00", stage="final", is_neutral_ground=True),
                _sample_event(2, league_id=7, season_id=1112, event_date="2026-08-20T19:00:00+00:00", stage="playoff-round"),
                _sample_event(3, league_id=7, season_id=1112, event_date="2027-02-18T20:00:00+00:00", stage="playoff-round"),
                _sample_event(4, league_id=7, season_id=1112, event_date="2027-05-30T19:00:00+00:00", stage="final", status="aet", extra_time_score={"home": 1, "away": 0}),
                _sample_event(5, league_id=7, season_id=1112, event_date="2027-03-10T20:00:00+00:00", stage="round-of-16", status="penalties", penalty_shootout={"home": 4, "away": 3}),
                _sample_event(6, league_id=7, season_id=1112, event_date="2026-10-01T19:00:00+00:00", stage="league-phase", replaced_by=99),
            ],
        ]
    )
    comps = provider.list_competitions()
    assert [(c.id, c.kind, c.country_code) for c in comps] == [
        ("1", "DOMESTIC_LEAGUE", None),
        ("7", "UCL", None),
        ("68", "CUP", None),
    ]

    provider._request = Mock(
        return_value={
            "league_id": 1,
            "seasons": [
                {"id": 1058, "name": "Premier League 26/27", "year": 2026, "start_date": "2026-07-01", "end_date": "2027-06-30"},
                {"id": 1080, "name": "AFC Asian Cup 2027", "year": 2027, "start_date": "2027-01-01", "end_date": "2027-12-31"},
            ],
        }
    )
    seasons = provider.list_seasons("1")
    assert seasons[0].id == "1:1058" and seasons[0].name == "2026/27"
    assert seasons[1].id == "1:1080" and seasons[1].name == "AFC Asian Cup 2027"

    fixtures = provider.list_fixtures("7:1112", date(2026, 6, 1), date(2027, 6, 1))
    assert [f.id for f in fixtures] == ["1", "2", "3", "4", "5"]  # replaced_by=99 excluded
    assert fixtures[0].stage_name == "preliminary-round-final"
    assert fixtures[0].neutral_venue is True
    assert fixtures[0].available_minutes == 90
    assert fixtures[1].stage_name == "qualifying-playoff-round"
    assert fixtures[2].stage_name == "knockout-playoff-round"
    assert fixtures[3].stage_name == "final" and fixtures[3].available_minutes == 120 and fixtures[3].status == "FINISHED"
    assert fixtures[4].status == "FINISHED" and fixtures[4].available_minutes is None  # shootout without ET score


@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_normalize_fixture_metrics_minutes_and_duels():
    provider = BzzoiroProvider(Mock())
    payload = {
        "event": _sample_event(extra_time_score=None),
        "player_stats": _sample_player_stats(),
        "lineups": _sample_lineups(),
    }
    bundle = provider.normalize_fixture(payload)
    by_pid = {p.player.id: p for p in bundle.participations}
    assert "2175" not in by_pid and "1306" not in by_pid  # unused subs excluded
    assert by_pid["2177"].minutes == 90  # clamped from 96
    assert by_pid["2177"].started is True
    assert by_pid["2189"].started is False

    metrics = {m.key: m for m in by_pid["2177"].metrics}
    # Aerial duels are already included in duel_won/duel_lost (4+0=4, NOT 7).
    assert metrics["duels"].value == Decimal("4")
    assert metrics["duels"].numerator == Decimal("4")
    assert metrics["duels"].denominator == Decimal("4")
    assert metrics["duels_won"].value == Decimal("4")
    assert metrics["aerial_duels"].numerator == Decimal("3")
    assert metrics["aerial_duels"].denominator == Decimal("3")
    assert metrics["clearances"].value == Decimal("2")
    assert metrics["recoveries"].value == Decimal("12")
    assert metrics["long_passes"].numerator == Decimal("8")
    assert metrics["long_passes"].denominator == Decimal("13")
    assert metrics["accurate_long_passes"].value == Decimal("8")
    assert metrics["errors_leading_to_goal"].value == Decimal("1")

    # Clamp impossible ratio (goals > total_shots)
    bad = {m.key: m for m in provider._metrics({"goals": 2, "total_shots": 1})}
    assert bad["shots"].numerator is None and bad["shots"].denominator is None

    # Extra-time stoppage clamping (126 -> 120)
    et_payload = {
        "event": _sample_event(status="aet", extra_time_score={"home": 1, "away": 0}),
        "player_stats": {"event_id": 1112, "player_stats": [{**_sample_player_stats()["player_stats"][0], "minutes_played": 126}]},
        "lineups": _sample_lineups(),
    }
    et_bundle = provider.normalize_fixture(et_payload)
    assert et_bundle.participations[0].minutes == 120


def test_bzzoiro_campaign_policies_and_v20_formula_validate():
    for name in (
        "bzzoiro-domestic-title-1.0.json",
        "bzzoiro-ucl-title-1.0.json",
        "bzzoiro-national-major-title-1.0.json",
    ):
        data = json.loads((Path("campaign_policies") / name).read_text(encoding="utf-8"))
        checksum = validate_campaign_policy(data["config"])
        assert len(checksum) == 64

    v20 = json.loads(Path("scoring_formulas/v2_0.json").read_text(encoding="utf-8"))
    assert len(validate_formula(v20)) == 64
    assert v20["position_source"] == "provider_profile_with_reviewed_fallback"
    assert set(v20["achievements"]["policy_versions"]) == {
        "bzzoiro:1",
        "bzzoiro:3",
        "bzzoiro:4",
        "bzzoiro:5",
        "bzzoiro:6",
        "bzzoiro:7",
        "bzzoiro:27",
        "bzzoiro:30",
        "bzzoiro:64",
        "bzzoiro:66",
        "bzzoiro:67",
        "bzzoiro:68",
        "bzzoiro:69",
    }


@pytest.mark.django_db
@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_replay_fixture_and_end_to_end_v20_scoring():
    season = Season.objects.create(
        name="2026/27",
        slug="2026-27",
        starts_on=date(2026, 8, 1),
        ends_on=date(2027, 5, 31),
        is_current=True,
    )
    for cid, ctype, part in (
        ("1", "DOMESTIC_LEAGUE", "CLUB"),
        ("3", "DOMESTIC_LEAGUE", "CLUB"),
        ("4", "DOMESTIC_LEAGUE", "CLUB"),
        ("5", "DOMESTIC_LEAGUE", "CLUB"),
        ("6", "DOMESTIC_LEAGUE", "CLUB"),
        ("7", "UCL", "CLUB"),
    ):
        comp = Competition.objects.create(
            provider="bzzoiro",
            provider_id=cid,
            name=f"Comp {cid}",
            slug=f"bzz-{cid}",
            competition_type=ctype,
            participant_type=part,
            is_tracked=True,
        )
        CompetitionSeason.objects.create(
            competition=comp,
            season=season,
            provider_season_id=f"{cid}:1058",
            ends_on=season.ends_on,
        )
    # Tracked non-annual national competitions are recognized by prepare_season_achievements.
    for nid in ("27", "30", "64", "66", "67", "68", "69"):
        Competition.objects.create(
            provider="bzzoiro",
            provider_id=nid,
            name=f"National {nid}",
            slug=f"bzz-nat-{nid}",
            competition_type="CUP",
            participant_type="NATIONAL",
            is_tracked=True,
        )
    edition = CompetitionSeason.objects.get(competition__provider_id="4", season=season)
    provider = BzzoiroProvider(Mock())
    raw_payload = {
        "event": _sample_event(event_date="2026-08-10T18:45:00+00:00"),
        "player_stats": _sample_player_stats(),
        "lineups": _sample_lineups(),
    }
    bundle = provider.normalize_fixture(raw_payload)
    fixture = ingest_fixture_bundle(bundle, edition, provider="bzzoiro", request_path="/events/1112/")
    assert fixture.stats_ingested_at is not None

    # Replay fixture from retained payload
    replayed = replay_fixture(provider, "1112")
    assert replayed.pk == fixture.pk

    # Give players enough minutes across a second fixture to clear early-season eligibility (180m)
    raw_payload_2 = {
        "event": _sample_event(event_id=1113, event_date="2026-08-17T18:45:00+00:00"),
        "player_stats": {**_sample_player_stats(), "event_id": 1113},
        "lineups": {**_sample_lineups(), "event_id": 1113},
    }
    ingest_fixture_bundle(provider.normalize_fixture(raw_payload_2), edition, provider="bzzoiro")

    # Sync targeted Bzzoiro profiles
    profiles_data = {
        "2177": {"id": 2177, "name": "Gleison Bremer", "position": "D", "specific_position": "CB", "date_of_birth": "1997-03-18", "height_cm": 188, "preferred_foot": "right"},
        "2191": {"id": 2191, "name": "Michele Di Gregorio", "position": "G", "specific_position": "GK", "date_of_birth": "1997-07-27", "height_cm": 187, "preferred_foot": "right"},
        "2189": {"id": 2189, "name": "Juan Cabal", "position": "D", "specific_position": "LB", "date_of_birth": "2001-01-08", "height_cm": 186, "preferred_foot": "left"},
        "1297": {"id": 1297, "name": "Marco Carnesecchi", "position": "G", "specific_position": "GK", "date_of_birth": "2000-07-01", "height_cm": 191, "preferred_foot": "right"},
        "1303": {"id": 1303, "name": "Marten de Roon", "position": "M", "specific_position": "DM", "date_of_birth": "1991-03-29", "height_cm": 185, "preferred_foot": "right"},
        "1305": {"id": 1305, "name": "Charles De Ketelaere", "position": "F", "specific_position": "CF", "date_of_birth": "2001-03-10", "height_cm": 192, "preferred_foot": "left"},
    }
    provider.get_player_profile = Mock(side_effect=lambda pid: profiles_data[str(pid)])
    sync_result = sync_bzzoiro_profiles(provider)
    assert sync_result["updated"] == 6 and sync_result["unavailable"] == 0
    assert PlayerPositionProfile.objects.filter(player__provider="bzzoiro").count() == 6

    formula = _load_formula("2.0")
    cutoff = datetime(2026, 8, 20, 23, 59, tzinfo=timezone.utc)
    rebuild_elo(season)
    recompute_scores(season, formula, cutoff)
    issues = check_quality(season, cutoff)
    assert [i for i in issues if i[0] == "ERROR"] == []

    bremer_score = PlayerSeasonScore.objects.get(
        season=season, formula=formula, player__provider_id="2177"
    )
    assert bremer_score.eligible is True
    for key in ("aerial_duel_win_rate", "clearances_per90", "recoveries_per90", "errors_leading_to_goal_per90"):
        assert bremer_score.metric_breakdown[key]["active"] is True

    gk_score = PlayerSeasonScore.objects.get(
        season=season, formula=formula, player__provider_id="1297"
    )
    assert gk_score.eligible is True
    for key in ("long_pass_accuracy", "accurate_long_passes_per90", "errors_leading_to_goal_per90"):
        assert gk_score.metric_breakdown[key]["active"] is True

    snapshot = publish(season, formula, cutoff)
    assert snapshot.is_public is True
    assert snapshot.coverage_summary["position_profiles"]["source"] == "provider.player_profile.position"
    assert snapshot.coverage_summary["position_profiles"]["unavailable_players"] == 0


@pytest.mark.django_db
def test_bridge_bzzoiro_players_auto_and_ambiguous():
    old_season = Season.objects.create(
        name="2025/26", slug="2025-26", starts_on=date(2025, 8, 1), ends_on=date(2026, 5, 31), is_published=True
    )
    new_season = Season.objects.create(
        name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=True, is_published=True
    )
    old_comp = Competition.objects.create(provider="api_football", provider_id="135", name="Serie A", slug="serie-a-af", competition_type="DOMESTIC_LEAGUE")
    new_comp = Competition.objects.create(provider="bzzoiro", provider_id="4", name="Serie A", slug="serie-a-bzz", competition_type="DOMESTIC_LEAGUE")
    old_team = Team.objects.create(provider="api_football", provider_id="499", name="Atalanta", slug="atalanta-af")
    new_team = Team.objects.create(provider="bzzoiro", provider_id="71", name="Atalanta", slug="atalanta-bzz")
    old_cs = CompetitionSeason.objects.create(competition=old_comp, season=old_season, provider_season_id="135:2025")
    new_cs = CompetitionSeason.objects.create(competition=new_comp, season=new_season, provider_season_id="4:1058")
    old_fix = Fixture.objects.create(
        provider="api_football", provider_id="af-1", competition_season=old_cs,
        home_team=old_team, away_team=Team.objects.create(provider="api_football", provider_id="500", name="Juve", slug="juve-af"),
        starts_at=datetime(2025, 10, 1, tzinfo=timezone.utc), status="FINISHED", home_score=1, away_score=1,
    )
    new_fix = Fixture.objects.create(
        provider="bzzoiro", provider_id="bzz-1", competition_season=new_cs,
        home_team=new_team, away_team=Team.objects.create(provider="bzzoiro", provider_id="73", name="Juve", slug="juve-bzz"),
        starts_at=datetime(2026, 10, 1, tzinfo=timezone.utc), status="FINISHED", home_score=1, away_score=1,
    )

    api_deroon = Player.objects.create(
        provider="api_football", provider_id="30412", name="Marten de Roon", slug="marten-de-roon",
        first_name="Marten", last_name="de Roon", birth_date=date(1991, 3, 29), primary_position=Position.MID,
    )
    bzz_deroon = Player.objects.create(
        provider="bzzoiro", provider_id="1303", name="M. de Roon", slug="m-de-roon-bzz",
        birth_date=date(1991, 3, 29), primary_position=Position.MID,
    )
    PlayerFixture.objects.create(fixture=new_fix, player=bzz_deroon, team=new_team, opponent=new_fix.away_team, position=Position.MID, minutes=80)
    PlayerTeamSeason.objects.create(player=bzz_deroon, team=new_team, season=new_season, competition_season=new_cs)

    # Ambiguous player (missing birth_date)
    Player.objects.create(provider="api_football", provider_id="555", name="Alex Smith", slug="alex-smith-af", primary_position=Position.FWD)
    bzz_ambig = Player.objects.create(provider="bzzoiro", provider_id="999", name="Alex Smith", slug="alex-smith-bzz", birth_date=None, primary_position=Position.FWD)
    PlayerFixture.objects.create(fixture=new_fix, player=bzz_ambig, team=new_team, opponent=new_fix.away_team, position=Position.FWD, minutes=10)

    candidates = find_bridge_candidates(season=new_season)
    assert len(candidates["auto_matched"]) == 1
    assert candidates["auto_matched"][0][0].pk == bzz_deroon.pk
    assert candidates["auto_matched"][0][1].pk == api_deroon.pk
    assert len(candidates["ambiguous"]) == 1
    assert candidates["ambiguous"][0][0].pk == bzz_ambig.pk

    applied = apply_bridge_matches(
        candidates["auto_matched"],
        source_path="docs/test_bridge.json",
        source_sha256="a" * 64,
    )
    assert applied["created_aliases"] == 1
    assert applied["moved_fixtures"] == 1
    assert PlayerIdentityAlias.objects.filter(alias_player=bzz_deroon, canonical_player=api_deroon).exists()
    bzz_deroon.refresh_from_db()
    assert bzz_deroon.active is False

    # Unified player_detail history across both seasons
    f15 = _load_formula("1.6")
    s_old = RankingSnapshot.objects.create(season=old_season, formula=f15, published_at=datetime(2026, 5, 31, tzinfo=timezone.utc), cutoff_at=datetime(2026, 5, 31, tzinfo=timezone.utc), is_public=True)
    s_new = RankingSnapshot.objects.create(season=new_season, formula=f15, published_at=datetime(2026, 10, 5, tzinfo=timezone.utc), cutoff_at=datetime(2026, 10, 5, tzinfo=timezone.utc), is_public=True)
    RankingEntry.objects.create(snapshot=s_old, player=api_deroon, team=old_team, position=Position.MID, rank=12, score=Decimal("72.5"), minutes=2400)
    RankingEntry.objects.create(snapshot=s_new, player=api_deroon, team=new_team, position=Position.MID, rank=9, score=Decimal("75.1"), minutes=320)
    assert old_fix.pk != new_fix.pk

    client = Client()
    resp = client.get(reverse("player_detail", args=[bzz_deroon.slug]))
    assert resp.status_code == 301
    assert resp["Location"] == reverse("player_detail", args=[api_deroon.slug])
    detail = client.get(reverse("player_detail", args=[api_deroon.slug]))
    assert detail.status_code == 200
    assert "2025/26" in detail.content.decode()
    assert "2026/27" in detail.content.decode()


@pytest.mark.django_db
def test_cutover_season_to_bzzoiro_dry_run_apply_and_guard():
    s25 = Season.objects.create(name="2025/26", slug="2025-26", starts_on=date(2025, 8, 1), ends_on=date(2026, 5, 31), is_published=True)
    s26 = Season.objects.create(name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=True, is_published=True)
    comp = Competition.objects.create(provider="api_football", provider_id="39", name="PL", slug="pl", competition_type="DOMESTIC_LEAGUE")
    t1 = Team.objects.create(provider="api_football", provider_id="1", name="Team A", slug="a")
    t2 = Team.objects.create(provider="api_football", provider_id="2", name="Team B", slug="b")
    p = Player.objects.create(provider="api_football", provider_id="10", name="Player Ten", slug="player-ten", primary_position=Position.FWD)
    cs25 = CompetitionSeason.objects.create(competition=comp, season=s25, provider_season_id="39:2025")
    cs26 = CompetitionSeason.objects.create(competition=comp, season=s26, provider_season_id="39:2026")
    TeamCompetitionSeason.objects.create(team=t1, competition_season=cs26)
    PlayerTeamSeason.objects.create(player=p, team=t1, season=s26, competition_season=cs26)
    f25 = Fixture.objects.create(provider="api_football", provider_id="f25", competition_season=cs25, home_team=t1, away_team=t2, starts_at=datetime(2025, 9, 1, tzinfo=timezone.utc), status="FINISHED", home_score=1, away_score=0)
    f26 = Fixture.objects.create(provider="api_football", provider_id="f26", competition_season=cs26, home_team=t1, away_team=t2, starts_at=datetime(2026, 9, 1, tzinfo=timezone.utc), status="FINISHED", home_score=2, away_score=0)
    PlayerFixture.objects.create(fixture=f26, player=p, team=t1, opponent=t2, position=Position.FWD, minutes=90)
    RawProviderPayload.objects.create(provider="api_football", resource_type="fixture", provider_resource_id="f26", request_path="/fixtures", payload={}, payload_sha256="b" * 64, http_status=200)
    formula = _load_formula("1.6")
    snap26 = RankingSnapshot.objects.create(season=s26, formula=formula, published_at=datetime(2026, 9, 7, tzinfo=timezone.utc), cutoff_at=datetime(2026, 9, 7, tzinfo=timezone.utc), is_public=True)
    PlayerSeasonScore.objects.create(season=s26, player=p, formula=formula, as_of=snap26.cutoff_at, position=Position.FWD, eligible=True, minutes=90, appearances=1)

    # Dry run makes no changes
    call_command("cutover_season_to_bzzoiro", "--season", "2026-27")
    assert Fixture.objects.filter(pk=f26.pk).exists()
    assert RankingSnapshot.objects.get(pk=snap26.pk).is_public is True

    # Guard refuses when WinningCampaign exists
    policy_data = json.loads(Path("campaign_policies/domestic-title-1.0.json").read_text(encoding="utf-8"))
    policy = CampaignPolicy.objects.create(version=policy_data["version"], config=policy_data["config"])
    campaign = WinningCampaign.objects.create(
        edition=cs26, winner=t1, policy=policy, awarded_at=datetime(2027, 5, 25, tzinfo=timezone.utc),
        expected_matches=38, is_complete=False,
    )
    with pytest.raises(CommandError, match="WinningCampaign"):
        call_command("cutover_season_to_bzzoiro", "--season", "2026-27", "--apply")
    campaign.delete()

    # Apply removes only 2026/27 api_football operational rows and hides snapshot
    call_command("cutover_season_to_bzzoiro", "--season", "2026-27", "--apply")
    assert not Fixture.objects.filter(pk=f26.pk).exists()
    assert not CompetitionSeason.objects.filter(pk=cs26.pk).exists()
    assert not PlayerSeasonScore.objects.filter(season=s26).exists()
    assert RankingSnapshot.objects.get(pk=snap26.pk).is_public is False

    # Archive + entities completely preserved
    assert Fixture.objects.filter(pk=f25.pk).exists()
    assert CompetitionSeason.objects.filter(pk=cs25.pk).exists()
    assert Player.objects.filter(pk=p.pk).exists()
    assert Team.objects.filter(pk=t1.pk).exists()
    assert RawProviderPayload.objects.filter(provider="api_football", provider_resource_id="f26").exists()


@pytest.mark.django_db
@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_sync_bzzoiro_profiles_use_squads_and_name_repair():
    season = Season.objects.create(name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=True)
    comp = Competition.objects.create(provider="bzzoiro", provider_id="1", name="PL", slug="pl-bzz", competition_type="DOMESTIC_LEAGUE")
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="1:1058")
    t1 = Team.objects.create(provider="bzzoiro", provider_id="9", name="Home", slug="home-bzz")
    t2 = Team.objects.create(provider="bzzoiro", provider_id="10", name="Away", slug="away-bzz")
    fix = Fixture.objects.create(
        provider="bzzoiro", provider_id="e1", competition_season=cs, home_team=t1, away_team=t2,
        starts_at=datetime(2026, 9, 1, tzinfo=timezone.utc), status="FINISHED", home_score=1, away_score=0,
    )
    p1 = Player.objects.create(provider="bzzoiro", provider_id="101", name="Player 101", slug="player-101")
    p2 = Player.objects.create(provider="bzzoiro", provider_id="202", name="Player 202", slug="player-202")
    PlayerFixture.objects.create(fixture=fix, player=p1, team=t1, opponent=t2, position=Position.UNKNOWN, minutes=90)
    PlayerFixture.objects.create(fixture=fix, player=p2, team=t1, opponent=t2, position=Position.UNKNOWN, minutes=45)

    provider = BzzoiroProvider(Mock())
    provider._request = Mock(
        return_value={
            "team_id": 9,
            "count": 1,
            "players": [
                {"id": 101, "name": "Real Squad Player", "short_name": "R. Player", "position": "D", "date_of_birth": "1998-05-10"},
            ],
        }
    )
    provider.get_player_profile = Mock(
        return_value={"id": 202, "name": "Fallback Player", "short_name": "F. Player", "position": "M", "specific_position": "CM", "date_of_birth": "2000-02-03", "height_cm": 182}
    )

    result = sync_bzzoiro_profiles(provider, use_squads=True)
    assert result == {"requested": 2, "updated": 2, "unavailable": 0, "from_squads": 1, "from_profiles": 1}
    assert provider._request.call_count == 1
    assert provider.get_player_profile.call_count == 1
    p1.refresh_from_db()
    p2.refresh_from_db()
    assert p1.name == "Real Squad Player" and p1.common_name == "R. Player" and p1.primary_position == Position.DEF
    assert p2.name == "Fallback Player" and p2.detailed_position == "CM" and p2.primary_position == Position.MID
    assert PlayerPositionProfile.objects.get(player=p1).source_payload.resource_type == "team_squad"
    assert PlayerPositionProfile.objects.get(player=p2).source_payload.resource_type == "player_profile"


@pytest.mark.django_db
@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_sync_fixtures_passes_provider_fixture_and_creates_memberships():
    season = Season.objects.create(name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=True)
    comp = Competition.objects.create(provider="bzzoiro", provider_id="4", name="Serie A", slug="bzz-4", competition_type="DOMESTIC_LEAGUE", is_tracked=True)
    cs = CompetitionSeason.objects.create(competition=comp, season=season, provider_season_id="4:1375")
    provider = BzzoiroProvider(Mock())
    meta = provider._normalize_fixture_meta(_sample_event(event_id=1112, season_id=1375))
    provider.list_fixtures = Mock(return_value=[meta])
    bundle = provider.normalize_fixture({"event": _sample_event(event_id=1112, season_id=1375), "player_stats": _sample_player_stats(), "lineups": _sample_lineups()})
    provider.get_fixture_details = Mock(return_value=bundle)

    imported, failures = sync_fixtures(provider, season, date(2026, 9, 1), date(2026, 9, 30))
    assert imported == 1 and failures == []
    # Passed full ProviderFixture (not bare string ID) so raw_payload is reused
    passed_arg = provider.get_fixture_details.call_args.args[0]
    assert passed_arg is meta
    assert TeamCompetitionSeason.objects.filter(competition_season=cs).count() == 2


@pytest.mark.django_db
def test_cutover_setup_bzzoiro_and_set_current():
    s25 = Season.objects.create(name="2025/26", slug="2025-26", starts_on=date(2025, 8, 1), ends_on=date(2026, 5, 31), is_current=True, is_published=True)
    s26 = Season.objects.create(name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=False, is_published=False)
    old_comp = Competition.objects.create(provider="api_football", provider_id="39", name="PL", slug="pl-af", competition_type="DOMESTIC_LEAGUE")
    cs25 = CompetitionSeason.objects.create(competition=old_comp, season=s25, provider_season_id="39:2025")
    CompetitionSeason.objects.create(competition=old_comp, season=s26, provider_season_id="39:2026")

    # Dry run does not mutate anything
    call_command("cutover_season_to_bzzoiro", "--season", "2026-27", "--setup-bzzoiro", "--set-current")
    assert Competition.objects.filter(provider="bzzoiro").count() == 0
    assert Season.objects.get(pk=s26.pk).is_current is False

    # Apply bootstraps all 13 competitions, 8 editions, 3 policies, active v2.0, and sets is_current
    call_command("cutover_season_to_bzzoiro", "--season", "2026-27", "--apply", "--setup-bzzoiro", "--set-current")
    assert Competition.objects.filter(provider="bzzoiro", is_tracked=True).count() == 13
    assert CompetitionSeason.objects.filter(season=s26, competition__provider="bzzoiro").count() == 8
    assert CampaignPolicy.objects.filter(version__startswith="bzzoiro-").count() == 3
    assert ScoringFormula.objects.get(is_active=True).version == "2.0"
    assert CompetitionSeason.objects.get(season=s26, competition__provider_id="7").context_policy.version == "bzzoiro-ucl-1.0"
    assert CompetitionSeason.objects.get(season=s26, competition__provider_id="64").context_policy.version == "bzzoiro-national-major-1.0"
    assert CompetitionSeason.objects.get(season=s26, competition__provider_id="68").context_policy.version == "bzzoiro-national-major-1.0"
    assert Season.objects.get(pk=s26.pk).is_current is True
    assert Season.objects.get(pk=s25.pk).is_current is False
    # 2025-26 untouched
    assert CompetitionSeason.objects.filter(pk=cs25.pk).exists()
    assert not CompetitionSeason.objects.filter(season=s26, competition__provider="api_football").exists()


@pytest.mark.django_db
@override_settings(BZZOIRO_API_KEY="secret", BZZOIRO_REQUEST_INTERVAL_SECONDS=0.0)
def test_publish_rankings_allow_unavailable_flag():
    season = Season.objects.create(name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31), is_current=True)
    call_command("cutover_season_to_bzzoiro", "--season", "2026-27", "--apply", "--setup-bzzoiro")
    edition = CompetitionSeason.objects.get(season=season, competition__provider_id="4")
    ucl_edition = CompetitionSeason.objects.get(season=season, competition__provider_id="7")
    provider = BzzoiroProvider(Mock())
    for eid, dt in ((1112, "2026-08-10T18:45:00+00:00"), (1113, "2026-08-17T18:45:00+00:00")):
        ingest_fixture_bundle(
            provider.normalize_fixture({
                "event": _sample_event(event_id=eid, season_id=1375, event_date=dt),
                "player_stats": {**_sample_player_stats(), "event_id": eid},
                "lineups": {**_sample_lineups(), "event_id": eid},
            }),
            edition,
            provider="bzzoiro",
        )
    # Add an unavailable early UCL qualifier fixture
    Fixture.objects.create(
        provider="bzzoiro",
        provider_id="ucl-qr1",
        competition_season=ucl_edition,
        home_team=Team.objects.get(provider="bzzoiro", provider_id="73"),
        away_team=Team.objects.get(provider="bzzoiro", provider_id="71"),
        starts_at=datetime(2026, 7, 10, 18, 0, tzinfo=timezone.utc),
        status="FINISHED",
        home_score=1,
        away_score=0,
        stage_name="qualification-round-1",
        player_data_unavailable_at=datetime(2026, 8, 18, 0, 0, tzinfo=timezone.utc),
    )
    provider.get_player_profile = Mock(
        side_effect=lambda pid: {
            "2177": {"id": 2177, "name": "Gleison Bremer", "position": "D"},
            "2191": {"id": 2191, "name": "Michele Di Gregorio", "position": "G"},
            "2189": {"id": 2189, "name": "Juan Cabal", "position": "D"},
            "1297": {"id": 1297, "name": "Marco Carnesecchi", "position": "G"},
            "1303": {"id": 1303, "name": "Marten de Roon", "position": "M"},
            "1305": {"id": 1305, "name": "Charles De Ketelaere", "position": "F"},
        }[str(pid)]
    )
    sync_bzzoiro_profiles(provider)
    formula = ScoringFormula.objects.get(version="2.0")
    cutoff = datetime(2026, 8, 20, 23, 59, tzinfo=timezone.utc)
    rebuild_elo(season)
    recompute_scores(season, formula, cutoff)

    # Strict default rejects unavailable fixture
    with pytest.raises(ValueError, match="completed_fixture_without_player_stats"):
        call_command("publish_rankings", "--season", "2026-27", "--cutoff", cutoff.isoformat())

    # --allow-unavailable succeeds and records covered_matches policy
    call_command("publish_rankings", "--season", "2026-27", "--cutoff", cutoff.isoformat(), "--allow-unavailable")
    snap = RankingSnapshot.objects.get(season=season, formula=formula, cutoff_at=cutoff)
    assert snap.is_public is True
    assert snap.coverage_summary["policy"] == "covered_matches"
    assert snap.coverage_summary["unavailable"] == 1


@pytest.mark.django_db
def test_v20_overrides_sha256_and_hydrate_api_football_metadata():
    import hashlib

    v20 = json.loads(Path("scoring_formulas/v2_0.json").read_text(encoding="utf-8"))
    overrides = v20["position_overrides"]
    assert len(overrides) == 16
    expected_v2_sha = hashlib.sha256(Path("docs/position_overrides_v2.md").read_bytes()).hexdigest()
    for key, entry in overrides.items():
        if key == "api_football:19617":
            assert entry["source_path"] == "docs/position_overrides.md"
        else:
            assert entry["source_path"] == "docs/position_overrides_v2.md"
            assert entry["source_sha256"] == expected_v2_sha
            assert entry["position"] == "FWD"

    # Hydrate missing birth_date/first_name/last_name from retained profile page payloads
    p = Player.objects.create(provider="api_football", provider_id="386828", name="Lamine Yamal", slug="lamine-yamal")
    RawProviderPayload.objects.create(
        provider="api_football",
        resource_type="player_profile_page",
        provider_resource_id="gen1:1",
        request_path="/players/profiles?page=1",
        payload={
            "response": [
                {
                    "player": {
                        "id": 386828,
                        "firstname": "Lamine",
                        "lastname": "Yamal Nasraoui Ebana",
                        "birth": {"date": "2007-07-13"},
                    }
                }
            ]
        },
        payload_sha256="c" * 64,
        http_status=200,
    )
    res = hydrate_api_football_player_metadata()
    assert res == {"scanned_pages": 1, "updated": 1}
    p.refresh_from_db()
    assert p.birth_date == date(2007, 7, 13)
    assert p.first_name == "Lamine"
    assert p.last_name == "Yamal Nasraoui Ebana"
