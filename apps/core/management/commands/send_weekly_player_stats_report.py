from django.core.management.base import BaseCommand

from apps.core.player_stat_reports import build_report, send_weekly_report


class Command(BaseCommand):
    help = "Email the weekly player-statistics report from retained data; no API requests."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Print the report without sending or storing a receipt.")

    def handle(self, *args, **options):
        if options["dry_run"]:
            self.stdout.write(build_report())
        else:
            self.stdout.write(f"Weekly reports accepted by mail transport: {send_weekly_report()}")
