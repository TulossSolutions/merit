from django.contrib.sitemaps import Sitemap
from django.urls import reverse
from apps.core.articles import ARTICLES
from apps.football.models import Player,Season
from apps.rankings.services.awards import POSITION_SLUGS, completed_award_editions
class StaticSitemap(Sitemap):
    def items(self): return ["home","ranking_index","methodology","roadmap","manifesto","changelog"]
    def location(self,item): return reverse(item)
class ArticleSitemap(Sitemap):
    def items(self):
        urls=[reverse("articles_index")]
        urls.extend(reverse("article_detail",args=[article["slug"]]) for article in ARTICLES)
        return urls
    def location(self,item): return item
class PlayerSitemap(Sitemap):
    def items(self): return Player.objects.filter(active=True).exclude(provider_id="0").order_by("pk")
    def location(self,obj): return reverse("player_detail",args=[obj.slug])
class SeasonSitemap(Sitemap):
    def items(self): return Season.objects.filter(is_published=True).order_by("pk")
    def location(self,obj): return reverse("season_archive",args=[obj.slug])
class AwardSitemap(Sitemap):
    def items(self):
        urls=[reverse("awards_index")]
        urls.extend(reverse("awards_position",args=[slug]) for slug in POSITION_SLUGS)
        urls.extend(reverse("awards_edition",args=[edition["year"]]) for edition in completed_award_editions())
        return urls
    def location(self,item): return item
