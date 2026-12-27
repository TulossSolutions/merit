"""Validate, stage, and apply the audited 34-fixture Bzzoiro historical patch."""
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.bzzoiro_patch import apply_bzzoiro_patch, stage_bzzoiro_patch


class Command(BaseCommand):
    help = (
        "Validate/stage (from Bzzoiro) or apply (zero API calls) the 34 missing historical "
        "fixtures (29 2017/18 UCL knockouts + 5 Top-5 domestic league matches)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--stage",
            action="store_true",
            help="Fetch from Bzzoiro and persist RawProviderPayload + VERIFIED FixtureStatReconstruction rows.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply staged VERIFIED reconstructions and publish additive season corrections (no API calls).",
        )
        parser.add_argument(
            "--no-publish",
            action="store_true",
            help="When used with --apply, write PlayerFixture/Metrics without rebuilding Elo or publishing snapshots.",
        )

    def handle(self, *args, **options):
        if options["stage"] and options["apply"]:
            raise CommandError("Run --stage and --apply separately so staged evidence can be inspected first.")
        try:
            if options["apply"]:
                result = apply_bzzoiro_patch(publish_corrections=not options["no_publish"])
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Applied {result['applied_fixtures']} fixtures and {result['applied_rows']} player rows "
                        f"(API calls: 0)."
                    )
                )
                for snap in result["snapshots"]:
                    state = "already published" if snap["skipped"] else "published"
                    self.stdout.write(
                        f"  {snap['season']}: snapshot {snap['snapshot_id']} (v{snap['formula']}, "
                        f"coverage={snap['percent']}%, {state})"
                    )
                return

            provider = BzzoiroProvider()
            provider.configure_request_limits(max_requests=120, min_interval=0.12)
            result = stage_bzzoiro_patch(provider, stage=bool(options["stage"]))
            action = "Staged" if result["staged"] else "Validated"
            self.stdout.write(
                self.style.SUCCESS(
                    f"{action} {result['fixtures']} fixtures, {result['player_rows']} player rows "
                    f"({result['unique_players']} unique canonical players) across {', '.join(result['seasons'])}; "
                    f"requests_made={result['requests_made']}."
                )
            )
        except ValidationError as exc:
            raise CommandError(f"Bzzoiro historical patch blocked: {exc}") from exc
