import hashlib
import json
from pathlib import Path

from django.core.management.base import BaseCommand

from apps.core.services import resolve_season
from apps.ingestion.services.bridge import (
    apply_bridge_matches,
    find_bridge_candidates,
    hydrate_api_football_player_metadata,
)


class Command(BaseCommand):
    help = "Bridge active Bzzoiro players to canonical API-Football players via PlayerIdentityAlias."

    def add_arguments(self, parser):
        parser.add_argument("--season", default=None)
        parser.add_argument("--report-path", default="docs/bzzoiro_player_bridge_report.json")
        parser.add_argument("--reviewer", default="automated-birth-name-bridge")
        parser.add_argument("--skip-hydrate", action="store_true")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        if not options["skip_hydrate"]:
            hydrated = hydrate_api_football_player_metadata()
            self.stdout.write(
                f"Hydrated api_football metadata from {hydrated['scanned_pages']} retained profile page(s): "
                f"{hydrated['updated']} player(s) updated."
            )
        season = resolve_season(options["season"]) if options["season"] else None
        result = find_bridge_candidates(season=season)
        report = {
            "season": season.slug if season else "all",
            "auto_matched": [
                {
                    "bzzoiro_id": bzz.provider_id,
                    "bzzoiro_name": bzz.name,
                    "api_football_id": api.provider_id,
                    "api_football_name": api.name,
                    "birth_date": bzz.birth_date.isoformat() if bzz.birth_date else None,
                    "reason": reason,
                }
                for bzz, api, reason in result["auto_matched"]
            ],
            "ambiguous": [
                {
                    "bzzoiro_id": bzz.provider_id,
                    "bzzoiro_name": bzz.name,
                    "birth_date": bzz.birth_date.isoformat() if bzz.birth_date else None,
                    "reason": reason,
                    "candidates": [
                        {"api_football_id": c.provider_id, "name": c.name, "birth_date": c.birth_date.isoformat() if c.birth_date else None}
                        for c in candidates
                    ],
                }
                for bzz, candidates, reason in result["ambiguous"]
            ],
            "unmatched": [
                {
                    "bzzoiro_id": bzz.provider_id,
                    "bzzoiro_name": bzz.name,
                    "birth_date": bzz.birth_date.isoformat() if bzz.birth_date else None,
                }
                for bzz in result["unmatched"]
            ],
        }
        encoded = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        report_path = Path(options["report_path"])
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_bytes(encoded)
        self.stdout.write(
            f"Bridge report written to {report_path} (sha256={digest}): "
            f"auto_matched={len(report['auto_matched'])}, ambiguous={len(report['ambiguous'])}, unmatched={len(report['unmatched'])}"
        )
        if not options["apply"]:
            self.stdout.write("Dry run complete; re-run with --apply to create PlayerIdentityAlias records.")
            return
        applied = apply_bridge_matches(
            result["auto_matched"],
            source_path=report_path.as_posix(),
            source_sha256=digest,
            reviewer=options["reviewer"],
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Applied {applied['created_aliases']} aliases "
                f"(moved {applied['moved_fixtures']} fixture rows, {applied['moved_team_seasons']} team-season rows)."
            )
        )
