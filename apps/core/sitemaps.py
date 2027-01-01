from datetime import date

from django.contrib.sitemaps import Sitemap
from django.db.models import Max, Q
from django.urls import reverse

from apps.core.articles import ARTICLES
from apps.football.models import Season
from apps.rankings.models import RankingEntry, RankingSnapshot
from apps.rankings.services.awards import POSITION_SLUGS, completed_award_editions


class StaticSitemap(Sitemap):
    def items(self):
        if not hasattr(self, "_cached_items"):
            latest_pub = (
                RankingSnapshot.objects.filter(is_public=True, season__is_published=True)
                .aggregate(latest=Max("published_at"))["latest"]
            )
            urls = [(reverse("home"), latest_pub)]
            urls.extend((reverse("ranking", args=[slug]), latest_pub) for slug in POSITION_SLUGS)
            urls.extend(
                (reverse(name), date(2027, 1, 1) if name == "manifesto" else None)
                for name in ("compare", "methodology", "roadmap", "manifesto", "changelog")
            )
            self._cached_items = urls
        return self._cached_items

    def location(self, item):
        return item[0]

    def lastmod(self, item):
        return item[1]


class ArticleSitemap(Sitemap):
    def items(self):
        article_dates = [
            date.fromisoformat(article.get("updated_at") or article["published_at"])
            for article in ARTICLES
        ]
        latest = max(article_dates, default=None)
        urls = [(reverse("articles_index"), latest)]
        urls.extend(
            (reverse("article_detail", args=[article["slug"]]), article_date)
            for article, article_date in zip(ARTICLES, article_dates)
        )
        return urls

    def location(self, item):
        return item[0]

    def lastmod(self, item):
        return item[1]


class PlayerSitemap(Sitemap):
    def items(self):
        if not hasattr(self, "_cached_items"):
            self._cached_items = list(
                RankingEntry.objects.filter(
                    snapshot__is_public=True,
                    snapshot__season__is_published=True,
                    player__active=True,
                    player__canonical_identity__isnull=True,
                )
                .exclude(player__provider_id="0")
                .values_list("player__slug")
                .annotate(latest_published=Max("snapshot__published_at"))
                .order_by("player_id")
            )
        return self._cached_items

    def location(self, item):
        return reverse("player_detail", args=[item[0]])

    def lastmod(self, item):
        return item[1]


class SeasonSitemap(Sitemap):
    def items(self):
        return (
            Season.objects.filter(is_published=True)
            .annotate(
                latest_published=Max(
                    "rankingsnapshot__published_at",
                    filter=Q(rankingsnapshot__is_public=True),
                )
            )
            .order_by("-starts_on")
        )

    def location(self, obj):
        return reverse("season_archive", args=[obj.slug])

    def lastmod(self, obj):
        return obj.latest_published


class AwardSitemap(Sitemap):
    def items(self):
        if not hasattr(self, "_cached_items"):
            editions = completed_award_editions()
            latest_award = max(
                (edition["snapshot"].published_at for edition in editions),
                default=None,
            )
            urls = [(reverse("awards_index"), latest_award)]
            urls.extend((reverse("awards_position", args=[slug]), latest_award) for slug in POSITION_SLUGS)
            urls.extend(
                (reverse("awards_edition", args=[edition["year"]]), edition["snapshot"].published_at)
                for edition in editions
            )
            self._cached_items = urls
        return self._cached_items

    def location(self, item):
        return item[0]

    def lastmod(self, item):
        return item[1]
