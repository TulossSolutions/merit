from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import path
from django.urls import reverse_lazy
from django.contrib.sitemaps.views import sitemap
from apps.core.sitemaps import ArticleSitemap,AwardSitemap,PlayerSitemap,SeasonSitemap,StaticSitemap
from apps.core import views as core
from apps.core import roadmap_views as roadmap
from apps.rankings import awards_views
from apps.rankings import views as rankings

urlpatterns=[
    path("",core.home,name="home"),
    path("healthz/",core.health,name="health"),
    path("robots.txt",core.robots,name="robots"),
    path("sitemap.xml",sitemap,{"sitemaps":{"static":StaticSitemap,"awards":AwardSitemap,"articles":ArticleSitemap,"players":PlayerSitemap,"seasons":SeasonSitemap}},name="sitemap"),
    path("awards/",awards_views.awards_index,name="awards_index"),
    path("awards/og-image/",awards_views.awards_og_image,name="awards_og_image"),
    path("awards/<int:year>/",awards_views.awards_edition,name="awards_edition"),
    path("awards/<int:year>/og-image/",awards_views.awards_edition_og_image,name="awards_edition_og_image"),
    path("awards/<slug:position_slug>/og-image/",awards_views.awards_position_og_image,name="awards_position_og_image"),
    path("awards/<slug:slug>/",awards_views.awards_position_or_redirect,name="awards_position"),
    path("rankings/",rankings.ranking_index,name="ranking_index"),
    path("rankings/<slug:position_slug>/",rankings.ranking,name="ranking"),
    path("players/search/",rankings.player_search,name="player_search"),
    path("players/<slug:slug>/",rankings.player_detail,name="player_detail"),
    path("compare/",rankings.compare,name="compare"),
    path("articles/",core.articles_index,name="articles_index"),
    path("articles/<slug:slug>/",core.article_detail,name="article_detail"),
    path("methodology/",core.methodology,name="methodology"),
    path("roadmap/",roadmap.index,name="roadmap"),
    path("roadmap/items/<int:item_id>/vote/",roadmap.vote,name="roadmap_vote"),
    path("roadmap/suggest/",roadmap.suggest,name="roadmap_suggest"),
    path("manifesto/",core.manifesto,name="manifesto"),
    path("methodology/changelog/",core.changelog,name="changelog"),
    path("seasons/<slug:slug>/",core.season_archive,name="season_archive"),
    path("admin/password-setup/<uidb64>/<token>/",auth_views.PasswordResetConfirmView.as_view(
        success_url=reverse_lazy("admin_password_setup_complete")),name="admin_password_setup_confirm"),
    path("admin/password-setup-complete/",auth_views.PasswordResetCompleteView.as_view(
        template_name="admin/ingestion/password_setup_complete.html"),name="admin_password_setup_complete"),
    path("admin/",admin.site.urls),
]
