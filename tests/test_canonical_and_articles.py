import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from bs4 import BeautifulSoup
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

import test_player_seasons
from apps.core.articles import ARTICLES
from apps.football.models import Player, Position, Season, Team
from apps.rankings.models import RankingEntry, RankingSnapshot
from apps.scoring.models import ScoringFormula

player_seasons = test_player_seasons.player_seasons
pytestmark = pytest.mark.django_db


def _head_seo(response):
    assert response.status_code == 200
    head = BeautifulSoup(response.content, "html.parser").head
    assert head is not None
    canonical = head.select("link[rel='canonical']")
    assert len(canonical) == 1
    robots = head.select("meta[name='robots']")
    og = {}
    for tag in head.select("meta[property^='og:']"):
        assert tag["property"] not in og
        og[tag["property"]] = tag["content"]
    assert canonical[0]["href"] == og["og:url"]
    return {
        "title": head.title.string,
        "canonical": canonical[0]["href"],
        "robots": robots[0]["content"] if robots else None,
        "og": og,
        "soup": BeautifulSoup(response.content, "html.parser"),
    }


def _extract_json_ld(html: str) -> dict:
    match = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert match, "Expected JSON-LD script block"
    return json.loads(match.group(1))


def test_compare_canonical_and_noindex_rules(client, player_seasons):
    p1 = player_seasons["player"]
    p2 = player_seasons["retired"]

    empty = _head_seo(client.get("/compare/", secure=True))
    assert empty["canonical"] == "https://testserver/compare/"
    assert empty["robots"] is None
    assert empty["title"] == "Compare players"

    for query in (
        {"a": p1.slug},
        {"b": p2.slug},
        {"season": "2024-25"},
        {"a": p1.slug, "b": p1.slug},
        {"a": "nonexistent-player"},
    ):
        partial = _head_seo(client.get("/compare/", query, secure=True))
        assert partial["canonical"] == "https://testserver/compare/", query
        assert partial["robots"] == "noindex, follow", query
        assert partial["title"] == "Compare players", query

    pair = _head_seo(
        client.get("/compare/", {"season": "2024-25", "a": p1.slug, "b": p2.slug, "utm_source": "reddit"}, secure=True)
    )
    assert pair["canonical"] == f"https://testserver/compare/?season=2024-25&a={p1.slug}&b={p2.slug}"
    assert pair["robots"] is None
    assert p1.name in pair["title"] and p2.name in pair["title"]


def test_player_detail_compare_link_nofollow_and_canonical_strips_junk(client, player_seasons):
    slug = player_seasons["player"].slug
    clean_default = _head_seo(client.get(f"/players/{slug}/", {"utm_source": "x"}, secure=True))
    assert clean_default["canonical"] == f"https://testserver/players/{slug}/"
    compare_link = clean_default["soup"].find("a", string="Compare this player")
    assert compare_link is not None
    assert "nofollow" in (compare_link.get("rel") or [])

    with_season = _head_seo(client.get(f"/players/{slug}/", {"season": "2024-25", "fbclid": "abc"}, secure=True))
    assert with_season["canonical"] == f"https://testserver/players/{slug}/?season=2024-25"


def test_ranking_canonical_strips_page_1_and_tracking_keeps_page_2(client):
    cache.clear()
    formula = ScoringFormula.objects.create(
        version="2.0", name="V2", config={}, checksum_sha256="canon-rank", is_active=True
    )
    season = Season.objects.create(
        name="2026/27", slug="2026-27", starts_on=date(2026, 8, 1), ends_on=date(2027, 5, 31),
        is_current=True, is_published=True,
    )
    team = Team.objects.create(provider="mock", provider_id="t1", name="Test FC")
    snapshot = RankingSnapshot.objects.create(
        season=season, formula=formula,
        cutoff_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
        published_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
        is_public=True,
    )
    for i in range(1, 31):
        player = Player.objects.create(
            provider="mock", provider_id=f"gk-{i}", name=f"Keeper {i}",
            slug=f"keeper-{i}", primary_position=Position.GK,
        )
        RankingEntry.objects.create(
            snapshot=snapshot, player=player, team=team,
            position=Position.GK, rank=i, score=Decimal("80.0000") - Decimal(i) / Decimal("10"), minutes=900,
        )

    p1 = _head_seo(client.get("/rankings/goalkeepers/", {"page": "1", "utm_medium": "social"}, secure=True))
    assert p1["canonical"] == "https://testserver/rankings/goalkeepers/"

    p2 = _head_seo(client.get("/rankings/goalkeepers/", {"page": "2", "utm_medium": "social"}, secure=True))
    assert p2["canonical"] == "https://testserver/rankings/goalkeepers/?page=2"


def test_awards_year_query_canonicalizes_to_edition_and_strips_utm(client):
    cache.clear()
    formula = ScoringFormula.objects.create(
        version="1.6", name="V1.6", config={}, checksum_sha256="canon-awards", is_active=True
    )
    season = Season.objects.create(
        name="2024/25", slug="2024-25", starts_on=date(2024, 8, 1), ends_on=date(2025, 5, 31),
        is_current=False, is_published=True,
    )
    team = Team.objects.create(provider="mock", provider_id="ta", name="Club A")
    player = Player.objects.create(
        provider="mock", provider_id="pa", name="Winner A", slug="winner-a", primary_position=Position.FWD
    )
    snap = RankingSnapshot.objects.create(
        season=season, formula=formula,
        cutoff_at=datetime(2025, 6, 1, tzinfo=timezone.utc),
        published_at=datetime(2025, 6, 1, tzinfo=timezone.utc),
        is_public=True,
    )
    RankingEntry.objects.create(
        snapshot=snap, player=player, team=team, position=Position.FWD,
        rank=1, score=Decimal("88.0000"), minutes=2500,
    )

    via_query = _head_seo(client.get("/awards/", {"year": "2025"}, secure=True))
    assert via_query["canonical"] == "https://testserver/awards/2025/"
    assert via_query["robots"] == "noindex, follow"

    edition = _head_seo(client.get("/awards/2025/", {"utm_source": "reddit"}, secure=True))
    assert edition["canonical"] == "https://testserver/awards/2025/"
    assert edition["robots"] is None


def test_robots_txt_preserves_script_prefix_and_scheme(client):
    with override_settings(
        FORCE_SCRIPT_NAME="/merit",
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    ):
        response = client.get(
            "/robots.txt",
            SCRIPT_NAME="/merit",
            HTTP_HOST="testserver",
            HTTP_X_FORWARDED_PROTO="https",
        )
    assert response.status_code == 200
    assert b"Sitemap: https://testserver/merit/sitemap.xml" in response.content


def test_articles_index_and_all_essays_zero_db_queries(client):
    with CaptureQueriesContext(connection) as index_queries:
        index_res = client.get("/articles/", {"utm_source": "hn"}, secure=True)
    assert not index_queries
    index_seo = _head_seo(index_res)
    assert index_seo["canonical"] == "https://testserver/articles/"
    assert index_seo["og"]["og:type"] == "website"
    index_ld = _extract_json_ld(index_res.content.decode("utf-8"))
    assert index_ld["@type"] == "CollectionPage"
    assert len(index_ld["mainEntity"]["itemListElement"]) == len(ARTICLES) == 5

    nav = index_seo["soup"].find("nav", attrs={"aria-label": "Main navigation"})
    articles_nav_link = nav.find("a", string="Articles")
    assert articles_nav_link is not None
    assert articles_nav_link.get("aria-current") == "page"

    titles, descriptions = set(), set()
    for article in ARTICLES:
        url = reverse("article_detail", args=[article["slug"]])
        assert url.encode() in index_res.content
        with CaptureQueriesContext(connection) as detail_queries:
            res = client.get(url, {"utm_source": "hn"}, secure=True)
        assert not detail_queries, article["slug"]
        seo = _head_seo(res)
        assert seo["canonical"] == f"https://testserver{url}"
        assert seo["og"]["og:type"] == "article"
        assert len(seo["og"]["og:description"]) > 80
        assert seo["robots"] is None
        titles.add(seo["og"]["og:title"])
        descriptions.add(seo["og"]["og:description"])
        ld = _extract_json_ld(res.content.decode("utf-8"))
        assert ld["@type"] == "Article"
        assert ld["headline"] == article["title"]
        assert ld["url"] == seo["canonical"]
        detail_nav = seo["soup"].find("nav", attrs={"aria-label": "Main navigation"})
        assert detail_nav.find("a", string="Articles").get("aria-current") == "page"

    assert len(titles) == 5
    assert len(descriptions) == 5


def test_unknown_article_404_and_sitemap_contains_articles(client):
    assert client.get("/articles/does-not-exist/").status_code == 404
    sitemap_res = client.get("/sitemap.xml")
    assert sitemap_res.status_code == 200
    assert b"/articles/" in sitemap_res.content
    for article in ARTICLES:
        assert reverse("article_detail", args=[article["slug"]]).encode() in sitemap_res.content


def test_sitemap_filters_to_canonical_ranked_pages_and_emits_lastmod(client, player_seasons):
    from apps.ingestion.models import PlayerIdentityAlias

    ranked_player = player_seasons["player"]
    unranked_player = Player.objects.create(
        provider_id="999001", name="Unranked Active", slug="unranked-active",
        primary_position=Position.MID, active=True,
    )
    alias_player = Player.objects.create(
        provider_id="999002", name="Duplicate Alias", slug="duplicate-alias",
        primary_position=Position.MID, active=True,
    )
    PlayerIdentityAlias.objects.create(
        alias_player=alias_player,
        canonical_player=ranked_player,
        source_path="tests/alias.json",
        source_sha256="0" * 64,
        reviewer="test",
        reviewed_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
        note="test alias",
    )
    RankingEntry.objects.create(
        snapshot=player_seasons["current_entry"].snapshot,
        player=alias_player, team=player_seasons["current_entry"].team,
        position=Position.MID, rank=99, score=Decimal("10.0000"), minutes=100,
    )

    sitemap_res = client.get("/sitemap.xml")
    assert sitemap_res.status_code == 200
    soup = BeautifulSoup(sitemap_res.content, "xml")
    urls = {
        url_tag.loc.get_text(): url_tag.lastmod.get_text() if url_tag.lastmod else None
        for url_tag in soup.find_all("url")
    }

    assert "http://testserver/rankings/" not in urls
    for slug in ("attackers", "midfielders", "defenders", "goalkeepers"):
        assert f"http://testserver/rankings/{slug}/" in urls
    assert "http://testserver/compare/" in urls

    ranked_url = f"http://testserver/players/{ranked_player.slug}/"
    assert ranked_url in urls
    assert urls[ranked_url] is not None
    assert f"http://testserver/players/{unranked_player.slug}/" not in urls
    assert f"http://testserver/players/{alias_player.slug}/" not in urls

    first_article_url = f"http://testserver{reverse('article_detail', args=[ARTICLES[0]['slug']])}"
    assert urls[first_article_url] is not None
    assert urls["http://testserver/manifesto/"] == "2027-01-01"
    season_url = f"http://testserver{reverse('season_archive', args=[player_seasons['current'].slug])}"
    assert urls[season_url] is not None
