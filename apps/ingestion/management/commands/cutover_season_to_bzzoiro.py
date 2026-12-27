import json
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.text import slugify

from apps.core.services import resolve_season
from apps.football.models import (
    CampaignPolicy,
    Competition,
    CompetitionSeason,
    Fixture,
    PlayerFixture,
    PlayerTeamSeason,
    Season,
    TeamCompetitionSeason,
    WinningCampaign,
)
from apps.rankings.models import RankingSnapshot
from apps.scoring.models import PlayerSeasonScore, ScoringFormula
from apps.scoring.services.campaigns import validate_campaign_policy
from apps.scoring.services.formulas import validate_formula

BZZOIRO_POLICY_FILES = (
    "campaign_policies/bzzoiro-domestic-title-1.0.json",
    "campaign_policies/bzzoiro-ucl-title-1.0.json",
    "campaign_policies/bzzoiro-national-major-title-1.0.json",
)
BZZOIRO_FORMULA_FILE = "scoring_formulas/v2_0.json"

# All 13 verified Bzzoiro competition IDs (from /api/v2/leagues/?include_inactive=true&is_women=false).
BZZOIRO_COMPETITIONS = (
    ("1", "Premier League", "DOMESTIC_LEAGUE", "CLUB", "LEAGUE", "DOMESTIC"),
    ("3", "La Liga", "DOMESTIC_LEAGUE", "CLUB", "LEAGUE", "DOMESTIC"),
    ("4", "Serie A", "DOMESTIC_LEAGUE", "CLUB", "LEAGUE", "DOMESTIC"),
    ("5", "Bundesliga", "DOMESTIC_LEAGUE", "CLUB", "LEAGUE", "DOMESTIC"),
    ("6", "Ligue 1", "DOMESTIC_LEAGUE", "CLUB", "LEAGUE", "DOMESTIC"),
    ("7", "Champions League", "UCL", "CLUB", "CUP", "CONTINENTAL"),
    ("27", "World Cup", "CUP", "NATIONAL", "CUP", "GLOBAL"),
    ("30", "Africa Cup of Nations", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
    ("64", "UEFA Nations League", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
    ("66", "UEFA Euro", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
    ("67", "Copa America", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
    ("68", "AFC Asian Cup", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
    ("69", "CONCACAF Gold Cup", "CUP", "NATIONAL", "CUP", "CONTINENTAL"),
)

# Verified 2026/27 active Bzzoiro editions: (comp_id, season_id, edition_name, starts_on, ends_on, context_policy_version)
BZZOIRO_2026_27_EDITIONS = (
    ("1", "1058", "Premier League 26/27", date(2026, 7, 1), date(2027, 6, 30), None),
    ("3", "1307", "La Liga 26/27", date(2026, 7, 1), date(2027, 6, 30), None),
    ("4", "1375", "Serie A 26/27", date(2026, 7, 1), date(2027, 6, 30), None),
    ("5", "1091", "Bundesliga 26/27", date(2026, 7, 1), date(2027, 6, 30), None),
    ("6", "1311", "Ligue 1 26/27", date(2026, 7, 1), date(2027, 6, 30), None),
    ("7", "1112", "UEFA Champions League 26/27", date(2026, 7, 1), date(2027, 6, 30), "bzzoiro-ucl-1.0"),
    ("64", "1430", "UEFA Nations League 26/27", date(2026, 7, 1), date(2027, 6, 30), "bzzoiro-national-major-1.0"),
    ("68", "1080", "AFC Asian Cup 2027", date(2027, 1, 1), date(2027, 12, 31), "bzzoiro-national-major-1.0"),
)


def _setup_bzzoiro_metadata(season):
    base_dir = Path(__file__).resolve().parents[4]
    policies = {}
    for rel_path in BZZOIRO_POLICY_FILES:
        data = json.loads((base_dir / rel_path).read_text(encoding="utf-8"))
        checksum = validate_campaign_policy(data["config"])
        policy, _ = CampaignPolicy.objects.get_or_create(
            version=data["version"],
            defaults={"config": data["config"], "checksum_sha256": checksum},
        )
        policies[data["version"]] = policy

    formula_data = json.loads((base_dir / BZZOIRO_FORMULA_FILE).read_text(encoding="utf-8"))
    formula_checksum = validate_formula(formula_data)
    formula, _ = ScoringFormula.objects.get_or_create(
        version=formula_data["version"],
        defaults={
            "name": formula_data["name"],
            "config": formula_data,
            "checksum_sha256": formula_checksum,
            "is_active": True,
        },
    )
    ScoringFormula.objects.filter(is_active=True).exclude(pk=formula.pk).update(is_active=False)
    if not formula.is_active:
        formula.is_active = True
        formula.save(update_fields=["is_active"])

    competitions = {}
    for cid, name, ctype, part, fmt, scope in BZZOIRO_COMPETITIONS:
        comp, _ = Competition.objects.update_or_create(
            provider="bzzoiro",
            provider_id=cid,
            defaults={
                "name": name,
                "slug": f"bzzoiro-{slugify(name)}",
                "competition_type": ctype,
                "participant_type": part,
                "format": fmt,
                "scope": scope,
                "is_tracked": True,
            },
        )
        competitions[cid] = comp

    editions_created = 0
    if season.slug == "2026-27":
        for cid, sid, edition_name, starts_on, ends_on, policy_version in BZZOIRO_2026_27_EDITIONS:
            CompetitionSeason.objects.update_or_create(
                competition=competitions[cid],
                season=season,
                defaults={
                    "provider_season_id": f"{cid}:{sid}",
                    "edition_name": edition_name,
                    "starts_on": starts_on,
                    "ends_on": ends_on,
                    "context_policy": policies[policy_version] if policy_version else None,
                    "is_active": True,
                },
            )
            editions_created += 1

    return {
        "policies": len(policies),
        "formula_version": formula.version,
        "competitions": len(competitions),
        "editions": editions_created,
    }


class Command(BaseCommand):
    help = "Safely remove api_football operational rows for a target season to cut over cleanly to Bzzoiro."

    def add_arguments(self, parser):
        parser.add_argument("--season", default="2026-27")
        parser.add_argument("--setup-bzzoiro", action="store_true")
        parser.add_argument("--set-current", action="store_true")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        season = resolve_season(options["season"])
        api_editions = CompetitionSeason.objects.filter(
            season=season,
            competition__provider="api_football",
        )
        if WinningCampaign.objects.filter(edition__in=api_editions).exists():
            raise CommandError(
                f"Refusing cutover for {season.slug}: WinningCampaign records exist for api_football editions."
            )
        fixtures = Fixture.objects.filter(
            competition_season__in=api_editions,
            provider="api_football",
        )
        player_fixtures = PlayerFixture.objects.filter(fixture__in=fixtures)
        team_seasons = TeamCompetitionSeason.objects.filter(competition_season__in=api_editions)
        player_team_seasons = PlayerTeamSeason.objects.filter(season=season, competition_season__in=api_editions)
        scores = PlayerSeasonScore.objects.filter(season=season)
        public_snapshots = RankingSnapshot.objects.filter(season=season, is_public=True)

        summary = {
            "competition_seasons": api_editions.count(),
            "fixtures": fixtures.count(),
            "player_fixtures": player_fixtures.count(),
            "team_competition_seasons": team_seasons.count(),
            "player_team_seasons": player_team_seasons.count(),
            "player_season_scores": scores.count(),
            "public_snapshots_to_hide": public_snapshots.count(),
            "setup_bzzoiro": bool(options["setup_bzzoiro"]),
            "set_current": bool(options["set_current"]),
        }
        self.stdout.write(f"Cutover plan for {season.slug}: {summary}")
        if not options["apply"]:
            self.stdout.write("Dry run complete; re-run with --apply to execute cutover.")
            return

        with transaction.atomic():
            hidden = public_snapshots.update(is_public=False)
            deleted_scores, _ = scores.delete()
            deleted_fixtures, _ = fixtures.delete()
            deleted_team_seasons, _ = team_seasons.delete()
            deleted_player_team_seasons, _ = player_team_seasons.delete()
            deleted_editions, _ = api_editions.delete()
            setup_info = _setup_bzzoiro_metadata(season) if options["setup_bzzoiro"] else None
            if options["set_current"]:
                Season.objects.filter(is_current=True).exclude(pk=season.pk).update(is_current=False)
                if not season.is_current:
                    season.is_current = True
                    season.save(update_fields=["is_current", "updated_at"])

        msg = (
            f"Cutover complete for {season.slug}: hid {hidden} public snapshot(s), "
            f"deleted {deleted_scores} score row(s), {deleted_fixtures} fixture cascade row(s), "
            f"{deleted_team_seasons} team-season row(s), {deleted_player_team_seasons} player-team-season row(s), "
            f"and {deleted_editions} competition-season row(s). All api_football players/teams/history preserved."
        )
        if setup_info:
            msg += f" Bootstrapped Bzzoiro: {setup_info}."
        if options["set_current"]:
            msg += f" Marked {season.slug} as current season."
        self.stdout.write(self.style.SUCCESS(msg))
