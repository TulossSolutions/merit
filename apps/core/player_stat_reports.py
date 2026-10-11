"""Weekly read-only statistics evidence summary with a deduplicated mail receipt."""
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.core.alerts import safe_reason
from apps.core.services import application_lock
from apps.football.models import Fixture
from apps.ingestion.models import FixtureIdentityReview, ProviderSyncState, RawProviderPayload
from apps.ingestion.services.identity import approval_links, playing_count


def percentage(count, total):
    return f"{count / total * 100:.2f}%" if total else "unknown"


def report_rows():
    sources = RawProviderPayload.objects.filter(provider="api_football", resource_type="fixture")
    latest = sources.filter(provider_resource_id=OuterRef("provider_resource_id")).order_by("-received_at", "-pk").values("pk")[:1]
    reviewed_ids = sources.filter(payload__has_key="merit_identity_review").values("provider_resource_id")
    current = sources.filter(provider_resource_id__in=reviewed_ids, pk=Subquery(latest)).order_by("-received_at")
    fixtures = {
        fixture.provider_id: fixture for fixture in Fixture.objects.filter(provider="api_football", provider_id__in=reviewed_ids)
        .select_related("home_team", "away_team", "competition_season__competition", "competition_season__season", "award_season")
    }
    reviews = {
        (review.fixture_id, review.evidence_sha256): review for review in FixtureIdentityReview.objects.filter(fixture__provider_id__in=reviewed_ids)
    }
    rows = []
    for source in current:
        fixture = fixtures.get(source.provider_resource_id)
        if fixture is None:
            continue
        evidence = source.payload.get("merit_identity_review") or {}
        bad = len(evidence.get("players", []))
        total = evidence.get("playing_players") or playing_count(source.payload)
        review = reviews.get((fixture.pk, evidence.get("evidence_sha256")))
        if fixture.stats_ingested_at:
            status = "Partially imported; ID-0 rows excluded" if bad else "Recovered"
        elif review:
            status = review.get_decision_display()
        else:
            status = "Excluded"
        rows.append({"fixture": fixture, "source": source, "bad": bad, "total": total, "evidence": evidence,
            "status": status, "review": review})
    return rows


def build_report(as_of=None):
    as_of = as_of or timezone.now()
    completed = Fixture.objects.filter(provider="api_football", competition_season__competition__is_tracked=True,
        status=Fixture.Status.FINISHED, starts_at__lte=as_of)
    counts = completed.aggregate(total=Count("pk"), missing=Count("pk", filter=Q(stats_ingested_at__isnull=True)))
    lines = [
        f"Merit weekly player-statistics report — {as_of:%Y-%m-%d %H:%M} UTC",
        "",
        "Identity percentage = ID-0 playing rows / all returned playing rows across both teams.",
        "Unused squad rows are not counted. No identities or statistics are invented.",
        "Below 30%, identifiable players can be imported. At 30% or above, admin approval is required.",
        "Yes confirms whole-match rejection; No imports identifiable players only. Other validation checks still apply.",
        "",
        f"Completed matches without usable player statistics: {counts['missing']}/{counts['total']} ({percentage(counts['missing'], counts['total'])}).",
        "This is match-level coverage, not a percentage of individual metrics or all player appearances.",
        "Empty provider responses contain no player denominator.",
        "",
        "Season coverage:",
    ]
    periods = completed.annotate(period=Coalesce("award_season__name", "competition_season__season__name")).values("period").annotate(
        total=Count("pk"), missing=Count("pk", filter=Q(stats_ingested_at__isnull=True)),
    ).order_by("period")
    for period in periods:
        lines.append(f"  {period['period']}: {period['missing']}/{period['total']} matches missing ({percentage(period['missing'], period['total'])}).")
    rows = report_rows()
    lines += ["", f"Recorded identity incidents: {len(rows)}", ""]
    for row in rows:
        fixture = row["fixture"]
        season = fixture.award_season or fixture.competition_season.season
        lines += [
            f"{fixture.home_team.name} vs {fixture.away_team.name} — fixture {fixture.provider_id}",
            f"  Played: {fixture.starts_at:%Y-%m-%d}; season {season.name}; {fixture.competition_season.competition.name}",
            f"  Status: {row['status']}",
            f"  Unverifiable playing rows: {row['bad']}/{row['total']} ({percentage(row['bad'], row['total'])}).",
            "  Scoring impact: " + ("entire match excluded." if not fixture.stats_ingested_at else
                "identifiable players included; unverifiable rows excluded." if row["bad"] else "usable player statistics loaded."),
        ]
        if row["bad"]:
            lines.append("  Names supplied by the provider (unverified): " + "; ".join(p["name"] for p in row["evidence"]["players"]))
        if row["review"] and row["review"].decision == FixtureIdentityReview.Decision.PENDING:
            links = approval_links(row["review"])
            lines += [f"  Yes — reject whole match: {links['REJECT']}", f"  No — import identifiable players only: {links['IMPORT']}",
                "  Admin login and explicit confirmation are required. Opening a link makes no change."]
        lines.append("")
    lines += ["Site: https://x.tuloss.com/merit/", "Published snapshots remain unchanged. This report uses retained data only; no API calls."]
    return "\n".join(lines)


def send_weekly_report(as_of=None):
    if not settings.MERIT_PRODUCTION_ALERTS:
        return 0
    as_of = as_of or timezone.now()
    week = as_of.date() - timedelta(days=as_of.weekday())
    with application_lock("weekly_player_stats_email") as acquired:
        if not acquired:
            return 0
        receipt, _ = ProviderSyncState.objects.get_or_create(provider="merit_alerts", sync_key=f"weekly-player-stats:{week}")
        if receipt.last_success_at:
            return 0
        receipt.last_attempt_at = as_of
        try:
            accepted = send_mail(f"[Merit] Weekly player-statistics report — week {week}", build_report(as_of),
                settings.DEFAULT_FROM_EMAIL, [settings.MERIT_ALERT_EMAIL])
            if accepted != 1:
                raise RuntimeError("Mail transport did not accept the weekly report")
        except Exception as exc:
            receipt.last_error = safe_reason(exc)
            receipt.save()
            raise
        receipt.last_success_at = timezone.now()
        receipt.last_error = ""
        receipt.metadata = {"delivery": "accepted_by_mail_transport", "week": str(week)}
        receipt.save()
        return 1
