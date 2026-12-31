from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import json
import re
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image

from apps.football.models import Player, Position, Season, Team
from apps.rankings.models import RankingEntry, RankingSnapshot
from apps.rankings.services.og import render_edition_og
from apps.scoring.models import ScoringFormula


def _make_metrics(position):
    if position == Position.FWD:
        return {
            "goals_per90": {"label": "Goals / 90", "raw_value": 0.92, "percentile": 98.0, "active": True},
            "assists_per90": {"label": "Assists / 90", "raw_value": 0.41, "percentile": 91.0, "active": True},
        }
    if position == Position.MID:
        return {
            "key_passes_per90": {"label": "Key passes / 90", "raw_value": 3.15, "percentile": 96.0, "active": True},
            "pass_accuracy": {"label": "Pass accuracy", "raw_value": 0.914, "percentile": 94.0, "active": True},
        }
    if position == Position.DEF:
        return {
            "duel_win_rate": {"label": "Duel win rate", "raw_value": 0.782, "percentile": 95.0, "active": True},
            "interceptions_per90": {"label": "Interceptions / 90", "raw_value": 1.85, "percentile": 92.0, "active": True},
        }
    return {
        "save_percentage": {"label": "Save percentage", "raw_value": 0.814, "percentile": 97.0, "active": True},
        "clean_sheet_rate": {"label": "Clean-sheet rate", "raw_value": 0.52, "percentile": 93.0, "active": True},
    }


def _extract_json_ld(html: str) -> dict:
    match = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert match, "Expected JSON-LD script block"
    return json.loads(match.group(1))


def _og_tags(html: str) -> dict:
    head = BeautifulSoup(html, "html.parser").head
    assert head is not None
    result = {}
    for tag in head.select("meta[property^='og:']"):
        assert tag["property"] not in result, f"Duplicate OG tag: {tag['property']}"
        result[tag["property"]] = tag["content"]
    return result


@pytest.fixture
def awards_data(db):
    cache.clear()
    formula = ScoringFormula.objects.create(
        version="2.0", name="V2.0", config={}, checksum_sha256="awards-test", is_active=True
    )
    team_a = Team.objects.create(provider="mock", provider_id="ta", name="Real Madrid")
    team_b = Team.objects.create(provider="mock", provider_id="tb", name="Arsenal FC")
    team_c = Team.objects.create(provider="mock", provider_id="tc", name="Liverpool FC")

    players = {
        "mbappe": Player.objects.create(provider="mock", provider_id="p1", name="Kylian Mbappé", slug="kylian-mbappe", primary_position=Position.FWD),
        "saka": Player.objects.create(provider="mock", provider_id="p2", name="Bukayo Saka", slug="bukayo-saka", primary_position=Position.FWD),
        "kane": Player.objects.create(provider="mock", provider_id="p3", name="Harry Kane", slug="harry-kane", primary_position=Position.FWD),
        "odegaard": Player.objects.create(provider="mock", provider_id="p4", name="Martin Ødegaard", slug="martin-odegaard", primary_position=Position.MID),
        "pedri": Player.objects.create(provider="mock", provider_id="p5", name="Pedri", slug="pedri", primary_position=Position.MID),
        "rudiger": Player.objects.create(provider="mock", provider_id="p6", name="Antonio Rüdiger", slug="antonio-rudiger", primary_position=Position.DEF),
        "saliba": Player.objects.create(provider="mock", provider_id="p7", name="William Saliba", slug="william-saliba", primary_position=Position.DEF),
        "alisson": Player.objects.create(provider="mock", provider_id="p8", name="Alisson Becker", slug="alisson-becker", primary_position=Position.GK),
        "raya": Player.objects.create(provider="mock", provider_id="p9", name="David Raya", slug="david-raya", primary_position=Position.GK),
        "early_only": Player.objects.create(provider="mock", provider_id="p10", name="Early Leader", slug="early-leader", primary_position=Position.FWD),
        "current_star": Player.objects.create(provider="mock", provider_id="p11", name="Live Race Star", slug="live-race-star", primary_position=Position.FWD),
        "invalid_zero": Player.objects.create(provider="mock", provider_id="0", name="Mock Zero", slug="mock-zero", primary_position=Position.FWD),
    }

    s_2024 = Season.objects.create(
        name="2023/24", slug="2023-24", starts_on=date(2023, 8, 1), ends_on=date(2024, 5, 31),
        is_current=False, is_published=True,
    )
    s_2025 = Season.objects.create(
        name="2024/25", slug="2024-25", starts_on=date(2024, 8, 1), ends_on=date(2025, 5, 31),
        is_current=False, is_published=True,
    )
    s_current = Season.objects.create(
        name="2025/26", slug="2025-26", starts_on=date(2025, 8, 1), ends_on=date(2026, 5, 31),
        is_current=True, is_published=True,
    )

    # Earlier non-latest snapshot in 2024/25 where `early_only` led #1 (must NOT earn an award!)
    c_2025 = datetime(2025, 6, 1, 12, 0, tzinfo=timezone.utc)
    early_snap = RankingSnapshot.objects.create(
        season=s_2025, formula=formula, cutoff_at=c_2025 - timedelta(days=30),
        published_at=c_2025 - timedelta(days=30), is_public=True,
    )
    RankingEntry.objects.create(
        snapshot=early_snap, player=players["early_only"], team=team_b,
        position=Position.FWD, rank=1, score=Decimal("91.0000"), minutes=1200,
    )

    # Final 2024/25 snapshot (partial coverage to verify disclosure)
    snap_2025 = RankingSnapshot.objects.create(
        season=s_2025, formula=formula, cutoff_at=c_2025, published_at=c_2025, is_public=True,
        coverage_summary={"incomplete": True, "percent": 94.5, "covered": 170, "expected": 180, "unavailable": 10, "gaps": []},
    )
    trophies = {
        "enabled": True, "score": "50.0", "points": "5.0", "points_cap": "10", "weight": "0.05",
        "campaigns": [{"competition": "Champions League", "team": "Real Madrid", "contribution_percent": "88.0", "title_points": "5", "earned_points": "4.4"}],
    }
    RankingEntry.objects.create(snapshot=snap_2025, player=players["mbappe"], team=team_a, position=Position.FWD, rank=1, score=Decimal("88.4600"), minutes=2900, metric_breakdown=_make_metrics(Position.FWD), context_summary={"average_opponent_elo": 1582.4, "achievements": trophies})
    RankingEntry.objects.create(snapshot=snap_2025, player=players["saka"], team=team_b, position=Position.FWD, rank=2, score=Decimal("86.0500"), minutes=2700, metric_breakdown=_make_metrics(Position.FWD))
    RankingEntry.objects.create(snapshot=snap_2025, player=players["kane"], team=team_a, position=Position.FWD, rank=3, score=Decimal("84.1000"), minutes=2800, metric_breakdown=_make_metrics(Position.FWD))
    RankingEntry.objects.create(snapshot=snap_2025, player=players["odegaard"], team=team_b, position=Position.MID, rank=1, score=Decimal("84.1200"), minutes=2600, metric_breakdown=_make_metrics(Position.MID), context_summary={"average_opponent_elo": 1560.1})
    RankingEntry.objects.create(snapshot=snap_2025, player=players["pedri"], team=team_a, position=Position.MID, rank=2, score=Decimal("82.2700"), minutes=2500, metric_breakdown=_make_metrics(Position.MID))
    RankingEntry.objects.create(snapshot=snap_2025, player=players["rudiger"], team=team_a, position=Position.DEF, rank=1, score=Decimal("82.7500"), minutes=3000, metric_breakdown=_make_metrics(Position.DEF), context_summary={"average_opponent_elo": 1571.0})
    RankingEntry.objects.create(snapshot=snap_2025, player=players["saliba"], team=team_b, position=Position.DEF, rank=2, score=Decimal("81.1100"), minutes=2950, metric_breakdown=_make_metrics(Position.DEF))
    RankingEntry.objects.create(snapshot=snap_2025, player=players["alisson"], team=team_c, position=Position.GK, rank=1, score=Decimal("85.3000"), minutes=2880, metric_breakdown=_make_metrics(Position.GK), context_summary={"average_opponent_elo": 1568.5})
    RankingEntry.objects.create(snapshot=snap_2025, player=players["raya"], team=team_b, position=Position.GK, rank=2, score=Decimal("83.2000"), minutes=3060, metric_breakdown=_make_metrics(Position.GK))
    # Invalid provider_id="0" entry must be excluded
    RankingEntry.objects.create(snapshot=snap_2025, player=players["invalid_zero"], team=team_a, position=Position.FWD, rank=99, score=Decimal("99.9900"), minutes=900)

    # Final 2023/24 snapshot (Mbappe and Alisson repeat -> 2x Merit dynasties!)
    c_2024 = datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc)
    snap_2024 = RankingSnapshot.objects.create(
        season=s_2024, formula=formula, cutoff_at=c_2024, published_at=c_2024, is_public=True,
    )
    RankingEntry.objects.create(snapshot=snap_2024, player=players["mbappe"], team=team_a, position=Position.FWD, rank=1, score=Decimal("87.9000"), minutes=2800, metric_breakdown=_make_metrics(Position.FWD))
    RankingEntry.objects.create(snapshot=snap_2024, player=players["kane"], team=team_b, position=Position.FWD, rank=2, score=Decimal("86.4000"), minutes=2700, metric_breakdown=_make_metrics(Position.FWD))
    RankingEntry.objects.create(snapshot=snap_2024, player=players["pedri"], team=team_a, position=Position.MID, rank=1, score=Decimal("83.5000"), minutes=2400, metric_breakdown=_make_metrics(Position.MID))
    RankingEntry.objects.create(snapshot=snap_2024, player=players["saliba"], team=team_b, position=Position.DEF, rank=1, score=Decimal("81.4000"), minutes=2900, metric_breakdown=_make_metrics(Position.DEF))
    RankingEntry.objects.create(snapshot=snap_2024, player=players["alisson"], team=team_c, position=Position.GK, rank=1, score=Decimal("84.6000"), minutes=2790, metric_breakdown=_make_metrics(Position.GK))

    # Current in-progress season (MUST be excluded from /awards/*)
    c_cur = datetime(2025, 11, 1, 12, 0, tzinfo=timezone.utc)
    snap_cur = RankingSnapshot.objects.create(
        season=s_current, formula=formula, cutoff_at=c_cur, published_at=c_cur, is_public=True,
    )
    RankingEntry.objects.create(snapshot=snap_cur, player=players["current_star"], team=team_b, position=Position.FWD, rank=1, score=Decimal("90.0000"), minutes=900, metric_breakdown=_make_metrics(Position.FWD))

    yield {"players": players, "seasons": {"2024": s_2024, "2025": s_2025, "current": s_current}, "snapshots": {"2024": snap_2024, "2025": snap_2025, "current": snap_cur}}
    cache.clear()


def test_awards_hub_renders_completed_editions_dynasties_and_excludes_current(client, awards_data):
    response = client.get(reverse("awards_index"), secure=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert "The 2025 Merit · 2024/25 Season" in html
    assert "Kylian Mbappé" in html
    assert "Martin Ødegaard" in html
    assert "Antonio Rüdiger" in html
    assert "Alisson Becker" in html
    assert "+2.41 over #2" in html
    assert "Hall of Merit Dynasties" in html
    assert "2× Merit" in html
    assert "2024, 2025" in html
    assert "Year-by-Year Archive" in html
    assert "Partial coverage · 94.5%" in html
    # In-progress 2026 edition and invalid player_id="0" must NEVER appear
    assert "Live Race Star" not in html
    assert "2026" not in html or "2026" not in html.split('id="award-stage"')[1].split("</section>")[0]
    assert "Mock Zero" not in html
    assert "Early Leader" not in html
    # Complete duplicate-free SEO metadata & JSON-LD
    og = _og_tags(html)
    assert og["og:image"] == "https://testserver/awards/og-image/"
    assert og["og:image:secure_url"] == og["og:image"]
    assert og["og:image:type"] == "image/png"
    assert (int(og["og:image:width"]), int(og["og:image:height"])) == (1200, 630)
    assert 'twitter:card' in html and 'summary_large_image' in html
    ld = _extract_json_ld(html)
    assert ld["@type"] == "CollectionPage"
    assert len(ld["mainEntity"]["itemListElement"]) == 2


def test_awards_hub_preserves_merit_script_prefix(client, awards_data):
    from django.urls import clear_script_prefix, set_script_prefix

    with override_settings(
        STATIC_URL="/merit/static/",
        FORCE_SCRIPT_NAME="/merit",
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    ):
        set_script_prefix("/merit/")
        try:
            cache.clear()
            response = client.get(
                "/awards/2025/",
                SCRIPT_NAME="/merit",
                HTTP_HOST="testserver",
                HTTP_X_FORWARDED_PROTO="https",
            )
            assert response.status_code == 200
            og = _og_tags(response.content.decode())
            assert og["og:image"] == "https://testserver/merit/awards/2025/og-image/"
            assert og["og:image:secure_url"] == og["og:image"]
        finally:
            clear_script_prefix()


def test_awards_hub_empty_state_without_completed_seasons(client, db):
    cache.clear()
    response = client.get(reverse("awards_index"))
    assert response.status_code == 200
    assert "No completed award editions have been finalized yet." in response.content.decode()


def test_awards_htmx_year_switcher_and_invalid_year(client, awards_data):
    response = client.get(reverse("awards_index") + "?year=2024", HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    html = response.content.decode()
    assert "<html" not in html
    assert 'id="award-stage"' in html
    assert "The 2024 Merit · 2023/24 Season" in html
    assert "William Saliba" in html
    assert client.get(reverse("awards_index") + "?year=2026", HTTP_HX_REQUEST="true").status_code == 404
    assert client.get(reverse("awards_index") + "?year=abc").status_code == 404


def test_awards_edition_ceremony_podium_proof_and_guards(client, awards_data):
    response = client.get(reverse("awards_edition", args=[2025]), secure=True)
    assert response.status_code == 200
    html = response.content.decode()
    assert "2025 Merit Winners (2024/25)" in html
    assert "Bukayo Saka" in html and "−2.41" in html
    assert "Harry Kane" in html and "−4.36" in html
    assert "Champions League · Real Madrid" in html
    assert "1582" in html
    assert "Incomplete coverage:" not in html
    assert "← 2024 Merit" in html
    assert "2026 Merit →" not in html
    assert 'command="--copy"' in html and 'role="status"' in html
    assert "awards.js" in html
    assert "Kylian Mbappé (88.46)" in html
    og = _og_tags(html)
    assert og["og:image"] == "https://testserver/awards/2025/og-image/"
    assert (int(og["og:image:width"]), int(og["og:image:height"])) == (1200, 630)
    ld = _extract_json_ld(html)
    assert ld["@type"] == "CollectionPage"
    assert len(ld["mainEntity"]["itemListElement"]) == 4

    # In-progress current season year and unknown year must 404
    assert client.get(reverse("awards_edition", args=[2026])).status_code == 404
    assert client.get(reverse("awards_edition", args=[1999])).status_code == 404


def test_awards_season_slug_redirect_and_404s(client, awards_data):
    resp = client.get("/awards/2024-25/")
    assert resp.status_code == 301
    assert resp["Location"] == reverse("awards_edition", args=[2025])
    # Current season slug & unknown slug must 404
    assert client.get("/awards/2025-26/").status_code == 404
    assert client.get("/awards/nonexistent-slug/").status_code == 404


def test_awards_position_honour_rolls(client, awards_data):
    for slug, expected_title, expected_winner in (
        ("attackers", "Best Attackers by Year (2024–2025) — Merit Award", "Kylian Mbappé"),
        ("midfielders", "Best Midfielders by Year (2024–2025) — Merit Award", "Martin Ødegaard"),
        ("defenders", "Best Defenders by Year (2024–2025) — Merit Award", "Antonio Rüdiger"),
        ("goalkeepers", "Best Goalkeepers by Year (2024–2025) — Merit Award", "Alisson Becker"),
    ):
        response = client.get(reverse("awards_position", args=[slug]), secure=True)
        assert response.status_code == 200
        html = response.content.decode()
        assert expected_title in html
        assert expected_winner in html
        og = _og_tags(html)
        assert og["og:image"] == f"https://testserver/awards/{slug}/og-image/"
        _extract_json_ld(html)

    gk_html = client.get(reverse("awards_position", args=["goalkeepers"])).content.decode()
    assert "Most Decorated Goalkeepers" in gk_html
    assert "81.4%" in gk_html
    assert "David Raya" in gk_html
    assert client.get("/awards/wingers/").status_code == 404


def test_dynamic_og_image_endpoints_and_unicode(client, awards_data):
    with patch("apps.ingestion.providers.api_football.ApiFootballProvider._request", side_effect=AssertionError("No API calls")):
        for url in (
            reverse("awards_og_image"),
            reverse("awards_edition_og_image", args=[2025]),
            reverse("awards_position_og_image", args=["goalkeepers"]),
            reverse("awards_position_og_image", args=["attackers"]),
        ):
            assert not url.endswith(".png")
            resp = client.get(url)
            assert resp.status_code == 200
            assert resp["Content-Type"] == "image/png"
            with Image.open(BytesIO(resp.content)) as img:
                assert img.size == (1200, 630)
                assert img.format == "PNG"

    # Also ensure Unicode edition poster renders directly without error
    from apps.rankings.services.awards import edition_by_year
    ed, _ = edition_by_year(2025)
    raw = render_edition_og(ed)
    with Image.open(BytesIO(raw)) as img:
        assert img.size == (1200, 630)

    # Current season & unknown slugs must 404
    assert client.get(reverse("awards_edition_og_image", args=[2026])).status_code == 404
    assert client.get(reverse("awards_position_og_image", args=["invalid"])).status_code == 404


def test_empty_awards_og_image(client, db):
    cache.clear()
    resp = client.get(reverse("awards_og_image"))
    assert resp.status_code == 200
    assert resp["Content-Type"] == "image/png"
    with Image.open(BytesIO(resp.content)) as img:
        assert img.size == (1200, 630)


def test_awards_views_are_strictly_read_only(client, awards_data):
    cache.clear()
    with patch("apps.scoring.services.calculate.recompute_scores", side_effect=AssertionError("No recalc")), \
            patch("apps.rankings.services.publish.publish", side_effect=AssertionError("No publish")), \
            CaptureQueriesContext(connection) as queries:
        assert client.get(reverse("awards_index")).status_code == 200
        assert client.get(reverse("awards_edition", args=[2025])).status_code == 200
        assert client.get(reverse("awards_position", args=["goalkeepers"])).status_code == 200
    assert all(q["sql"].lstrip().upper().startswith("SELECT") for q in queries)


def test_site_wide_integration_nav_callout_badges_seo_and_sitemap(client, awards_data):
    # Homepage: Awards nav link + reigning callout WITHOUT leaking older player names
    home_html = client.get(reverse("home")).content.decode()
    nav = home_html.split('<nav aria-label="Main navigation">', 1)[1].split("</nav>", 1)[0]
    assert f'href="{reverse("awards_index")}"' in nav
    assert "Hall of Merit" in home_html
    assert "finalized edition" in home_html
    assert reverse("awards_edition", args=[2025]) in home_html
    assert "Kylian Mbappé" not in home_html
    assert "Alisson Becker" not in home_html

    # Player detail: 2x winner badge for Mbappé, NO badge for early-only leader or current-season leader
    mbappe_html = client.get(reverse("player_detail", args=["kylian-mbappe"])).content.decode()
    assert "2× Merit Winner" in mbappe_html
    assert reverse("awards_edition", args=[2025]) in mbappe_html
    assert reverse("awards_edition", args=[2024]) in mbappe_html

    early_html = client.get(reverse("player_detail", args=["early-leader"])).content.decode()
    assert "Merit Winner" not in early_html

    live_html = client.get(reverse("player_detail", args=["live-race-star"])).content.decode()
    assert "Merit Winner" not in live_html

    # Season archive cross-link
    season_html = client.get(reverse("season_archive", args=["2024-25"])).content.decode()
    assert "View the 2025 Merit Ceremony →" in season_html
    assert "Choose a position" in season_html

    # Season-aware ranking title & existing description preserved
    rank_html = client.get(reverse("ranking", args=["goalkeepers"]) + "?season=2024-25").content.decode()
    assert "<title>2024/25 Goalkeeper rankings</title>" in rank_html
    assert "2024/25 goalkeeper football rankings" in rank_html

    # Sitemap includes /awards/, position pages, and completed edition pages (NOT current 2026)
    sitemap_xml = client.get("/sitemap.xml").content.decode()
    assert "/awards/</loc>" in sitemap_xml
    assert "/awards/2025/</loc>" in sitemap_xml
    assert "/awards/2024/</loc>" in sitemap_xml
    assert "/awards/goalkeepers/</loc>" in sitemap_xml
    assert "/awards/2026/</loc>" not in sitemap_xml
