"""Cross-provider player identity bridge (Bzzoiro -> canonical API-Football)."""
import re
import unicodedata
from collections import defaultdict
from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.football.award_periods import fixtures_for_award_period
from apps.football.models import Player, PlayerFixture, PlayerTeamSeason
from apps.ingestion.models import PlayerIdentityAlias, ProviderSyncState, RawProviderPayload
from apps.scoring.models import PlayerSeasonScore


def _parse_birth_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def hydrate_api_football_player_metadata():
    """Populate missing birth_date/first_name/last_name on api_football Players from retained profile pages."""
    missing = {
        player.provider_id: player
        for player in Player.objects.filter(provider="api_football")
        .exclude(provider_id="0")
        .filter(Q(birth_date__isnull=True) | Q(first_name__isnull=True) | Q(first_name="") | Q(last_name__isnull=True) | Q(last_name=""))
    }
    if not missing:
        return {"scanned_pages": 0, "updated": 0}

    pages = RawProviderPayload.objects.filter(
        provider="api_football",
        resource_type="player_profile_page",
    )
    state = ProviderSyncState.objects.filter(
        provider="api_football",
        sync_key="player-profile-catalogue",
    ).first()
    generation = (state.metadata or {}).get("generation") if state else None
    if generation:
        gen_pages = pages.filter(provider_resource_id__startswith=f"{generation}:")
        if gen_pages.exists():
            pages = gen_pages

    scanned = 0
    to_update = {}
    for raw in pages.order_by("-pk").only("payload").iterator(chunk_size=25):
        scanned += 1
        rows = (raw.payload or {}).get("response") or []
        for entry in rows:
            pdata = entry.get("player") or {}
            pid = str(pdata.get("id") or "")
            player = missing.get(pid)
            if player is None:
                continue
            changed = False
            bdate = _parse_birth_date((pdata.get("birth") or {}).get("date"))
            fname = (pdata.get("firstname") or "").strip()[:80] or None
            lname = (pdata.get("lastname") or "").strip()[:80] or None
            if player.birth_date is None and bdate is not None:
                player.birth_date = bdate
                changed = True
            if not player.first_name and fname:
                player.first_name = fname
                changed = True
            if not player.last_name and lname:
                player.last_name = lname
                changed = True
            if changed:
                to_update[player.pk] = player
            if player.birth_date is not None and player.first_name and player.last_name:
                missing.pop(pid, None)
        if not missing:
            break

    updated_list = list(to_update.values())
    if updated_list:
        Player.objects.bulk_update(
            updated_list,
            ["birth_date", "first_name", "last_name"],
            batch_size=500,
        )
    return {"scanned_pages": scanned, "updated": len(updated_list)}


def _normalize_name(value):
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_text.casefold()).strip()
    return cleaned


def _player_name_variants(player):
    variants = set()
    for raw in (player.name, player.common_name):
        norm = _normalize_name(raw)
        if norm:
            variants.add(norm)
    full = _normalize_name(f"{player.first_name or ''} {player.last_name or ''}")
    if full:
        variants.add(full)
    return variants


def _surname_and_initial(norm_name):
    parts = norm_name.split()
    if len(parts) < 2:
        return None, None
    return parts[-1], parts[0][0]


def _bzzoiro_queryset(season=None):
    qs = Player.objects.filter(provider="bzzoiro", canonical_identity__isnull=True)
    if season is not None:
        fixtures = fixtures_for_award_period(season)
        qs = qs.filter(
            Q(playerfixture__fixture__in=fixtures) | Q(playerteamseason__season=season)
        ).distinct()
    return qs.order_by("pk")


def _api_football_index():
    by_birth = defaultdict(list)
    by_name = defaultdict(list)
    canonical_players = Player.objects.filter(
        provider="api_football",
        canonical_identity__isnull=True,
    ).exclude(provider_id="0")
    for player in canonical_players.iterator(chunk_size=1000):
        variants = _player_name_variants(player)
        if player.birth_date is not None:
            by_birth[player.birth_date].append((player, variants))
        for variant in variants:
            by_name[variant].append(player)
    return by_birth, by_name


def find_bridge_candidates(season=None):
    """Classify un-aliased Bzzoiro players into auto_matched, ambiguous, and unmatched."""
    by_birth, by_name = _api_football_index()
    tentative = []
    ambiguous = []
    unmatched = []

    for bzz in _bzzoiro_queryset(season):
        bzz_variants = _player_name_variants(bzz)
        bzz_surname_initials = {
            pair for pair in (_surname_and_initial(v) for v in bzz_variants) if pair != (None, None)
        }

        if bzz.birth_date is not None:
            pool = by_birth.get(bzz.birth_date, [])
            exact_hits = []
            surname_hits = []
            for api_player, api_variants in pool:
                if bzz_variants & api_variants:
                    exact_hits.append(api_player)
                    continue
                api_surname_initials = {
                    pair for pair in (_surname_and_initial(v) for v in api_variants) if pair != (None, None)
                }
                if bzz_surname_initials & api_surname_initials:
                    surname_hits.append(api_player)

            hits = exact_hits if exact_hits else surname_hits
            if len(hits) == 1:
                reason = "birth_date_and_exact_name" if exact_hits else "birth_date_and_surname_initial"
                tentative.append((bzz, hits[0], reason))
            elif len(hits) > 1:
                ambiguous.append((bzz, hits, "multiple_birth_date_matches"))
            else:
                # Fall back to reporting name-only hits for manual review.
                name_hits = {p.pk: p for v in bzz_variants for p in by_name.get(v, [])}
                if name_hits:
                    ambiguous.append((bzz, list(name_hits.values()), "name_only_birth_date_mismatch"))
                else:
                    unmatched.append(bzz)
        else:
            name_hits = {p.pk: p for v in bzz_variants for p in by_name.get(v, [])}
            if name_hits:
                ambiguous.append((bzz, list(name_hits.values()), "missing_birth_date"))
            else:
                unmatched.append(bzz)

    # Reject collisions where multiple Bzzoiro players claim the same canonical API-Football player.
    claims = defaultdict(list)
    for item in tentative:
        claims[item[1].pk].append(item)

    auto_matched = []
    for item in tentative:
        bzz, canonical, reason = item
        if len(claims[canonical.pk]) == 1:
            auto_matched.append((bzz, canonical, reason))
        else:
            ambiguous.append((bzz, [canonical], "canonical_player_claimed_by_multiple_bzzoiro_players"))

    return {
        "auto_matched": auto_matched,
        "ambiguous": ambiguous,
        "unmatched": unmatched,
    }


@transaction.atomic
def apply_bridge_matches(
    matches,
    *,
    source_path,
    source_sha256,
    reviewer="automated-birth-name-bridge",
):
    """Persist verified cross-provider PlayerIdentityAlias records and move appearances."""
    created = 0
    moved_fixtures = 0
    moved_team_seasons = 0
    for item in matches:
        bzz_player, canonical_player = item[0], item[1]
        reason = item[2] if len(item) > 2 else "manual_bridge"
        old = Player.objects.select_for_update().get(pk=bzz_player.pk)
        canonical = Player.objects.select_for_update().get(pk=canonical_player.pk)
        if old.pk == canonical.pk:
            raise ValidationError("Cannot alias a player to itself")
        if PlayerIdentityAlias.objects.filter(alias_player=canonical).exists() or PlayerIdentityAlias.objects.filter(canonical_player=old).exists():
            raise ValidationError("Identity alias chains are not supported")
        existing = PlayerIdentityAlias.objects.filter(alias_player=old).first()
        if existing:
            if existing.canonical_player_id != canonical.pk:
                raise ValidationError("Alias already has a different canonical player")
            continue
        rows = PlayerFixture.objects.filter(player=old)
        if rows.filter(fixture_id__in=PlayerFixture.objects.filter(player=canonical).values("fixture_id")).exists():
            raise ValidationError(f"Overlapping fixture identities require manual review ({old.provider_id} -> {canonical.provider_id})")
        if (
            old.ranking_entries.exists()
            or old.campaign_contributions.exists()
            or PlayerSeasonScore.objects.filter(player=old).exists()
        ):
            raise ValidationError(f"Historical linked records block bridging {old.provider_id} -> {canonical.provider_id}")
        PlayerIdentityAlias.objects.create(
            alias_player=old,
            canonical_player=canonical,
            source_path=source_path,
            source_sha256=source_sha256,
            reviewer=reviewer,
            reviewed_at=timezone.now(),
            note=f"Cross-provider bridge ({reason}): {old.provider}:{old.provider_id} -> {canonical.provider}:{canonical.provider_id}",
        )
        moved_fixtures += rows.update(player=canonical)
        for pts in PlayerTeamSeason.objects.filter(player=old):
            exists = PlayerTeamSeason.objects.filter(
                player=canonical,
                team_id=pts.team_id,
                season_id=pts.season_id,
                competition_season_id=pts.competition_season_id,
            ).exists()
            if exists:
                pts.delete()
            else:
                pts.player = canonical
                pts.save(update_fields=["player", "updated_at"])
                moved_team_seasons += 1
        old.active = False
        old.save(update_fields=["active", "updated_at"])
        created += 1
    return {
        "created_aliases": created,
        "moved_fixtures": moved_fixtures,
        "moved_team_seasons": moved_team_seasons,
    }
