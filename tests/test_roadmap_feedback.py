from importlib import import_module

import pytest
from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse, set_script_prefix

from apps.core.models import RoadmapItem, RoadmapSuggestion, RoadmapVote
from apps.core.roadmap_views import VOTER_COOKIE, browser_id, client_ip, identity_hash

pytestmark = pytest.mark.django_db


@pytest.fixture
def item():
    return RoadmapItem.objects.get(title="Team pages")


def visitor(ip="198.51.100.10", csrf=False):
    client = Client(REMOTE_ADDR=ip, enforce_csrf_checks=csrf)
    client.get("/roadmap/")
    return client


def vote_url(item):
    return reverse("roadmap_vote", args=[item.pk])


def moderator():
    user = get_user_model().objects.create_user(username="merit-admin", password="test-password", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="change_fixtureidentityreview"))
    call_command("grant_roadmap_moderation")
    return user


def moderation_client(user):
    client = Client(enforce_csrf_checks=True)
    client.force_login(user)
    return client


def moderate(client, suggestion, *, status="approved", section="product", tags="community"):
    url = reverse("admin:core_roadmapsuggestion_change", args=[suggestion.pk])
    client.get(url)
    return client.post(url, {"status": status, "section": section, "tags": tags,
        "csrfmiddlewaretoken": client.cookies["csrftoken"].value, "_save": "Save"})


def test_original_twenty_items_order_and_completion_notes_preserved(client):
    seeds = import_module("apps.core.migrations.0002_seed_roadmap").ITEMS
    response = client.get("/roadmap/")
    soup = BeautifulSoup(response.content, "html.parser")
    assert len(soup.select(".roadmap-item")) == 21
    assert response.content.count(b"list-disc") == 4
    for section in ["scoring", "coverage", "product", "infrastructure"]:
        titles = [row[1] for row in seeds if row[0] == section]
        actual = [
            title
            for title in RoadmapItem.objects.filter(section=section).values_list("title", flat=True)
            if title != "Hall of Merit awards pages"
        ]
        assert actual == titles
    assert len(soup.select(".roadmap-item del")) == 7
    text = soup.get_text()
    assert "archive loading in progress" in text
    assert "Hall of Merit awards pages" in text
    assert "award ceremony & honour-roll OG posters implemented" in text
    assert "implemented in v3.0" in text
    assert len(soup.select(".roadmap-votes button")) == 42
    assert "no-store" in response.headers["Cache-Control"]
    assert "Cookie" in response.headers["Vary"]
    assert not RoadmapVote.objects.exists()


def test_signed_browser_cookie_and_hashes_do_not_store_raw_ip(item):
    client = visitor()
    cookie = client.cookies[VOTER_COOKIE]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"
    assert client.post(vote_url(item), {"value": "1"}).status_code == 302
    vote = RoadmapVote.objects.get()
    assert len(vote.browser_hash) == len(vote.ip_hash) == 64
    assert vote.ip_hash == identity_hash("ip", "198.51.100.10")
    assert "198.51.100.10" not in str(vote.__dict__)


def test_vote_is_idempotent_changeable_and_counts_are_public(item):
    client = visitor()
    for value in ("1", "1", "-1", "-1"):
        assert client.post(vote_url(item), {"value": value}).status_code == 302
        assert RoadmapVote.objects.count() == 1
    soup = BeautifulSoup(client.get("/roadmap/").content, "html.parser")
    buttons = soup.select(f"#roadmap-item-{item.pk} button")
    assert [button["aria-pressed"] for button in buttons] == ["false", "true"]
    assert [button.get_text(" ", strip=True) for button in buttons] == ["👍 0", "👎 1"]
    other = visitor("198.51.100.11")
    assert other.post(vote_url(item), {"value": "1"}).status_code == 302
    assert RoadmapVote.objects.count() == 2


def test_clearing_cookie_or_another_browser_on_same_ip_cannot_add_vote(item):
    first = visitor()
    first.post(vote_url(item), {"value": "1"})
    second = visitor()
    response = second.post(vote_url(item), {"value": "-1"})
    assert response.status_code == 409 and b"network has already voted" in response.content
    first.cookies.pop(VOTER_COOKIE)
    first.get("/roadmap/")
    assert first.post(vote_url(item), {"value": "1"}).status_code == 409
    assert RoadmapVote.objects.count() == 1 and RoadmapVote.objects.get().value == 1


def test_browser_changing_network_can_change_but_not_duplicate_vote(item):
    client = visitor()
    client.post(vote_url(item), {"value": "1"})
    assert client.post(vote_url(item), {"value": "-1"}, REMOTE_ADDR="198.51.100.11").status_code == 302
    assert RoadmapVote.objects.count() == 1
    assert RoadmapVote.objects.get().ip_hash == identity_hash("ip", "198.51.100.10")
    assert visitor().post(vote_url(item), {"value": "1"}).status_code == 409


@pytest.mark.parametrize("value", ["", "0", "2", "up", "1.0"])
def test_invalid_vote_rejected(item, value):
    assert visitor().post(vote_url(item), {"value": value}).status_code == 400
    assert not RoadmapVote.objects.exists()


def test_forged_or_missing_cookie_cannot_vote(item):
    client = Client()
    assert client.post(vote_url(item), {"value": "1"}).status_code == 400
    client.cookies[VOTER_COOKIE] = "forged-cookie"
    assert client.post(vote_url(item), {"value": "1"}).status_code == 400
    assert not RoadmapVote.objects.exists()


def test_get_and_missing_csrf_cannot_write(item):
    client = visitor(csrf=True)
    assert client.get(vote_url(item)).status_code == 405
    assert client.get(reverse("roadmap_suggest")).status_code == 405
    assert client.post(vote_url(item), {"value": "1"}).status_code == 403
    assert client.post(reverse("roadmap_suggest"), {"text": "Team form"}).status_code == 403
    assert not RoadmapVote.objects.exists() and not RoadmapSuggestion.objects.exists()
    csrf = client.cookies["csrftoken"].value
    assert client.post(vote_url(item), {"value": "1", "csrfmiddlewaretoken": csrf}).status_code == 302


def test_hidden_or_unknown_items_cannot_receive_votes(item):
    item.is_public = False
    item.save()
    client = visitor()
    assert client.post(vote_url(item), {"value": "1"}).status_code == 404
    assert client.post(reverse("roadmap_vote", args=[999999]), {"value": "1"}).status_code == 404
    assert not RoadmapVote.objects.exists()


def test_ip_headers_only_trusted_for_actual_local_proxy():
    factory = RequestFactory()
    direct = factory.get("/", REMOTE_ADDR="198.51.100.10", HTTP_X_REAL_IP="203.0.113.20", HTTP_X_FORWARDED_FOR="203.0.113.21")
    assert client_ip(direct) == "198.51.100.10"
    proxy = factory.get("/", REMOTE_ADDR="", HTTP_X_REAL_IP="203.0.113.20", HTTP_X_FORWARDED_FOR="forged")
    assert client_ip(proxy) == "203.0.113.20"
    loopback = factory.get("/", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="203.0.113.20")
    assert client_ip(loopback) == "203.0.113.20"
    assert client_ip(factory.get("/", REMOTE_ADDR="::ffff:198.51.100.10")) == "198.51.100.10"


def test_spoofed_forwarded_ip_and_ipv6_alias_do_not_bypass_limit(item):
    client = visitor()
    client.post(vote_url(item), {"value": "1"})
    assert visitor().post(vote_url(item), {"value": "1"}, HTTP_X_REAL_IP="203.0.113.3").status_code == 409
    assert visitor("::ffff:198.51.100.10").post(vote_url(item), {"value": "1"}).status_code == 409
    assert visitor("invalid").post(vote_url(item), {"value": "1"}).status_code == 400
    assert RoadmapVote.objects.count() == 1


def test_vote_constraints_protect_against_duplicate_writes(item):
    RoadmapVote.objects.create(item=item, browser_hash="a", ip_hash="b", value=1)
    for browser, ip, value in [("a", "c", 1), ("c", "b", -1), ("c", "d", 0)]:
        with pytest.raises(IntegrityError), transaction.atomic():
            RoadmapVote.objects.create(item=item, browser_hash=browser, ip_hash=ip, value=value)


def test_suggestions_default_private_and_ignore_injected_approval():
    client = visitor(csrf=True)
    response = client.post(reverse("roadmap_suggest"), {"text": "Player heatmaps", "status": "approved", "section": "product",
        "csrfmiddlewaretoken": client.cookies["csrftoken"].value}, follow=True)
    assert response.status_code == 200 and b"awaiting admin approval" in response.content
    suggestion = RoadmapSuggestion.objects.get()
    assert suggestion.status == "pending" and suggestion.section == "" and suggestion.published_item is None
    assert b"Player heatmaps" not in response.content
    assert not RoadmapItem.objects.filter(title=suggestion.text).exists()


@pytest.mark.parametrize("text", ["", "   ", "x" * 501])
def test_invalid_suggestion_not_stored(text):
    assert visitor().post(reverse("roadmap_suggest"), {"text": text}).status_code == 400
    assert not RoadmapSuggestion.objects.exists()


def test_approval_requires_section_then_publishes_once_with_escaped_tags():
    suggestion = RoadmapSuggestion.objects.create(text="More detail <script>alert(1)</script>")
    client = moderation_client(moderator())
    response = moderate(client, suggestion, section="")
    assert response.status_code == 200 and b"Select a roadmap section" in response.content
    assert not RoadmapItem.objects.filter(title=suggestion.text).exists()
    assert moderate(client, suggestion, section="coverage", tags="national, <b>international</b>").status_code == 302
    suggestion.refresh_from_db()
    item = suggestion.published_item
    assert item.section == "coverage" and item.sort_order == 100 and item.is_public
    response = Client().get("/roadmap/")
    soup = BeautifulSoup(response.content, "html.parser")
    public = soup.select_one(f"#roadmap-section-coverage #roadmap-item-{item.pk}")
    assert public and not public.select("script, b")
    assert "<script>alert(1)</script>" in public.get_text()
    assert "national, <b>international</b>" in public.get_text()
    assert moderate(client, suggestion, section="product").status_code == 302
    suggestion.refresh_from_db()
    assert suggestion.published_item_id == item.pk
    assert RoadmapItem.objects.filter(title=suggestion.text).count() == 1


def test_rejection_hides_item_without_losing_votes():
    suggestion = RoadmapSuggestion.objects.create(text="More player charts")
    client = moderation_client(moderator())
    moderate(client, suggestion)
    suggestion.refresh_from_db()
    item = suggestion.published_item
    visitor().post(vote_url(item), {"value": "1"})
    assert moderate(client, suggestion, status="rejected").status_code == 302
    assert b"More player charts" not in Client().get("/roadmap/").content
    assert RoadmapVote.objects.filter(item=item).count() == 1
    assert visitor().post(vote_url(item), {"value": "1"}).status_code == 404
    assert moderate(client, suggestion).status_code == 302
    assert RoadmapVote.objects.filter(item=item).count() == 1


def test_admin_get_is_read_only_and_unprivileged_staff_cannot_moderate():
    suggestion = RoadmapSuggestion.objects.create(text="More charts")
    user = get_user_model().objects.create_user(username="other", is_staff=True)
    client = Client()
    url = reverse("admin:core_roadmapsuggestion_change", args=[suggestion.pk])
    assert client.get(url).status_code == 302
    client.force_login(user)
    assert client.get(url).status_code == 403
    assert client.post(url, {"status": "approved", "section": "product"}).status_code == 403
    client.force_login(moderator())
    assert client.get(url).status_code == 200
    suggestion.refresh_from_db()
    assert suggestion.status == "pending" and suggestion.published_item_id is None
    assert client.get(reverse("admin:core_roadmapsuggestion_add")).status_code == 403
    assert client.get(reverse("admin:core_roadmapsuggestion_delete", args=[suggestion.pk])).status_code == 403


def test_moderation_grant_adds_only_approved_permission_and_preserves_password():
    user = moderator()
    old_hash = user.password
    call_command("grant_roadmap_moderation")
    user.refresh_from_db()
    assert user.get_all_permissions() == {"ingestion.change_fixtureidentityreview", "core.change_roadmapsuggestion"}
    assert not user.is_superuser and user.password == old_hash
    assert get_user_model().objects.count() == 1


def test_moderation_grant_refuses_missing_or_unrelated_user():
    with pytest.raises(CommandError):
        call_command("grant_roadmap_moderation")
    assert not get_user_model().objects.exists()
    get_user_model().objects.create_user(username="merit-admin", is_staff=False)
    with pytest.raises(CommandError):
        call_command("grant_roadmap_moderation")
    assert not get_user_model().objects.get().user_permissions.exists()


def test_production_cookie_and_deployment_prefix(item):
    try:
        set_script_prefix("/merit/")
        with override_settings(FORCE_SCRIPT_NAME="/merit", SESSION_COOKIE_SECURE=True):
            client = Client()
            response = client.get("/roadmap/", secure=True)
            cookie = client.cookies[VOTER_COOKIE]
            assert cookie["secure"] and cookie["httponly"] and cookie["path"] == "/merit/"
            assert b'action="/merit/roadmap/suggest/"' in response.content
            assert f'action="/merit/roadmap/items/{item.pk}/vote/"'.encode() in response.content
            vote = client.post(vote_url(item).removeprefix("/merit"), {"value": "1"}, secure=True)
            assert vote.status_code == 302 and vote.url == f"/merit/roadmap/#roadmap-item-{item.pk}"
            request = RequestFactory().get("/")
            request.COOKIES[VOTER_COOKIE] = cookie.value
            assert browser_id(request)
    finally:
        set_script_prefix("/")
