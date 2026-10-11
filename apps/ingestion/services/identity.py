"""Identity evidence and local, admin-authorized fixture decisions."""
import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.football.models import Fixture
from apps.core.services import application_lock
from apps.ingestion.models import FixtureIdentityReview, RawProviderPayload

REJECTION_THRESHOLD_PERCENT = 30


def evidence_payload(payload):
    return {key: value for key, value in payload.items() if key != "merit_identity_review"}


def evidence_digest(payload):
    return hashlib.sha256(json.dumps(evidence_payload(payload), sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def playing_count(payload):
    fixture = payload.get("fixture") or {}
    teams = fixture.get("teams") or {}
    team_ids = {str((teams.get(side) or {}).get("id")) for side in ("home", "away")}
    return sum(
        int(((row.get("statistics") or [{}])[0].get("games") or {}).get("minutes") or 0) > 0
        for team in (payload.get("players") or {}).get("response") or []
        if str((team.get("team") or {}).get("id")) in team_ids
        for row in team.get("players") or []
    )


def approval_links(review):
    from django.conf import settings
    from django.urls import reverse
    return {
        decision: settings.MERIT_PUBLIC_ORIGIN.rstrip("/") + reverse(
            "admin:ingestion_fixtureidentityreview_decide", args=[review.pk, decision],
        )
        for decision in (FixtureIdentityReview.Decision.REJECT, FixtureIdentityReview.Decision.IMPORT)
    }


@transaction.atomic
def _decide_identity_review(review_id, decision, user):
    if not user.is_active or not user.is_staff or not user.has_perm("ingestion.change_fixtureidentityreview"):
        raise PermissionDenied
    if decision not in (FixtureIdentityReview.Decision.REJECT, FixtureIdentityReview.Decision.IMPORT):
        raise ValidationError("Invalid decision.")
    review = FixtureIdentityReview.objects.select_for_update().select_related("source_payload", "fixture__competition_season").get(pk=review_id)
    fixture = Fixture.objects.select_for_update().get(pk=review.fixture_id)
    if review.decision != FixtureIdentityReview.Decision.PENDING:
        raise ValidationError("This review already has a final decision.")
    latest = RawProviderPayload.objects.filter(
        provider=fixture.provider, resource_type="fixture", provider_resource_id=fixture.provider_id,
    ).order_by("-received_at", "-pk").first()
    if latest is None or fixture.stats_ingested_at or evidence_digest(latest.payload) != review.evidence_sha256:
        raise ValidationError("Newer data superseded this review. No decision or statistics were changed.")
    source = review.source_payload
    checksum = hashlib.sha256(json.dumps(source.payload, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
    if checksum != source.payload_sha256 or evidence_digest(source.payload) != review.evidence_sha256:
        raise ValidationError("Retained evidence checksum mismatch.")
    review.decision = decision
    review.decided_by = user
    review.decided_at = timezone.now()
    review.save(update_fields=["decision", "decided_by", "decided_at"])
    if decision == FixtureIdentityReview.Decision.IMPORT:
        from apps.ingestion.providers.api_football import ApiFootballProvider
        from apps.ingestion.services.sync import ingest_fixture_bundle
        bundle = ApiFootballProvider().normalize_fixture(evidence_payload(source.payload))
        ingest_fixture_bundle(bundle, review.fixture.competition_season, fixture.provider, "local:admin-identity-decision")
    return review


def decide_identity_review(review_id, decision, user):
    with application_lock("season_backfill") as acquired:
        if not acquired:
            raise ValidationError("Archive/replay job is busy. No decision was recorded; please try again after it finishes.")
        return _decide_identity_review(review_id, decision, user)
