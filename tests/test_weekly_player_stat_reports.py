from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import test_identity_review_workflow
from apps.core.alerts import incidents
from apps.core.player_stat_reports import build_report, report_rows, send_weekly_report
from apps.ingestion.models import FixtureIdentityReview, ProviderSyncState, RawProviderPayload
from apps.ingestion.services.identity import approval_links

bundle_and_edition = test_identity_review_workflow.bundle_and_edition
offline_provider = test_identity_review_workflow.offline_provider
pytestmark = pytest.mark.django_db
AS_OF = datetime(2026, 10, 12, 8, tzinfo=dt_timezone.utc)


def test_weekly_report_distinguishes_partial_pending_and_recovered(bundle_and_edition):
    _, edition = bundle_and_edition
    import_payload = test_identity_review_workflow.import_payload
    fixture = import_payload(edition, 2)
    partial = build_report(AS_OF)
    assert "Partially imported; ID-0 rows excluded" in partial
    assert "2/10 (20.00%)" in partial
    assert "0/1 (0.00%)" in partial
    assert "Player 0; Player 1" in partial
    assert "30%" in partial and "across both teams" in partial
    import_payload(edition, 3)
    pending = build_report(AS_OF)
    review = FixtureIdentityReview.objects.get()
    assert "Awaiting admin decision" in pending
    assert "3/10 (30.00%)" in pending
    assert "1/1 (100.00%)" in pending
    assert reverse("admin:ingestion_fixtureidentityreview_decide", args=[review.pk, "REJECT"]) in pending
    assert "Yes — reject whole match" in pending and "No — import identifiable" in pending
    import_payload(edition, 0)
    recovered = build_report(AS_OF)
    assert "Recovered" in recovered and "Unverifiable playing rows: 0/10 (0.00%)" in recovered
    assert "Yes — reject whole match:" not in recovered
    rows = report_rows()
    assert len(rows) == 1 and rows[0]["fixture"].pk == fixture.pk


def test_empty_database_report_has_no_invented_percentage():
    report = build_report(AS_OF)
    assert "0/0 (unknown)" in report
    assert "Recorded identity incidents: 0" in report
    assert "Empty provider responses contain no player denominator" in report


def test_report_dry_run_is_read_only_and_never_calls_api(bundle_and_edition):
    _, edition = bundle_and_edition
    test_identity_review_workflow.import_payload(edition, 3)
    with patch("apps.core.player_stat_reports.send_mail") as sender, CaptureQueriesContext(connection) as queries:
        call_command("send_weekly_player_stats_report", dry_run=True, stdout=StringIO())
        sender.assert_not_called()
    assert all(query["sql"].lstrip().upper().startswith("SELECT") for query in queries)
    assert not ProviderSyncState.objects.filter(provider="merit_alerts").exists()


@override_settings(MERIT_PRODUCTION_ALERTS=True, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
def test_weekly_delivery_recipient_and_dedup_by_utc_week():
    assert send_weekly_report(AS_OF) == 1
    assert mail.outbox[0].to == ["merit@tuloss.com"]
    assert "Weekly player-statistics report" in mail.outbox[0].subject
    assert send_weekly_report(AS_OF + timedelta(days=6)) == 0
    assert send_weekly_report(AS_OF + timedelta(days=7)) == 1
    assert len(mail.outbox) == 2


@override_settings(MERIT_PRODUCTION_ALERTS=True)
def test_weekly_mail_failure_can_retry_and_is_redacted():
    with override_settings(EMAIL_HOST_PASSWORD="fake-secret"):
        with patch("apps.core.player_stat_reports.send_mail", side_effect=RuntimeError("fake-secret")):
            with pytest.raises(RuntimeError):
                send_weekly_report(AS_OF)
        receipt = ProviderSyncState.objects.get(provider="merit_alerts")
        assert receipt.last_error == "[redacted]" and not receipt.last_success_at
        with patch("apps.core.player_stat_reports.send_mail", return_value=1):
            assert send_weekly_report(AS_OF) == 1


@override_settings(MERIT_PRODUCTION_ALERTS=False)
def test_disabled_report_does_not_send_or_write():
    with patch("apps.core.player_stat_reports.send_mail") as sender:
        assert send_weekly_report(AS_OF) == 0
        sender.assert_not_called()
    assert not ProviderSyncState.objects.exists()


def test_pending_incident_requests_admin_approval_and_partial_import_does_not_claim_rejection(bundle_and_edition):
    _, edition = bundle_and_edition
    ProviderSyncState.objects.create(provider="api_football", sync_key="archive-backfill", last_attempt_at=timezone.now())
    test_identity_review_workflow.import_payload(edition, 3)
    found = incidents("archive-backfill")
    assert len(found) == 1
    assert "awaiting admin approval" in found[0][1]
    assert "3/10" in found[0][2]
    assert "Yes — reject whole match:" in found[0][3]
    test_identity_review_workflow.import_payload(edition, 2)
    latest = incidents("archive-backfill")[-1]
    assert "partially imported" in latest[1]
    assert "Identifiable players are included" in latest[3]


def test_approval_mail_dedup_is_bound_to_evidence_and_never_repeats_a_resolved_request(bundle_and_edition):
    _, edition = bundle_and_edition
    ProviderSyncState.objects.create(provider="api_football", sync_key="archive-backfill", last_attempt_at=timezone.now())
    test_identity_review_workflow.import_payload(edition, 3)
    first = incidents("archive-backfill")[0]
    test_identity_review_workflow.import_payload(edition, 4)
    second = incidents("archive-backfill")[0]
    assert first[0] != second[0] and len(incidents("archive-backfill")) == 1
    review = FixtureIdentityReview.objects.order_by("-pk").first()
    from apps.ingestion.services.identity import decide_identity_review
    decide_identity_review(review.pk, "REJECT", test_identity_review_workflow.admin_user())
    resolved = incidents("archive-backfill")[0]
    assert "statistics rejected" in resolved[1]
    assert "Yes — reject whole match:" not in resolved[3]


def test_below_threshold_alert_does_not_claim_scoring_when_a_team_is_missing(bundle_and_edition):
    _, edition = bundle_and_edition
    ProviderSyncState.objects.create(provider="api_football", sync_key="archive-backfill", last_attempt_at=timezone.now())
    payload = test_identity_review_workflow.provider_payload(1)
    payload["players"]["response"].pop()
    fixture = test_identity_review_workflow.import_payload(edition, payload=payload)
    assert not fixture.stats_ingested_at
    found = incidents("archive-backfill")[0]
    assert "statistics unavailable" in found[1]
    assert "still excluded" in found[3] and "both teams" in found[3]


def test_approval_links_use_public_origin_and_deployment_prefix(bundle_and_edition):
    from django.urls import get_script_prefix, set_script_prefix
    _, edition = bundle_and_edition
    test_identity_review_workflow.import_payload(edition, 3)
    previous = get_script_prefix()
    try:
        set_script_prefix("/merit/")
        links = approval_links(FixtureIdentityReview.objects.get())
        assert links["REJECT"].startswith("https://x.tuloss.com/merit/admin/")
        assert links["IMPORT"].endswith("/IMPORT/")
    finally:
        set_script_prefix(previous)


def test_native_report_schedule_preserves_archive_and_replay():
    from pathlib import Path
    timer = Path("deployment/ranked-player-stats-report.timer").read_text()
    service = Path("deployment/ranked-player-stats-report.service").read_text()
    assert "OnCalendar=Mon *-*-* 08:00:00 UTC" in timer
    assert "Persistent=true" in timer
    assert "send_weekly_player_stats_report" in service
    assert "backfill_archive" not in service and "replay_weekly_rankings" not in service
    assert "MERIT_PRODUCTION_ALERTS=True" in service


def test_historical_rejection_without_returned_rows_reports_unknown_percentage(bundle_and_edition):
    _, edition = bundle_and_edition
    fixture = test_identity_review_workflow.import_payload(edition, 3)
    source = RawProviderPayload.objects.order_by("-pk").first()
    payload = {"merit_identity_review": {"players": [{"name": "Unverified"}]}}
    RawProviderPayload.objects.create(provider="api_football", resource_type="fixture", provider_resource_id=fixture.provider_id,
        request_path="local:test", payload=payload, payload_sha256="test", http_status=200)
    report = build_report(AS_OF)
    assert "1/0 (unknown)" in report
    assert source.pk != RawProviderPayload.objects.order_by("-pk").first().pk
