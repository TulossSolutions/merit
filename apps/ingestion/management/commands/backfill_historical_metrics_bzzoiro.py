"""Backfill missing historical tackles/duels from Bzzoiro and publish additive v4.0 snapshots."""
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.bzzoiro_metric_backfill import (
    TARGET_SPECS,
    dry_run_summary,
    publish_backfilled_seasons,
    run_backfill,
)


class Command(BaseCommand):
    help = (
        "Backfill missing 2015-16/2016-17 tackles and 2019-20 duels from Bzzoiro "
        "(resumable via RawProviderPayload cache) and optionally publish additive v4.0 snapshots."
    )

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Fetch from Bzzoiro and upsert missing target metrics.")
        parser.add_argument("--publish", action="store_true", help="Publish additive v4.0 correction snapshots.")
        parser.add_argument(
            "--seasons",
            nargs="*",
            default=list(TARGET_SPECS.keys()),
            help="Subset of seasons (default: 2015-16 2016-17 2019-20).",
        )
        parser.add_argument("--max-requests", type=int, default=6000, help="Max Bzzoiro API requests for this run.")
        parser.add_argument("--min-interval", type=float, default=0.12, help="Min seconds between Bzzoiro requests.")
        parser.add_argument("--quota-reserve", type=int, default=500, help="Stop when daily quota reaches this reserve.")
        parser.add_argument("--formula-version", default="4.0", help="Formula version to publish (default: 4.0).")

    def handle(self, *args, **options):
        seasons = list(options["seasons"])
        unknown = [s for s in seasons if s not in TARGET_SPECS]
        if unknown:
            raise CommandError(f"Unsupported season(s): {unknown}. Allowed: {list(TARGET_SPECS)}")

        try:
            if not options["apply"] and not options["publish"]:
                summary = dry_run_summary(seasons)
                self.stdout.write(f"Dry run — total missing fixtures: {summary['total_missing']} (API calls: 0)")
                for s in summary["seasons"]:
                    self.stdout.write(
                        f"  {s['season']} ({s['metric']}): {s['missing']} missing | {', '.join(s['details'])}"
                    )
                return

            if options["apply"]:
                provider = BzzoiroProvider()
                provider.configure_request_limits(
                    max_requests=options["max_requests"],
                    min_interval=options["min_interval"],
                )
                provider.quota_reserve = options["quota_reserve"]
                result = run_backfill(provider, seasons, stdout=self.stdout)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Backfill summary: metrics_upserted={result['metrics_upserted']}, "
                        f"requests_made={result['requests_made']}, "
                        f"quota_remaining={result.get('quota_remaining')}, "
                        f"quota_stopped={result['quota_stopped']}"
                    )
                )
                for slug, ss in result["seasons"].items():
                    pr = (ss["players_matched"] / ss["players_total"] * 100) if ss["players_total"] else 0.0
                    self.stdout.write(
                        f"  {slug} ({ss['metric']}): events={ss['event_matched']}/{ss['missing_fixtures']} "
                        f"(unmatched={ss['event_unmatched']}) | players={ss['players_matched']}/{ss['players_total']} ({pr:.1f}%) "
                        f"| tiers={ss['tiers']} | upserted={ss['metrics_upserted']}"
                    )
                if result["quota_stopped"]:
                    raise CommandError("Stopped early due to quota/budget limit; re-run --apply later to resume.")

            if options["publish"]:
                published = publish_backfilled_seasons(
                    seasons,
                    formula_version=options["formula_version"],
                    stdout=self.stdout,
                )
                for item in published:
                    state = "already published" if item["skipped"] else "published"
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"  {item['season']}: snapshot {item['snapshot_id']} ({item['coverage']} leagues, {state})"
                        )
                    )
        except ValidationError as exc:
            raise CommandError(f"Historical metric backfill blocked: {exc}") from exc
