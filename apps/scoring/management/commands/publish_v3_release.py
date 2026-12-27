"""Backfill retained 2026/27 Bzzoiro v3.0 metrics, activate v3.0, and publish all 12 seasons."""
import hashlib
import json
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.core.services import application_lock
from apps.football.models import Fixture, Player, PlayerFixture, PlayerFixtureMetric, Season
from apps.ingestion.models import RawProviderPayload
from apps.ingestion.providers.bzzoiro import BzzoiroProvider
from apps.ingestion.services.reviews import resolve_provider_aliases
from apps.rankings.models import RankingSnapshot
from apps.rankings.services.publish import publish
from apps.scoring.models import ScoringFormula
from apps.scoring.services.calculate import recompute_scores
from apps.scoring.services.formulas import validate_formula

V3_NEW_METRICS = frozenset({
    "expected_goals",
    "goals_minus_xg",
    "expected_assists",
    "goals_prevented",
    "total_progression",
    "penalty_saves",
    "tackles_won",
    "blocks",
    "challenges_lost",
    "card_points",
})


def _backfill_bzzoiro_v3_metrics(*, apply=False):
    s26 = Season.objects.filter(slug="2026-27").first()
    if s26 is None:
        return {"fixtures": 0, "metrics_upserted": 0}
    fixtures = {
        f.provider_id: f.pk
        for f in Fixture.objects.filter(
            provider="bzzoiro",
            competition_season__season=s26,
            status=Fixture.Status.FINISHED,
            stats_ingested_at__isnull=False,
        )
    }
    if not fixtures:
        return {"fixtures": 0, "metrics_upserted": 0}

    pf_map = {
        (fid, pid): pf_id
        for pf_id, fid, pid in PlayerFixture.objects.filter(fixture_id__in=fixtures.values()).values_list(
            "id", "fixture_id", "player_id"
        )
    }
    aliases = resolve_provider_aliases("bzzoiro")
    bzz_own = dict(Player.objects.filter(provider="bzzoiro", canonical_identity__isnull=True).values_list("provider_id", "pk"))

    normalizer = BzzoiroProvider.__new__(BzzoiroProvider)
    seen = set()
    to_upsert = []
    processed_fixtures = 0

    raw_qs = (
        RawProviderPayload.objects.filter(
            provider="bzzoiro",
            resource_type="fixture",
            provider_resource_id__in=list(fixtures.keys()),
        )
        .order_by("-pk")
        .only("provider_resource_id", "payload")
    )
    for rp in raw_qs.iterator(chunk_size=100):
        bfid = rp.provider_resource_id
        if bfid in seen:
            continue
        seen.add(bfid)
        fixture_pk = fixtures[bfid]
        bundle = normalizer.normalize_fixture(rp.payload)
        processed_fixtures += 1
        for part in bundle.participations:
            bpid = str(part.player.id)
            canon = aliases.get(bpid)
            canon_pk = canon.pk if canon is not None else bzz_own.get(bpid)
            if canon_pk is None:
                continue
            pf_id = pf_map.get((fixture_pk, canon_pk))
            if pf_id is None:
                continue
            for metric in part.metrics:
                if metric.key not in V3_NEW_METRICS:
                    continue
                to_upsert.append(
                    PlayerFixtureMetric(
                        player_fixture_id=pf_id,
                        metric_key=metric.key,
                        value=metric.value,
                        numerator=metric.numerator,
                        denominator=metric.denominator,
                        is_available=bool(metric.available),
                        source_type_id=f"bzzoiro_v3_backfill:{bfid}:{metric.key}",
                    )
                )

    if apply and to_upsert:
        with transaction.atomic():
            PlayerFixtureMetric.objects.bulk_create(
                to_upsert,
                batch_size=5000,
                update_conflicts=True,
                unique_fields=["player_fixture", "metric_key"],
                update_fields=["value", "numerator", "denominator", "is_available", "source_type_id", "updated_at"],
            )

    return {"fixtures": processed_fixtures, "metrics_upserted": len(to_upsert)}


class Command(BaseCommand):
    help = "Backfill 2026/27 Bzzoiro v3.0 metrics from retained payloads, activate v3.0, and publish all published seasons."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Execute DB writes and publish additive formula snapshots.")
        parser.add_argument("--seasons", nargs="*", help="Optional subset of season slugs (default: all published seasons).")
        parser.add_argument("--skip-backfill", action="store_true", help="Skip backfilling 2026/27 Bzzoiro metrics.")
        parser.add_argument("--formula-version", default="3.1", help="Formula version to publish (default: 3.1).")

    def handle(self, *args, **options):
        version = str(options["formula_version"]).strip()
        filename = f"v{version.replace('.', '_')}.json"
        path = settings.BASE_DIR / "scoring_formulas" / filename
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
            checksum = validate_formula(config)
            if config.get("version") != version:
                raise ValueError(f"Expected formula version {version}, got {config.get('version')}")
            for identity, review in (config.get("position_overrides") or {}).items():
                src_path = settings.BASE_DIR / review["source_path"]
                digest = hashlib.sha256(src_path.read_bytes()).hexdigest()
                if digest != review["source_sha256"]:
                    raise ValueError(f"Position override checksum mismatch for {identity} ({review['source_path']})")

            qs = Season.objects.filter(is_published=True).order_by("starts_on")
            if options["seasons"]:
                qs = qs.filter(slug__in=options["seasons"])
            seasons = list(qs)
            if not seasons:
                raise ValueError("No matching published seasons found")

            if not options["apply"]:
                bf = {"fixtures": 0, "metrics_upserted": 0} if options["skip_backfill"] else _backfill_bzzoiro_v3_metrics(apply=False)
                self.stdout.write(
                    f"Dry run v{version} (checksum={checksum[:12]}...): "
                    f"would backfill {bf['metrics_upserted']} metrics across {bf['fixtures']} 2026/27 fixtures "
                    f"and publish additive v{version} snapshots for {len(seasons)} season(s): "
                    f"{', '.join(s.slug for s in seasons)}. API calls: 0"
                )
                return

            with application_lock("season_backfill") as acquired:
                if not acquired:
                    raise CommandError("Archive backfill or weekly replay owns the shared lock")

                if not options["skip_backfill"]:
                    bf = _backfill_bzzoiro_v3_metrics(apply=True)
                    self.stdout.write(
                        f"Backfilled {bf['metrics_upserted']} v{version} metrics across {bf['fixtures']} 2026/27 fixtures (API calls: 0)."
                    )

                with transaction.atomic():
                    formula, created = ScoringFormula.objects.get_or_create(
                        version=version,
                        defaults={
                            "name": config["name"],
                            "config": config,
                            "checksum_sha256": checksum,
                            "notes": config.get("notes", ""),
                            "is_active": False,
                        },
                    )
                    if not created and (formula.checksum_sha256 != checksum or formula.config != config):
                        raise ValueError(f"Immutable formula v{version} already exists with different rules")
                    ScoringFormula.objects.filter(is_active=True).exclude(pk=formula.pk).update(is_active=False)
                    if not formula.is_active:
                        formula.is_active = True
                        formula.activated_at = timezone.now()
                        formula.save(update_fields=["is_active", "activated_at"])

                published_any = False
                for season in seasons:
                    base_snap = (
                        RankingSnapshot.objects.filter(season=season, is_public=True)
                        .exclude(formula=formula)
                        .order_by("-cutoff_at", "-published_at", "-pk")
                        .first()
                    )
                    if base_snap is None:
                        base_snap = (
                            RankingSnapshot.objects.filter(season=season, is_public=True)
                            .order_by("-cutoff_at", "-published_at", "-pk")
                            .first()
                        )
                    if base_snap is None:
                        self.stdout.write(f"  {season.slug}: no public baseline snapshot; skipped")
                        continue
                    cutoff = base_snap.cutoff_at
                    existing = RankingSnapshot.objects.filter(
                        season=season,
                        formula=formula,
                        cutoff_at=cutoff,
                        is_public=True,
                    ).first()
                    if existing:
                        self.stdout.write(f"  {season.slug}: v{version} snapshot {existing.pk} already published at {cutoff.isoformat()}")
                        continue
                    allow_unavail = (base_snap.coverage_summary or {}).get("policy") == "covered_matches"
                    with transaction.atomic():
                        recompute_scores(season, formula, cutoff)
                        snapshot = publish(season, formula, cutoff, allow_unavailable=allow_unavail)
                    published_any = True
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"  {season.slug}: published v{version} snapshot {snapshot.pk} "
                            f"({snapshot.entries.count()} entries, cutoff={cutoff.isoformat()}, "
                            f"coverage={(snapshot.coverage_summary or {}).get('percent')}%)"
                        )
                    )

                if published_any:
                    cache.clear()
                self.stdout.write(self.style.SUCCESS(f"Merit v{version} release complete. API calls: 0."))
        except (OSError, ValueError, ValidationError) as exc:
            raise CommandError(f"v{version} release blocked: {exc}") from exc
