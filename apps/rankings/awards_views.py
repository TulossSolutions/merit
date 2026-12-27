"""Views for Merit Awards ("Hall of Merit") and dynamic OG poster images."""
import json

from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import cache_page
from django.views.decorators.vary import vary_on_headers

from apps.rankings.services.awards import (
    POSITION_SLUGS,
    completed_award_editions,
    dynasty_winners,
    edition_by_season_slug,
    edition_by_year,
    format_year_span,
    position_honour_roll,
)
from apps.rankings.services.og import (
    render_edition_og,
    render_empty_og,
    render_position_og,
)

POSITION_NAV = [
    ("attackers", "Attackers"),
    ("midfielders", "Midfielders"),
    ("defenders", "Defenders"),
    ("goalkeepers", "Goalkeepers"),
]


def _safe_json_ld(payload: dict) -> str:
    """Serialize JSON-LD safely for embedding inside a <script> element."""
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


def _social_image(request, url_path: str, alt: str) -> dict:
    """Build the social_image context dict consumed by components/seo_metadata.html."""
    image_url = request.build_absolute_uri(url_path)
    return {
        "url": image_url,
        "secure": image_url.startswith("https://"),
        "type": "image/png",
        "width": 1200,
        "height": 630,
        "alt": alt,
    }


def _edition_summary_text(edition: dict) -> str:
    parts = [
        f"{laureate['role_singular']}: {laureate['entry'].player.name} ({float(laureate['entry'].score):.2f})"
        for laureate in edition["winners"]
    ]
    return "; ".join(parts)


def _png_response(payload: bytes) -> HttpResponse:
    response = HttpResponse(payload, content_type="image/png")
    response["Cache-Control"] = "public, max-age=3600"
    return response


@cache_page(300)
@vary_on_headers("HX-Request")
def awards_index(request):
    editions = completed_award_editions()
    year_param = request.GET.get("year")
    if year_param is not None:
        try:
            target_year = int(year_param)
        except (TypeError, ValueError):
            raise Http404("Unknown award edition.")
        selected = next((item for item in editions if item["year"] == target_year), None)
        if selected is None:
            raise Http404("Award edition not found.")
    else:
        selected = editions[0] if editions else None

    if request.headers.get("HX-Request") == "true":
        if selected is None:
            raise Http404("No completed award editions available.")
        return render(
            request,
            "awards/partials/stage.html",
            {"edition": selected, "editions": editions},
        )

    dynasties = dynasty_winners(editions)
    year_span = format_year_span([item["year"] for item in editions])
    if year_span:
        page_title = f"Hall of Merit — Best Football Players by Position & Year ({year_span})"
        page_description = (
            f"Finalized Merit football award winners by position from {year_span}. "
            "No votes, no panels — pure match performance across attackers, midfielders, defenders, and goalkeepers."
        )
    else:
        page_title = "Hall of Merit — Merit Awards"
        page_description = (
            "Finalized Merit football award winners by position and year. "
            "No votes, no panels — pure match performance."
        )

    structured_data = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": page_title,
        "description": page_description,
        "url": request.build_absolute_uri(reverse("awards_index")),
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": idx,
                    "name": f"{item['year']} Merit ({item['season'].name})",
                    "url": request.build_absolute_uri(reverse("awards_edition", args=[item["year"]])),
                }
                for idx, item in enumerate(editions, start=1)
            ],
        },
    }

    alt = (
        f"The {selected['year']} Merit laureates poster showing the top attacker, midfielder, defender, and goalkeeper"
        if selected
        else "Hall of Merit — No votes. Just performance."
    )

    if year_param is not None and selected is not None:
        canonical_url = request.build_absolute_uri(reverse("awards_edition", args=[selected["year"]]))
        meta_robots = "noindex, follow"
    else:
        canonical_url = request.build_absolute_uri(reverse("awards_index"))
        meta_robots = None

    return render(
        request,
        "awards/index.html",
        {
            "editions": editions,
            "edition": selected,
            "dynasties": dynasties,
            "position_nav": POSITION_NAV,
            "year_span": year_span,
            "canonical_url": canonical_url,
            "meta_robots": meta_robots,
            "page_title": page_title,
            "page_description": page_description,
            "social_image": _social_image(request, reverse("awards_og_image"), alt),
            "structured_data_json": _safe_json_ld(structured_data),
        },
    )


@cache_page(3600)
def awards_edition(request, year):
    edition, editions = edition_by_year(year)
    if edition is None:
        raise Http404("Award edition not found.")

    idx = next(i for i, item in enumerate(editions) if item["year"] == year)
    # `editions` is ordered newest-first.
    next_edition = editions[idx - 1] if idx > 0 else None
    prev_edition = editions[idx + 1] if idx + 1 < len(editions) else None

    season_name = edition["season"].name
    page_title = (
        f"{year} Merit Winners ({season_name}) — Best Attacker, Midfielder, Defender & Goalkeeper"
    )
    summary = _edition_summary_text(edition)
    page_description = (
        f"{year} Merit award winners for the {season_name} season: {summary}. "
        f"Deterministic rankings, Formula v{edition['formula_version']}."
    )

    canonical_url = request.build_absolute_uri(reverse("awards_edition", args=[year]))
    structured_data = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": f"{year} Merit Winners ({season_name})",
        "description": page_description,
        "url": canonical_url,
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": pos_idx,
                    "name": f"{year} Merit {laureate['role_singular']}: {laureate['entry'].player.name}",
                    "url": request.build_absolute_uri(
                        reverse("player_detail", args=[laureate["entry"].player.slug])
                    ) + f"?season={edition['season'].slug}",
                }
                for pos_idx, laureate in enumerate(edition["winners"], start=1)
            ],
        },
    }

    alt = f"The {year} Merit winners poster for the {season_name} season: {summary}"

    return render(
        request,
        "awards/edition.html",
        {
            "edition": edition,
            "prev_edition": prev_edition,
            "next_edition": next_edition,
            "canonical_url": canonical_url,
            "page_title": page_title,
            "page_description": page_description,
            "social_image": _social_image(request, reverse("awards_edition_og_image", args=[year]), alt),
            "structured_data_json": _safe_json_ld(structured_data),
        },
    )


@cache_page(3600)
def _render_position_honour_roll(request, position_slug):
    roll = position_honour_roll(position_slug)
    if roll is None:
        raise Http404("Position honour roll not found.")

    role_plural = roll["role_plural"]
    role_singular = roll["role_singular"]
    year_span = roll["year_span"]
    if year_span:
        page_title = f"Best {role_plural} by Year ({year_span}) — Merit Award"
        reigning = roll["reigning"]
        page_description = (
            f"All-time Merit {role_singular} winners from {year_span}. "
            f"Reigning {reigning['year']} winner: {reigning['laureate']['entry'].player.name} "
            f"({float(reigning['laureate']['entry'].score):.2f}). No votes, just performance."
        )
    else:
        page_title = f"Best {role_plural} by Year — Merit Award"
        page_description = (
            f"All-time Merit {role_singular} winners ranked strictly on match performance. "
            "No votes, no panels."
        )

    canonical_url = request.build_absolute_uri(reverse("awards_position", args=[position_slug]))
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
                    "name": f"{row['year']} Best {role_singular}: {row['laureate']['entry'].player.name}",
                    "url": request.build_absolute_uri(reverse("awards_edition", args=[row["year"]])),
                }
                for idx, row in enumerate(roll["rows"], start=1)
            ],
        },
    }

    alt = (
        f"Merit honour roll poster for Best {role_plural} by Year ({year_span})"
        if year_span
        else f"Merit honour roll poster for Best {role_plural} by Year"
    )

    return render(
        request,
        "awards/position.html",
        {
            "roll": roll,
            "position_nav": POSITION_NAV,
            "canonical_url": canonical_url,
            "page_title": page_title,
            "page_description": page_description,
            "social_image": _social_image(
                request, reverse("awards_position_og_image", args=[position_slug]), alt
            ),
            "structured_data_json": _safe_json_ld(structured_data),
        },
    )


def awards_position_or_redirect(request, slug):
    if slug in POSITION_SLUGS:
        return _render_position_honour_roll(request, slug)
    edition = edition_by_season_slug(slug)
    if edition is not None:
        return HttpResponsePermanentRedirect(reverse("awards_edition", args=[edition["year"]]))
    raise Http404("Award page not found.")


@cache_page(3600)
def awards_og_image(request):
    editions = completed_award_editions()
    payload = render_edition_og(editions[0]) if editions else render_empty_og()
    return _png_response(payload)


@cache_page(3600)
def awards_edition_og_image(request, year):
    edition, _ = edition_by_year(year)
    if edition is None:
        raise Http404("Award edition not found.")
    return _png_response(render_edition_og(edition))


@cache_page(3600)
def awards_position_og_image(request, position_slug):
    roll = position_honour_roll(position_slug)
    if roll is None:
        raise Http404("Position honour roll not found.")
    return _png_response(render_position_og(roll))
