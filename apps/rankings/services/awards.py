"""Read-only domain service for Merit Awards ("Hall of Merit").

All awards are deterministically derived from the canonical latest public
RankingSnapshot of completed published seasons (is_published=True,
is_current=False). No separate awards table exists and no public request
triggers calculations or provider calls.
"""
from collections import defaultdict
from decimal import Decimal

from apps.football.models import Position, Season
from apps.rankings.models import RankingEntry, RankingSnapshot

POSITION_ORDER = (Position.FWD, Position.MID, Position.DEF, Position.GK)
POSITION_SLUGS = {
    "attackers": Position.FWD,
    "midfielders": Position.MID,
    "defenders": Position.DEF,
    "goalkeepers": Position.GK,
}
SLUG_BY_POSITION = {pos: slug for slug, pos in POSITION_SLUGS.items()}
ROLE_SINGULARS = {
    Position.FWD: "Attacker",
    Position.MID: "Midfielder",
    Position.DEF: "Defender",
    Position.GK: "Goalkeeper",
}
ROLE_PLURALS = {
    Position.FWD: "Attackers",
    Position.MID: "Midfielders",
    Position.DEF: "Defenders",
    Position.GK: "Goalkeepers",
}
HEADLINE_METRICS = {
    Position.FWD: ("goals_per90", "assists_per90", "shots_on_target_per90"),
    Position.MID: ("key_passes_per90", "interceptions_per90", "pass_accuracy"),
    Position.DEF: ("duel_win_rate", "interceptions_per90", "tackles_per90"),
    Position.GK: ("save_percentage", "saves_per90", "clean_sheet_rate"),
}
RATE_METRIC_KEYS = frozenset({
    "save_percentage",
    "clean_sheet_rate",
    "duel_win_rate",
    "aerial_duel_win_rate",
    "pass_accuracy",
    "long_pass_accuracy",
    "goal_conversion_rate",
    "penalty_save_rate",
})
SIGNED_DISPLAY_METRIC_KEYS = frozenset({
    "goals_prevented_per90",
    "goals_minus_xg_per90",
    "total_progression_per90",
})


def award_year_for_season(season: Season) -> int:
    """Award edition year matches the calendar year the season concluded."""
    return season.ends_on.year


def player_monogram(name: str) -> str:
    """Return a crisp 1-2 character monogram fallback for portrait medallions."""
    parts = [part for part in (name or "").strip().split() if part]
    if not parts:
        return "M"
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    return parts[0][:2].upper()


def _format_metric_value(key: str, raw_value) -> str:
    val = float(raw_value)
    if key in RATE_METRIC_KEYS and 0 <= val <= 1:
        return f"{val * 100:.1f}%"
    if key in SIGNED_DISPLAY_METRIC_KEYS and val > 0:
        return f"+{val:.2f}"
    return f"{val:.2f}"


def format_proof_metrics(entry: RankingEntry, limit: int = 2) -> list[dict]:
    """Extract up to `limit` non-null active proof metrics for a laureate card."""
    breakdown = entry.metric_breakdown or {}
    preferred = HEADLINE_METRICS.get(entry.position, ())
    ordered_keys = list(preferred) + [key for key in breakdown if key not in preferred]
    results = []
    for key in ordered_keys:
        if len(results) >= limit:
            break
        metric = breakdown.get(key)
        if not isinstance(metric, dict):
            continue
        raw_value = metric.get("raw_value")
        if raw_value is None or metric.get("active") is False:
            continue
        results.append({
            "key": key,
            "label": metric.get("label") or key.replace("_", " ").title(),
            "formatted": _format_metric_value(key, raw_value),
            "percentile": metric.get("percentile"),
        })
    return results


def extract_trophies(entry: RankingEntry) -> list[dict]:
    """Return verified campaign titles frozen on the entry, if enabled."""
    achievements = (entry.context_summary or {}).get("achievements") or {}
    if not achievements.get("enabled"):
        return []
    return list(achievements.get("campaigns") or [])


def _completed_season_snapshots() -> list[tuple[Season, RankingSnapshot]]:
    """Return (season, canonical latest public snapshot) pairs, newest first."""
    seasons = list(
        Season.objects.filter(is_published=True, is_current=False).order_by("-starts_on")
    )
    if not seasons:
        return []
    snapshots = (
        RankingSnapshot.objects.filter(season__in=seasons, is_public=True)
        .select_related("season", "formula")
        .order_by("-cutoff_at", "-formula__is_active", "-published_at", "-pk")
    )
    canonical_by_season: dict[int, RankingSnapshot] = {}
    for snap in snapshots:
        canonical_by_season.setdefault(snap.season_id, snap)
    return [
        (season, canonical_by_season[season.pk])
        for season in seasons
        if season.pk in canonical_by_season
    ]


def _build_laureate(position: str, podium: list[RankingEntry]) -> dict:
    winner = podium[0]
    runner_up = podium[1] if len(podium) > 1 else None
    third = podium[2] if len(podium) > 2 else None
    margin = (
        Decimal(str(winner.score)) - Decimal(str(runner_up.score))
        if runner_up is not None
        else None
    )
    podium_rows = []
    for entry in podium:
        gap = (
            Decimal(str(winner.score)) - Decimal(str(entry.score))
            if entry.rank > 1
            else None
        )
        podium_rows.append({
            "entry": entry,
            "monogram": player_monogram(entry.player.name),
            "gap": gap,
        })
    return {
        "position": position,
        "position_slug": SLUG_BY_POSITION[position],
        "role_singular": ROLE_SINGULARS[position],
        "role_plural": ROLE_PLURALS[position],
        "entry": winner,
        "runner_up": runner_up,
        "third": third,
        "podium": podium_rows,
        "margin": margin,
        "monogram": player_monogram(winner.player.name),
        "proof_metrics": format_proof_metrics(winner, limit=3),
        "opponent_elo": (winner.context_summary or {}).get("average_opponent_elo"),
        "trophies": extract_trophies(winner),
    }


def completed_award_editions() -> list[dict]:
    """Return all completed Merit award editions, newest first."""
    pairs = _completed_season_snapshots()
    if not pairs:
        return []
    snap_ids = [snap.pk for _, snap in pairs]
    entries = (
        RankingEntry.objects.filter(snapshot_id__in=snap_ids, rank__lte=3)
        .exclude(player__provider_id="0")
        .select_related("player", "team")
        .order_by("snapshot_id", "position", "rank")
    )
    grouped: dict[tuple[int, str], list[RankingEntry]] = defaultdict(list)
    for entry in entries:
        grouped[(entry.snapshot_id, entry.position)].append(entry)

    editions = []
    for season, snapshot in pairs:
        winners = []
        winners_by_position = {}
        for pos in POSITION_ORDER:
            podium = grouped.get((snapshot.pk, pos), [])
            if not podium or podium[0].rank != 1:
                continue
            laureate = _build_laureate(pos, podium)
            winners.append(laureate)
            winners_by_position[pos] = laureate
        if not winners:
            continue
        coverage = snapshot.coverage_summary or {}
        editions.append({
            "year": award_year_for_season(season),
            "season": season,
            "snapshot": snapshot,
            "formula_version": snapshot.formula.version,
            "incomplete": bool(coverage.get("incomplete")),
            "coverage_percent": coverage.get("percent"),
            "winners": winners,
            "winners_by_position": winners_by_position,
        })
    return editions


def latest_completed_edition() -> dict | None:
    """Return the most recent completed Merit edition, or None if unavailable."""
    editions = completed_award_editions()
    return editions[0] if editions else None


def edition_by_year(year: int) -> tuple[dict | None, list[dict]]:
    """Find the completed edition matching `year` and return it with all editions."""
    editions = completed_award_editions()
    match = next((item for item in editions if item["year"] == year), None)
    return match, editions


def edition_by_season_slug(slug: str) -> dict | None:
    """Find a completed edition matching a season slug (e.g. '2024-25')."""
    return next(
        (item for item in completed_award_editions() if item["season"].slug == slug),
        None,
    )


def dynasty_winners(editions: list[dict], position: str | None = None) -> list[dict]:
    """Aggregate players who won 2 or more finalized Merit awards."""
    buckets: dict[int, dict] = {}
    for edition in editions:
        candidates = (
            [edition["winners_by_position"][position]]
            if position and position in edition["winners_by_position"]
            else ([] if position else edition["winners"])
        )
        for laureate in candidates:
            entry = laureate["entry"]
            pid = entry.player_id
            score = Decimal(str(entry.score))
            if pid not in buckets:
                buckets[pid] = {
                    "player": entry.player,
                    "monogram": laureate["monogram"],
                    "years": [],
                    "roles": [],
                    "latest_year": edition["year"],
                    "latest_team": entry.team,
                    "latest_season": edition["season"],
                    "best_score": score,
                }
            bucket = buckets[pid]
            bucket["years"].append(edition["year"])
            if laureate["role_singular"] not in bucket["roles"]:
                bucket["roles"].append(laureate["role_singular"])
            if edition["year"] >= bucket["latest_year"]:
                bucket["latest_year"] = edition["year"]
                bucket["latest_team"] = entry.team
                bucket["latest_season"] = edition["season"]
            if score > bucket["best_score"]:
                bucket["best_score"] = score

    dynasties = []
    for bucket in buckets.values():
        count = len(bucket["years"])
        if count < 2:
            continue
        years_asc = sorted(bucket["years"])
        dynasties.append({
            "player": bucket["player"],
            "monogram": bucket["monogram"],
            "count": count,
            "years": years_asc,
            "years_display": ", ".join(str(y) for y in years_asc),
            "roles": bucket["roles"],
            "roles_display": " / ".join(bucket["roles"]),
            "latest_team": bucket["latest_team"],
            "latest_season": bucket["latest_season"],
            "best_score": bucket["best_score"],
        })
    dynasties.sort(
        key=lambda item: (
            -item["count"],
            -max(item["years"]),
            -item["best_score"],
            item["player"].name,
        )
    )
    return dynasties


def format_year_span(years: list[int]) -> str:
    """Format a non-empty list of years as 'YYYY' or 'MIN–MAX'."""
    if not years:
        return ""
    low, high = min(years), max(years)
    return str(low) if low == high else f"{low}–{high}"


def position_honour_roll(position_slug: str) -> dict | None:
    """Build the all-time honour roll for a valid position slug."""
    position = POSITION_SLUGS.get(position_slug)
    if not position:
        return None
    editions = completed_award_editions()
    rows = []
    for edition in editions:
        laureate = edition["winners_by_position"].get(position)
        if not laureate:
            continue
        rows.append({
            "year": edition["year"],
            "season": edition["season"],
            "snapshot": edition["snapshot"],
            "formula_version": edition["formula_version"],
            "laureate": laureate,
            "incomplete": edition["incomplete"],
            "coverage_percent": edition["coverage_percent"],
        })
    years = [row["year"] for row in rows]
    return {
        "position": position,
        "position_slug": position_slug,
        "role_singular": ROLE_SINGULARS[position],
        "role_plural": ROLE_PLURALS[position],
        "rows": rows,
        "reigning": rows[0] if rows else None,
        "dynasties": dynasty_winners(editions, position=position),
        "year_span": format_year_span(years),
    }


def player_merit_awards(player) -> list[dict]:
    """Return strictly verified completed Merit wins for a single player."""
    if not player or getattr(player, "provider_id", None) == "0":
        return []
    pairs = _completed_season_snapshots()
    if not pairs:
        return []
    snap_ids = [snap.pk for _, snap in pairs]
    entries = (
        RankingEntry.objects.filter(
            player=player,
            rank=1,
            snapshot_id__in=snap_ids,
        )
        .select_related("snapshot__season")
        .order_by("-snapshot__season__starts_on")
    )
    awards = []
    for entry in entries:
        if entry.position not in SLUG_BY_POSITION:
            continue
        season = entry.snapshot.season
        awards.append({
            "year": award_year_for_season(season),
            "season": season,
            "position": entry.position,
            "position_slug": SLUG_BY_POSITION[entry.position],
            "role_singular": ROLE_SINGULARS[entry.position],
            "score": entry.score,
        })
    return awards
