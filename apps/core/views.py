import json

from django.db import connection
from django.http import Http404, JsonResponse, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import cache_page
from apps.core.articles import ARTICLES, ARTICLES_BY_SLUG
from apps.core.seo import build_canonical_url
from apps.football.models import Player, Position, Season
from apps.rankings.services.awards import (
    POSITION_ORDER,
    ROLE_PLURALS,
    ROLE_SINGULARS,
    SLUG_BY_POSITION,
    award_year_for_season,
    latest_completed_edition,
    player_monogram,
)
from apps.rankings.services.queries import entries, latest_snapshot, present_movement, present_category_notices
from apps.scoring.models import ScoringFormula


def _safe_json_ld(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


@cache_page(300)
def home(request):
    seasons = Season.objects.filter(is_published=True, rankingsnapshot__is_public=True).distinct().order_by("-starts_on")
    season_slug = request.GET.get("season")
    season = get_object_or_404(seasons, slug=season_slug) if season_slug else None
    snapshot=latest_snapshot(season); groups={p:list(entries(snapshot,p,5)) for p in (Position.FWD,Position.MID,Position.DEF,Position.GK)}
    present_movement([row for group in groups.values() for row in group],snapshot)
    present_category_notices([row for group in groups.values() for row in group],snapshot)
    for group in groups.values():
        for row in group:
            row.monogram = player_monogram(row.player.name)
    role_groups = [
        {
            "position": pos,
            "role_singular": ROLE_SINGULARS[pos],
            "role_plural": ROLE_PLURALS[pos],
            "slug": SLUG_BY_POSITION[pos],
            "leader": groups[pos][0] if groups[pos] else None,
            "challengers": groups[pos][1:],
            "items": groups[pos],
        }
        for pos in POSITION_ORDER
    ]
    award_years = [
        award_year_for_season(s)
        for s in Season.objects.filter(is_published=True, is_current=False).order_by("-starts_on")
    ]
    season_watermark = ""
    if snapshot:
        s_name = snapshot.season.name
        season_watermark = s_name[-5:] if "/" in s_name else s_name
    description=(f"Discover Merit's {snapshot.season.name} football leaders by position. "
        "Compare weekly rankings, player scores and season performance. No votes. Just performance.") if snapshot else None
    canonical_url = build_canonical_url(request, reverse("home"), [("season", season.slug)] if season_slug and season else [])
    return render(
        request,
        "core/home.html",
        {
            "snapshot": snapshot,
            "groups": groups,
            "role_groups": role_groups,
            "seasons": seasons,
            "latest_award": latest_completed_edition(),
            "award_years": award_years,
            "season_watermark": season_watermark,
            "canonical_url": canonical_url,
            "page_title": "Merit — No votes. Just performance.",
            "page_description": description,
        },
    )
def health(request):
    with connection.cursor() as cursor: cursor.execute("SELECT 1"); cursor.fetchone()
    return JsonResponse({"status":"ok"})
def articles_index(request):
    canonical_url = build_canonical_url(request, reverse("articles_index"))
    page_title = "Articles — Merit"
    page_description = (
        "Evidence-led football studies and engineering postmortems from Merit's deterministic "
        "2016–2026 archive. Published when the data has something worth arguing about."
    )
    structured_data = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": page_title,
        "description": page_description,
        "url": canonical_url,
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": idx,
                    "name": article["title"],
                    "url": build_canonical_url(request, reverse("article_detail", args=[article["slug"]])),
                }
                for idx, article in enumerate(ARTICLES, start=1)
            ],
        },
    }
    return render(
        request,
        "articles/index.html",
        {
            "articles": ARTICLES,
            "canonical_url": canonical_url,
            "page_title": page_title,
            "page_description": page_description,
            "structured_data_json": _safe_json_ld(structured_data),
        },
    )
def article_detail(request, slug):
    article = ARTICLES_BY_SLUG.get(slug)
    if article is None:
        raise Http404("Article not found.")
    canonical_url = build_canonical_url(request, reverse("article_detail", args=[slug]))
    page_title = f"{article['title']} — Merit"
    structured_data = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": article["title"],
        "description": article["description"],
        "datePublished": article["published_at"],
        "url": canonical_url,
        "author": {"@type": "Organization", "name": "Merit"},
        "publisher": {"@type": "Organization", "name": "Merit"},
    }
    if article.get("updated_at"):
        structured_data["dateModified"] = article["updated_at"]
    other_articles = [item for item in ARTICLES if item["slug"] != slug]
    return render(
        request,
        article["template"],
        {
            "article": article,
            "other_articles": other_articles,
            "canonical_url": canonical_url,
            "meta_type": "article",
            "page_title": page_title,
            "page_description": article["description"],
            "structured_data_json": _safe_json_ld(structured_data),
        },
    )
def methodology(request):
    formula = ScoringFormula.objects.filter(is_active=True).first()
    cfg = formula.config if formula else {}
    positions_cfg = cfg.get("positions") or {}
    position_weight_tables = []
    for pos in POSITION_ORDER:
        data = positions_cfg.get(pos)
        if not data:
            continue
        metrics = sorted(
            data.get("metrics") or [],
            key=lambda m: (-float(m.get("weight") or 0), m.get("label") or m.get("key") or ""),
        )
        position_weight_tables.append({
            "position": pos,
            "role_plural": ROLE_PLURALS[pos],
            "role_class": f"role-{pos.lower()}",
            "metrics": metrics,
        })

    coverage_seasons = []
    has_incomplete_coverage = False
    for season in Season.objects.filter(is_published=True).order_by("-starts_on"):
        snap = latest_snapshot(season)
        if not snap:
            continue
        summary = snap.coverage_summary or {}
        if summary.get("incomplete"):
            has_incomplete_coverage = True
        coverage_seasons.append({
            "season": season,
            "snapshot": snap,
            "summary": summary,
        })

    raw_overrides = cfg.get("position_overrides") or {}
    parsed_keys = []
    for identity in raw_overrides:
        if ":" in identity:
            prov, pid = identity.split(":", 1)
            parsed_keys.append((prov, pid))
    players_by_key = {}
    if parsed_keys:
        pids = [pid for _, pid in parsed_keys]
        for pl in Player.objects.filter(provider_id__in=pids).only("provider", "provider_id", "name", "slug"):
            players_by_key[(pl.provider, pl.provider_id)] = pl
    position_overrides = []
    for identity, review in sorted(raw_overrides.items(), key=lambda kv: (kv[1].get("position", ""), kv[0])):
        prov, pid = identity.split(":", 1) if ":" in identity else ("", identity)
        pl = players_by_key.get((prov, pid))
        position_overrides.append({
            "identity": identity,
            "player_name": pl.name if pl else None,
            "player_slug": pl.slug if pl else None,
            "position": review.get("position", ""),
            "reviewer": review.get("reviewer", ""),
            "source_path": review.get("source_path", ""),
            "sha_short": (review.get("source_sha256") or "")[:12],
        })

    ach_cfg = cfg.get("achievements") or {}
    perf_w = float(cfg.get("performance_weight", 0.92))
    avail_w = float(cfg.get("availability_weight", 0.08))
    ach_w = float(ach_cfg.get("weight", 0)) if ach_cfg.get("enabled") else 0.0
    formula_summary = {
        "perf_pct": round(perf_w * 100),
        "avail_pct": round(avail_w * 100),
        "trophy_enabled": bool(ach_cfg.get("enabled")),
        "trophy_pct": round(ach_w * 100),
        "trophy_cap": ach_cfg.get("points_cap"),
        "coverage_threshold_pct": round(float(cfg.get("coverage_threshold", 0.15)) * 100),
        "league_gate_pct": round(float(cfg["min_domestic_league_coverage"]) * 100) if "min_domestic_league_coverage" in cfg else None,
        "shrinkage": cfg.get("shrinkage") or {},
        "availability_curve": cfg.get("availability_curve") or {},
        "context_overrides": cfg.get("context_overrides") or {},
        "nations_league_points": (ach_cfg.get("title_points_overrides") or {}).get("nations_league"),
    }
    return render(
        request,
        "core/methodology.html",
        {
            "formula": formula,
            "formula_summary": formula_summary,
            "position_weight_tables": position_weight_tables,
            "coverage_seasons": coverage_seasons,
            "has_incomplete_coverage": has_incomplete_coverage,
            "position_overrides": position_overrides,
            "canonical_url": build_canonical_url(request, reverse("methodology")),
            "page_title": "Methodology",
            "page_description": "Understand Merit's football ranking methodology: positional weights, opponent strength, match context, trophy contribution, data coverage and overrides.",
        },
    )
def manifesto(request): return render(request,"core/manifesto.html",{"canonical_url":build_canonical_url(request,reverse("manifesto")),"page_title":"Manifesto","page_description":"Read the Merit manifesto: a transparent standard for football performance, where work matters and recognition is earned. No votes. Just performance."})
def changelog(request): return render(request,"core/changelog.html",{"formulas":ScoringFormula.objects.order_by("-created_at"),"canonical_url":build_canonical_url(request,reverse("changelog")),"page_title":"Formula changelog","page_description":"Review Merit's football scoring formula history, versioned rules and changes. Trace how the methodology evolves while published rankings remain auditable."})
@cache_page(3600)
def season_archive(request,slug):
    from django.shortcuts import get_object_or_404
    season=get_object_or_404(Season,slug=slug); snapshot=latest_snapshot(season)
    award_year=award_year_for_season(season) if (snapshot and season.is_published and not season.is_current) else None
    return render(request,"core/season.html",{"season":season,"snapshot":snapshot,"award_year":award_year,"canonical_url":build_canonical_url(request,reverse("season_archive",args=[season.slug])),"page_title":f"{season.name} archive","page_description":f"Explore Merit's {season.name} football season archive. Find published positional rankings and follow the transparent scoring methodology."})
def robots(request): return HttpResponse(f"User-agent: *\nAllow: /\nSitemap: {build_canonical_url(request, reverse('sitemap'))}\n",content_type="text/plain")
