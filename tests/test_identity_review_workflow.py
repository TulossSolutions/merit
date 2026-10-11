import hashlib
import json
from dataclasses import replace
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.urls import reverse

import test_identity_ingestion
from apps.football.models import Player, PlayerFixture
from apps.ingestion.models import FixtureIdentityReview, RawProviderPayload
from apps.ingestion.providers.api_football import ApiFootballProvider
from apps.ingestion.services.identity import decide_identity_review, evidence_digest
from apps.ingestion.services.sync import ingest_fixture_bundle

bundle_and_edition = test_identity_ingestion.bundle_and_edition
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def offline_provider(settings):
    settings.API_FOOTBALL_KEY = "test-not-a-real-key"
    with patch("apps.ingestion.providers.api_football.ApiFootballProvider._request", side_effect=AssertionError("No API calls")):
        yield


def provider_payload(bad_count=3, total=10):
    teams = [{"team": {"id": team_id}, "players": []} for team_id in (10, 20)]
    for index in range(total):
        team = teams[0] if index < total//2 else teams[1]
        team["players"].append({
            "player": {"id": 0 if index < bad_count else 100+index, "name": f"Player {index}"},
            "statistics": [{"games": {"minutes": 90, "position": "Attacker", "substitute": False},
                "goals": {"total": 0}, "shots": {"total": 1}, "passes": {"total": 20}}],
        })
    return {
        "fixture": {
            "fixture": {"id": 1, "date": "2026-10-01T12:00:00+00:00", "status": {"short": "FT"}},
            "league": {"id": 1, "season": 2026, "round": "Regular Season - 1"},
            "teams": {"home": {"id": 10, "name": "Home"}, "away": {"id": 20, "name": "Away"}},
            "goals": {"home": 0, "away": 0},
        },
        "players": {"response": teams},
    }


def import_payload(edition, bad_count=3, total=10, payload=None):
    return ingest_fixture_bundle(ApiFootballProvider().normalize_fixture(payload or provider_payload(bad_count, total)), edition, "api_football")


def admin_user():
    return get_user_model().objects.create_superuser(username="fixture-admin", email="admin@example.com", password="test-password")


def decision_url(review, decision):
    return reverse("admin:ingestion_fixtureidentityreview_decide", args=[review.pk, decision])


def test_below_threshold_imports_known_rows_across_both_teams(bundle_and_edition):
    _, edition = bundle_and_edition
    # 2/5 invalid on the home team, but only 2/10 across both teams.
    fixture = import_payload(edition, bad_count=2)
    assert fixture.stats_ingested_at and not fixture.player_data_unavailable_at
    assert fixture.playerfixture_set.filter(minutes__gt=0).count() == 8
    assert not Player.objects.filter(provider_id="0").exists()
    assert not FixtureIdentityReview.objects.exists()
    evidence = RawProviderPayload.objects.get().payload["merit_identity_review"]
    assert evidence["policy"] == "identified_players_only"
    assert evidence["playing_players"] == 10 and evidence["invalid_players"] == 2


@pytest.mark.parametrize("bad_count", [3, 4, 10])
def test_exact_threshold_and_above_require_admin_approval(bundle_and_edition, bad_count):
    _, edition = bundle_and_edition
    fixture = import_payload(edition, bad_count)
    assert not fixture.stats_ingested_at and fixture.player_data_unavailable_at
    assert not PlayerFixture.objects.exists()
    review = FixtureIdentityReview.objects.get()
    assert review.decision == "PENDING" and review.playing_players == 10 and review.invalid_players == bad_count
    assert RawProviderPayload.objects.get().payload["merit_identity_review"]["policy"] == "pending_admin_decision"


def test_unused_id_zero_rows_do_not_inflate_percentage(bundle_and_edition):
    _, edition = bundle_and_edition
    payload = provider_payload(2)
    for index in range(20):
        payload["players"]["response"][0]["players"].append({
            "player": {"id": 0, "name": f"Bench {index}"},
            "statistics": [{"games": {"minutes": 0}}],
        })
    fixture = import_payload(edition, payload=payload)
    assert fixture.stats_ingested_at and fixture.playerfixture_set.count() == 8
    assert not FixtureIdentityReview.objects.exists()


def test_missing_team_still_prevents_below_threshold_import(bundle_and_edition):
    _, edition = bundle_and_edition
    payload = provider_payload(1)
    payload["players"]["response"].pop()
    fixture = import_payload(edition, payload=payload)
    assert not fixture.stats_ingested_at and fixture.player_data_unavailable_at


def test_no_decision_locally_imports_only_verified_players_and_is_final(bundle_and_edition):
    _, edition = bundle_and_edition
    fixture = import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    user = admin_user()
    with patch("apps.ingestion.providers.api_football.ApiFootballProvider._request", side_effect=AssertionError("No API")):
        decide_identity_review(review.pk, "IMPORT", user)
    fixture.refresh_from_db()
    review.refresh_from_db()
    assert fixture.stats_ingested_at and fixture.playerfixture_set.count() == 7
    assert not Player.objects.filter(provider_id="0").exists()
    assert review.decision == "IMPORT" and review.decided_by == user and review.decided_at
    with pytest.raises(ValidationError, match="final decision"):
        decide_identity_review(review.pk, "REJECT", user)
    import_payload(edition)
    assert FixtureIdentityReview.objects.count() == 1
    fixture.refresh_from_db()
    assert fixture.stats_ingested_at


def test_yes_rejects_entire_fixture_without_importing(bundle_and_edition):
    _, edition = bundle_and_edition
    fixture = import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    decide_identity_review(review.pk, "REJECT", admin_user())
    import_payload(edition)
    fixture.refresh_from_db()
    assert not fixture.stats_ingested_at and not PlayerFixture.objects.exists()
    assert RawProviderPayload.objects.order_by("-pk").first().payload["merit_identity_review"]["policy"] == "whole_fixture_rejected"


def test_new_evidence_does_not_inherit_old_decision(bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload(edition)
    old = FixtureIdentityReview.objects.get()
    decide_identity_review(old.pk, "IMPORT", admin_user())
    fixture = import_payload(edition, bad_count=4)
    assert not fixture.stats_ingested_at
    new = FixtureIdentityReview.objects.exclude(pk=old.pk).get()
    assert new.decision == "PENDING" and new.evidence_sha256 != old.evidence_sha256


def test_superseded_approval_cannot_reject_recovered_data(bundle_and_edition):
    _, edition = bundle_and_edition
    fixture = import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    import_payload(edition, bad_count=0)
    with pytest.raises(ValidationError, match="superseded"):
        decide_identity_review(review.pk, "REJECT", admin_user())
    review.refresh_from_db()
    fixture.refresh_from_db()
    assert review.decision == "PENDING" and fixture.stats_ingested_at


def test_get_cannot_decide_and_staff_without_permission_is_denied(client, bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    url = decision_url(review, "IMPORT")
    assert client.get(url).status_code == 302
    staff = get_user_model().objects.create_user(username="staff", is_staff=True)
    client.force_login(staff)
    assert client.get(url).status_code == 403
    client.force_login(admin_user())
    response = client.get(url)
    assert response.status_code == 200 and b"Confirm decision" in response.content
    review.refresh_from_db()
    assert review.decision == "PENDING" and not PlayerFixture.objects.exists()
    assert client.get(decision_url(review, "INVALID")).status_code == 404


def test_post_requires_csrf_and_can_record_a_valid_decision(bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    client = Client(enforce_csrf_checks=True)
    client.force_login(admin_user())
    url = decision_url(review, "IMPORT")
    assert client.post(url).status_code == 403
    client.get(url)
    token = client.cookies["csrftoken"].value
    with patch("apps.ingestion.providers.api_football.ApiFootballProvider._request", side_effect=AssertionError("No API")):
        assert client.post(url, {"csrfmiddlewaretoken": token}).status_code == 302
    assert PlayerFixture.objects.count() == 7
    assert client.post(url, {"csrfmiddlewaretoken": token}).status_code == 409


def test_checksum_mismatch_refuses_decision(bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    RawProviderPayload.objects.filter(pk=review.source_payload_id).update(payload_sha256="broken")
    with pytest.raises(ValidationError, match="checksum"):
        decide_identity_review(review.pk, "IMPORT", admin_user())
    review.refresh_from_db()
    assert review.decision == "PENDING" and not PlayerFixture.objects.exists()


def test_busy_archive_defers_decision_without_writes(bundle_and_edition):
    from contextlib import contextmanager
    _, edition = bundle_and_edition
    import_payload(edition)
    review = FixtureIdentityReview.objects.get()
    @contextmanager
    def busy(_):
        yield False
    with patch("apps.ingestion.services.identity.application_lock", busy):
        with pytest.raises(ValidationError, match="busy"):
            decide_identity_review(review.pk, "IMPORT", admin_user())
    review.refresh_from_db()
    assert review.decision == "PENDING"


def test_reintegration_uses_retained_data_and_preserves_original_evidence(bundle_and_edition):
    _, edition = bundle_and_edition
    fixture = import_payload(edition, 2)
    fixture.stats_ingested_at = None
    fixture.save(update_fields=["stats_ingested_at"])
    fixture.playerfixture_set.all().delete()
    source = RawProviderPayload.objects.get()
    original = source.payload.copy()
    output = StringIO()
    call_command("reintegrate_identity_fixtures", fixture_ids=["1"], stdout=output)
    assert "would restore 8" in output.getvalue() and not PlayerFixture.objects.exists()
    with patch("apps.ingestion.providers.api_football.ApiFootballProvider._request", side_effect=AssertionError("No API")):
        call_command("reintegrate_identity_fixtures", fixture_ids=["1"], apply=True)
    fixture.refresh_from_db()
    source.refresh_from_db()
    assert fixture.stats_ingested_at and fixture.playerfixture_set.count() == 8
    assert source.payload == original
    assert source.payload_sha256 == hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert evidence_digest(original) == evidence_digest(RawProviderPayload.objects.order_by("-pk").first().payload)


def test_reintegration_cannot_bypass_high_threshold_approval(bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload(edition)
    with pytest.raises(CommandError, match="admin approval"):
        call_command("reintegrate_identity_fixtures", fixture_ids=["1"], apply=True)
    assert not PlayerFixture.objects.exists()


def test_below_threshold_duplicate_canonical_ids_still_fail(bundle_and_edition):
    bundle, edition = bundle_and_edition
    with pytest.raises(ValidationError, match="Duplicate canonical"):
        ingest_fixture_bundle(replace(bundle, participations=bundle.participations + (bundle.participations[0],)), edition, "api_football")
    assert not RawProviderPayload.objects.exists()
