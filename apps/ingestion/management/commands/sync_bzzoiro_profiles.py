from django.core.management.base import BaseCommand, CommandError

from apps.core.services import resolve_season
from apps.football.award_periods import fixtures_for_award_period
from apps.football.models import Player
from apps.ingestion.providers import get_provider
from apps.ingestion.providers.base import ProviderRequestLimitReached
from apps.ingestion.services.profiles import sync_bzzoiro_profiles


class Command(BaseCommand):
    help = "Fetch targeted Bzzoiro player profiles for active players lacking fresh profile evidence."

    def add_arguments(self, parser):
        parser.add_argument("--season", default=None)
        parser.add_argument("--max-age-days", type=int, default=30)
        parser.add_argument("--force", action="store_true")
        parser.add_argument("--use-squads", action="store_true")
        parser.add_argument("--max-requests", type=int, default=None)

    def handle(self, *args, **options):
        provider = get_provider()
        if provider.provider_name != "bzzoiro":
            raise CommandError("sync_bzzoiro_profiles requires FOOTBALL_PROVIDER=bzzoiro")
        if options["max_requests"] is not None:
            provider.configure_request_limits(max_requests=options["max_requests"])
        player_ids = None
        if options["season"]:
            season = resolve_season(options["season"])
            player_ids = list(
                Player.objects.filter(
                    provider="bzzoiro",
                    canonical_identity__isnull=True,
                    playerfixture__fixture__in=fixtures_for_award_period(season),
                )
                .values_list("pk", flat=True)
                .distinct()
            )
        try:
            result = sync_bzzoiro_profiles(
                provider,
                player_ids=player_ids,
                max_age_days=options["max_age_days"],
                force=options["force"],
                use_squads=options["use_squads"],
                report=lambda msg, flush=False: self.stdout.write(msg),
            )
        except ProviderRequestLimitReached as exc:
            raise CommandError(f"Profile sync paused at request limit: {exc}") from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"Synced {result['updated']}/{result['requested']} Bzzoiro player profiles ({result['unavailable']} unavailable)."
            )
        )
