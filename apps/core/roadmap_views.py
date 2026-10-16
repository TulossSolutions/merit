import ipaddress
import re
import secrets

from django.conf import settings
from django.core.signing import BadSignature
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.crypto import salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from .forms import RoadmapSuggestionForm
from .models import RoadmapItem, RoadmapSection, RoadmapSuggestion, RoadmapVote

VOTER_COOKIE = "merit_roadmap_voter"
COOKIE_SALT = "merit.roadmap.voter"
COOKIE_AGE = 365 * 24 * 60 * 60
HEADINGS = {
    RoadmapSection.SCORING: "Better role context",
    RoadmapSection.COVERAGE: "More competitions",
    RoadmapSection.PRODUCT: "Deeper exploration",
    RoadmapSection.INFRASTRUCTURE: "Open and portable",
}


def browser_id(request):
    try:
        value = request.get_signed_cookie(VOTER_COOKIE, salt=COOKIE_SALT, max_age=COOKIE_AGE)
    except (KeyError, BadSignature):
        return None
    return value if re.fullmatch(r"[a-f0-9]{32}", value) else None


def identity_hash(kind, value):
    return salted_hmac(f"merit.roadmap.{kind}", value, algorithm="sha256").hexdigest()


def client_ip(request):
    remote = request.META.get("REMOTE_ADDR", "")
    # Production Nginx overwrites X-Real-IP and connects through a Unix socket.
    # Never accept forwarded identity headers from a directly connected visitor.
    if not remote or ipaddress.ip_address(remote).is_loopback:
        remote = request.META.get("HTTP_X_REAL_IP") or remote
    address = ipaddress.ip_address(remote)
    return str(address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped else address)


def page(request, *, form=None, error=None, status=200):
    voter = browser_id(request) or secrets.token_hex(16)
    own_votes = dict(RoadmapVote.objects.filter(browser_hash=identity_hash("browser", voter)).values_list("item_id", "value"))
    items = RoadmapItem.objects.filter(is_public=True).annotate(
        upvotes=Count("votes", filter=Q(votes__value=1)), downvotes=Count("votes", filter=Q(votes__value=-1)),
    )
    sections = [{"key": key, "label": label, "heading": HEADINGS[key], "items": []} for key, label in RoadmapSection.choices]
    by_key = {section["key"]: section for section in sections}
    for item in items:
        item.own_vote = own_votes.get(item.pk)
        by_key[item.section]["items"].append(item)
    response = render(request, "core/roadmap.html", {
        "page_title": "Roadmap", "page_description": "Explore Merit's public roadmap: completed features and planned improvements to transparent football rankings, data coverage and player analysis.",
        "sections": sections, "suggestion_form": form if form is not None else RoadmapSuggestionForm(),
        "feedback_error": error, "suggestion_received": request.GET.get("submitted") == "1",
    }, status=status)
    if browser_id(request) is None:
        response.set_signed_cookie(VOTER_COOKIE, voter, salt=COOKIE_SALT, max_age=COOKIE_AGE,
            httponly=True, secure=settings.SESSION_COOKIE_SECURE, samesite="Lax",
            path=(settings.FORCE_SCRIPT_NAME or "").rstrip("/") + "/")
    return response


@never_cache
@require_safe
def index(request):
    return page(request)


@never_cache
@require_POST
@transaction.atomic
def vote(request, item_id):
    item = get_object_or_404(RoadmapItem.objects.select_for_update(), pk=item_id, is_public=True)
    voter = browser_id(request)
    if voter is None:
        return page(request, error="Please allow the roadmap cookie and try voting again.", status=400)
    if request.POST.get("value") not in ("1", "-1"):
        return page(request, error="Choose thumbs up or thumbs down.", status=400)
    try:
        ip_hash = identity_hash("ip", client_ip(request))
    except ValueError:
        return page(request, error="Your network address could not be verified. Please try again later.", status=400)
    voter_hash = identity_hash("browser", voter)
    existing = RoadmapVote.objects.filter(item=item, browser_hash=voter_hash).first()
    if existing:
        existing.value = int(request.POST["value"])
        existing.save(update_fields=["value"])
    elif RoadmapVote.objects.filter(item=item, ip_hash=ip_hash).exists():
        return page(request, error="This network has already voted on that item. Use the original browser to change its vote.", status=409)
    else:
        RoadmapVote.objects.create(item=item, browser_hash=voter_hash, ip_hash=ip_hash, value=int(request.POST["value"]))
    return redirect(reverse("roadmap") + f"#roadmap-item-{item.pk}")


@never_cache
@require_POST
def suggest(request):
    form = RoadmapSuggestionForm(request.POST)
    if not form.is_valid():
        return page(request, form=form, status=400)
    RoadmapSuggestion.objects.create(text=form.cleaned_data["text"])
    return redirect(reverse("roadmap") + "?submitted=1#suggestion")
