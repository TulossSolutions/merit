import hashlib
import json

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.core.services import application_lock
from apps.football.models import Fixture
from apps.ingestion.models import RawProviderPayload
from apps.ingestion.providers.api_football import ApiFootballProvider
from apps.ingestion.services.identity import REJECTION_THRESHOLD_PERCENT, evidence_payload
from apps.ingestion.services.sync import ingest_fixture_bundle


class Command(BaseCommand):
    help = "Restore identifiable players in below-threshold fixtures using retained payloads only. Default: dry run."

    def add_arguments(self, parser):
        parser.add_argument("--fixture-ids", nargs="+", required=True)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        with application_lock("season_backfill") as acquired:
            if not acquired:
                raise CommandError("Archive/replay job is busy; no fixture was changed.")
            count = 0
            for fixture_id in dict.fromkeys(options["fixture_ids"]):
                fixture = Fixture.objects.select_for_update().select_related("competition_season").filter(
                    provider="api_football", provider_id=fixture_id, status=Fixture.Status.FINISHED,
                ).first()
                if fixture is None:
                    raise CommandError(f"Unknown completed API-Football fixture: {fixture_id}")
                if fixture.stats_ingested_at:
                    self.stdout.write(f"{fixture_id}: already usable; skipped.")
                    continue
                source = RawProviderPayload.objects.filter(provider="api_football", resource_type="fixture",
                    provider_resource_id=fixture_id).order_by("-received_at", "-pk").first()
                if source is None:
                    raise CommandError(f"{fixture_id}: no retained fixture payload.")
                checksum = hashlib.sha256(json.dumps(source.payload, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
                if checksum != source.payload_sha256:
                    raise CommandError(f"{fixture_id}: retained payload checksum mismatch.")
                bundle = ApiFootballProvider().normalize_fixture(evidence_payload(source.payload))
                playing = [row for row in bundle.participations if row.minutes > 0]
                bad = [row for row in playing if str(row.player.id) == "0"]
                if not bad or len(bad)*100 >= len(playing)*REJECTION_THRESHOLD_PERCENT:
                    raise CommandError(f"{fixture_id}: not a below-30% identity rejection; use its admin approval workflow.")
                verified = len(playing)-len(bad)
                if options["apply"]:
                    imported = ingest_fixture_bundle(bundle, fixture.competition_season, "api_football", f"local:identity-reintegration:{source.pk}")
                    if not imported.stats_ingested_at:
                        raise CommandError(f"{fixture_id}: other validation still prevents import; batch rolled back.")
                count += verified
                self.stdout.write(f"{fixture_id}: {'restored' if options['apply'] else 'would restore'} {verified} identifiable playing rows; {len(bad)} ID-0 playing rows excluded.")
            self.stdout.write(f"Total: {count} identifiable playing rows. No API calls or snapshot changes.")
