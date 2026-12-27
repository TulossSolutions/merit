import logging
import random
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import httpx
from django.conf import settings

from .base import (
    ProviderCompetition,
    ProviderFixture,
    ProviderFixtureBundle,
    ProviderMetric,
    ProviderParticipation,
    ProviderPlayer,
    ProviderRequestLimitReached,
    ProviderSeason,
    ProviderTeam,
)

logger = logging.getLogger(__name__)

STATUS_MAP = {
    "notstarted": "SCHEDULED",
    "upcoming": "SCHEDULED",
    "inprogress": "LIVE",
    "live": "LIVE",
    "1st_half": "LIVE",
    "halftime": "LIVE",
    "2nd_half": "LIVE",
    "extra_time": "LIVE",
    "finished": "FINISHED",
    "aet": "FINISHED",
    "penalties": "FINISHED",
    "postponed": "POSTPONED",
    "cancelled": "CANCELLED",
    "canceled": "CANCELLED",
    "abandoned": "CANCELLED",
}

INTERNATIONAL_COUNTRIES = {
    "Africa",
    "Asia",
    "Europe",
    "International",
    "North America",
    "Oceania",
    "South America",
}

RATE_LIMIT_RE = re.compile(r"(?:^|[;,\s])r=([0-9]+)(?:$|[;,\s])")
UCL_LEAGUE_ID = "7"
ASSET_BASE_URL = "https://sports.bzzoiro.com"


def _decimal(value):
    try:
        return Decimal(str(value)) if value is not None and value != "" else None
    except (InvalidOperation, TypeError):
        return None


def _split_season_id(value):
    league_id, season_id = str(value).split(":", 1)
    return league_id, season_id


def _parse_date(value):
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _parse_int(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_ucl_stage(stage, starts_at):
    if not stage:
        return stage
    if stage in ("semifinals", "final") and starts_at.month in (6, 7):
        return f"preliminary-round-{stage}"
    if stage == "playoff-round":
        if starts_at.month in (7, 8):
            return "qualifying-playoff-round"
        if starts_at.month in (1, 2, 3):
            return "knockout-playoff-round"
    return stage


class BzzoiroProvider:
    provider_name = "bzzoiro"

    def __init__(self, client=None):
        if not settings.BZZOIRO_API_KEY:
            raise ValueError("BZZOIRO_API_KEY is required")
        self.base_url = settings.BZZOIRO_BASE_URL.rstrip("/")
        self.client = client or httpx.Client(timeout=20)
        self.quota_remaining = None
        self.quota_reserve = 0
        self.requests_made = 0
        self.request_budget = None
        self.min_request_interval = max(0.0, float(settings.BZZOIRO_REQUEST_INTERVAL_SECONDS))
        self._last_request_at = None

    def configure_request_limits(self, max_requests=None, min_interval=None):
        self.request_budget = max_requests
        if min_interval is None:
            self.min_request_interval = max(0.0, float(settings.BZZOIRO_REQUEST_INTERVAL_SECONDS))
        else:
            self.min_request_interval = max(0.0, float(min_interval))

    def _before_request(self):
        if self.quota_remaining is not None and self.quota_remaining <= self.quota_reserve:
            raise ProviderRequestLimitReached("Bzzoiro daily reserve reached")
        if self.request_budget is not None and self.requests_made >= self.request_budget:
            raise ProviderRequestLimitReached("Configured Bzzoiro request budget reached")
        if self._last_request_at is not None and self.min_request_interval:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self.min_request_interval:
                time.sleep(self.min_request_interval - elapsed)
        self._last_request_at = time.monotonic()
        self.requests_made += 1

    def _update_quota(self, headers):
        raw = headers.get("RateLimit") or headers.get("ratelimit") or ""
        match = RATE_LIMIT_RE.search(str(raw))
        if match:
            self.quota_remaining = int(match.group(1))
            logger.info("bzzoiro_quota remaining=%s", self.quota_remaining)

    def _request(self, path, params=None):
        if self.quota_remaining == 0:
            raise ProviderRequestLimitReached("Bzzoiro daily request quota exhausted; resume on the next scheduled run")
        url = f"{self.base_url}/{path.lstrip('/')}"
        for attempt in range(4):
            try:
                self._before_request()
                response = self.client.get(
                    url,
                    params=params or {},
                    headers={"Authorization": f"Token {settings.BZZOIRO_API_KEY}"},
                )
                self._update_quota(response.headers or {})
                if response.status_code == 429 or 500 <= response.status_code < 600:
                    if attempt == 3:
                        response.raise_for_status()
                    delay = float(response.headers.get("Retry-After", 0) or 0) or (2 ** attempt + random.random())
                    logger.warning("provider_retry path=%s status=%s attempt=%s", path, response.status_code, attempt + 1)
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                return response.json()
            except httpx.TransportError:
                if attempt == 3:
                    raise
                logger.warning("provider_retry path=%s transport_error attempt=%s", path, attempt + 1)
                time.sleep(2 ** attempt + random.random())
        raise RuntimeError("Provider retry loop exhausted")

    def _all(self, path, params=None, page_size=200):
        base_params = dict(params or {})
        offset = int(base_params.pop("offset", 0) or 0)
        limit = int(base_params.pop("limit", page_size) or page_size)
        rows = []
        while True:
            payload = self._request(path, {**base_params, "limit": limit, "offset": offset})
            results = payload.get("results") or []
            rows.extend(results)
            total = payload.get("count")
            has_next = payload.get("next") is not None
            if not results or not has_next:
                break
            offset += len(results)
            if total is not None and offset >= int(total):
                break
        return rows

    def list_competitions(self):
        output = []
        for row in self._all("leagues/", {"include_inactive": "true", "is_women": "false"}):
            comp_id = row.get("id")
            if comp_id is None:
                continue
            cid = str(comp_id)
            name = row.get("name") or cid
            country = row.get("country") or ""
            country_code = None
            raw_code = row.get("country_code")
            if isinstance(raw_code, str) and 2 <= len(raw_code.strip()) <= 3 and raw_code.strip().isalpha():
                country_code = raw_code.strip().upper()
            elif isinstance(country, str) and 2 <= len(country.strip()) <= 3 and country.strip().isupper():
                country_code = country.strip()
            name_lower = name.lower()
            if cid == UCL_LEAGUE_ID or name_lower == "champions league":
                kind = "UCL"
            elif country in INTERNATIONAL_COUNTRIES or any(
                token in name_lower for token in ("cup", "pokal", "coppa", "coupe", "copa", "trophy", "shield", "qualif")
            ):
                kind = "CUP"
            else:
                kind = "DOMESTIC_LEAGUE"
            output.append(ProviderCompetition(cid, name, country_code, kind))
        return output

    def list_seasons(self, competition_id):
        payload = self._request(f"leagues/{competition_id}/seasons/")
        output = []
        for season in payload.get("seasons") or []:
            start = _parse_date(season.get("start_date"))
            end = _parse_date(season.get("end_date"))
            if not start or not end:
                continue
            year = _parse_int(season.get("year")) or start.year
            if start.month >= 6 and end.year == start.year + 1:
                name = f"{year}/{str(year + 1)[-2:]}"
            else:
                name = season.get("name") or str(year)
            output.append(ProviderSeason(f"{competition_id}:{season['id']}", name, start, end))
        return output

    def list_teams(self, provider_season_id):
        league_id, season_id = _split_season_id(provider_season_id)
        teams = {}
        for row in self._all("events/", {"league_id": league_id, "season_id": season_id}):
            if row.get("replaced_by"):
                continue
            for id_key, name_key in (("home_team_id", "home_team"), ("away_team_id", "away_team")):
                team_id = row.get(id_key)
                if team_id is None:
                    continue
                tid = str(team_id)
                if tid not in teams:
                    teams[tid] = ProviderTeam(
                        tid,
                        row.get(name_key) or tid,
                        logo_url=f"{ASSET_BASE_URL}/img/team/{tid}/",
                    )
        return list(teams.values())

    def list_players(self, team_id, provider_season_id):
        payload = self._request(f"teams/{team_id}/squad/")
        output = []
        for row in payload.get("players") or []:
            pid = row.get("id")
            if pid is None:
                continue
            pid_str = str(pid)
            output.append(
                ProviderPlayer(
                    pid_str,
                    row.get("name") or pid_str,
                    row.get("position") or None,
                    detailed_position=row.get("specific_position") or None,
                    nationality_code=None,
                    common_name=row.get("short_name") or None,
                    birth_date=_parse_date(row.get("date_of_birth")),
                    image_url=f"{ASSET_BASE_URL}/img/player/{pid_str}/",
                    height_cm=_parse_int(row.get("height_cm")),
                )
            )
        return output

    def get_player_profile(self, player_id):
        pid = _parse_int(player_id)
        if pid is None or pid < 1:
            raise ValueError("Player ID must be a positive integer")
        payload = self._request(f"players/{pid}/")
        if not isinstance(payload, dict) or not isinstance(payload.get("id"), int) or payload["id"] < 1:
            raise ValueError("Invalid Bzzoiro player-profile identity")
        position = payload.get("position")
        if position is not None and (not isinstance(position, str) or len(position) > 100):
            raise ValueError("Invalid Bzzoiro player-profile position")
        return payload

    def list_fixtures(self, provider_season_id, start, end):
        league_id, season_id = _split_season_id(provider_season_id)
        rows = self._all(
            "events/",
            {
                "league_id": league_id,
                "season_id": season_id,
                "date_from": start.isoformat(),
                "date_to": end.isoformat(),
            },
        )
        return [
            self._normalize_fixture_meta(row, provider_season_id)
            for row in rows
            if not row.get("replaced_by")
        ]

    def get_fixture_details(self, fixture):
        if isinstance(fixture, ProviderFixture) and fixture.raw_payload:
            event_data = fixture.raw_payload
            fixture_id = fixture.id
        else:
            fixture_id = fixture.id if isinstance(fixture, ProviderFixture) else str(fixture)
            event_data = self._request(f"events/{fixture_id}/")
        player_stats = self._request(f"events/{fixture_id}/player-stats/")
        lineups = self._request(f"events/{fixture_id}/lineups/")
        payload = {"event": event_data, "player_stats": player_stats, "lineups": lineups}
        return self.normalize_fixture(payload)

    def _normalize_fixture_meta(self, data, provider_season_id=None):
        raw_status = str(data.get("status") or "notstarted").strip().lower()
        starts_at = datetime.fromisoformat(str(data["event_date"]).replace("Z", "+00:00")).astimezone(timezone.utc)
        league_id = str(data.get("league_id") or "")
        season_id = provider_season_id or f"{league_id}:{data.get('season_id')}"
        raw_stage = (data.get("stage") or "").strip().lower()
        if league_id == UCL_LEAGUE_ID:
            raw_stage = _normalize_ucl_stage(raw_stage, starts_at)
        stage_name = raw_stage or data.get("stage_name") or data.get("round_label") or None
        round_name = data.get("round_label") or data.get("round_name") or stage_name
        has_extra_time = raw_status == "aet" or data.get("extra_time_score") is not None
        has_penalties = data.get("penalty_shootout") is not None or raw_status == "penalties"
        if has_extra_time:
            available_minutes = 120
        elif raw_status == "finished" and not has_penalties:
            available_minutes = 90
        else:
            available_minutes = None
        home_id = str(data["home_team_id"])
        away_id = str(data["away_team_id"])
        return ProviderFixture(
            str(data["id"]),
            season_id,
            ProviderTeam(home_id, data.get("home_team") or home_id, logo_url=f"{ASSET_BASE_URL}/img/team/{home_id}/"),
            ProviderTeam(away_id, data.get("away_team") or away_id, logo_url=f"{ASSET_BASE_URL}/img/team/{away_id}/"),
            starts_at,
            STATUS_MAP.get(raw_status, "SCHEDULED"),
            data.get("home_score"),
            data.get("away_score"),
            stage_name,
            round_name,
            data,
            available_minutes=available_minutes,
            neutral_venue=bool(data.get("is_neutral_ground")),
        )

    @staticmethod
    def _lineup_lookup(lineups_payload):
        lookup = {}
        lineups = (lineups_payload or {}).get("lineups") if isinstance(lineups_payload, dict) else None
        if not isinstance(lineups, dict):
            return lookup
        for side_key in ("home", "away"):
            side = lineups.get(side_key) or {}
            for group_key, started in (("players", True), ("substitutes", False)):
                for player in side.get(group_key) or []:
                    pid = player.get("id")
                    if pid is None:
                        continue
                    lookup[str(pid)] = {
                        "name": player.get("name"),
                        "short_name": player.get("short_name"),
                        "position": player.get("position"),
                        "started": started,
                    }
        return lookup

    def normalize_fixture(self, payload):
        event_data = payload["event"]
        fixture = self._normalize_fixture_meta(event_data)
        team_ids = {fixture.home_team.id, fixture.away_team.id}
        lineup_map = self._lineup_lookup(payload.get("lineups"))
        max_minutes = fixture.available_minutes if fixture.available_minutes is not None else 120
        raw_rows = (payload.get("player_stats") or {}).get("player_stats") or []
        played_rows = [row for row in raw_rows if int(row.get("minutes_played") or 0) > 0]
        match_flags = {
            "xg": any(row.get("expected_goals") is not None for row in played_rows),
            "xa": any(row.get("expected_assists") is not None for row in played_rows),
            "gp": any(row.get("goals_prevented") is not None for row in played_rows),
            "tp": any(row.get("total_progression") is not None for row in played_rows),
        }
        participations = []
        for row in raw_rows:
            team_id = str(row.get("team_id"))
            if team_id not in team_ids:
                continue
            raw_minutes = int(row.get("minutes_played") or 0)
            if raw_minutes <= 0:
                continue
            pid = str(row["player_id"])
            meta = lineup_map.get(pid) or {}
            position = meta.get("position") or None
            player = ProviderPlayer(
                pid,
                meta.get("name") or f"Player {pid}",
                position,
                common_name=meta.get("short_name") or None,
                image_url=f"{ASSET_BASE_URL}/img/player/{pid}/",
            )
            opponent_id = next(value for value in team_ids if value != team_id)
            minutes = min(raw_minutes, max_minutes)
            participations.append(
                ProviderParticipation(
                    player,
                    team_id,
                    opponent_id,
                    position,
                    bool(meta.get("started", False)),
                    minutes,
                    tuple(self._metrics(row, match_flags=match_flags)),
                )
            )
        return ProviderFixtureBundle(fixture, tuple(participations), payload)

    def _metrics(self, stats, match_flags=None):
        def _rate_metric(key, value, numerator, denominator):
            if value is None:
                return None
            if numerator is not None and denominator is not None and (numerator < 0 or denominator <= 0 or numerator > denominator):
                numerator = denominator = None
            return ProviderMetric(key, value, numerator, denominator, True)

        direct_fields = (
            ("goals", "goals"),
            ("assists", "goal_assist"),
            ("shots_on_target", "shots_on_target"),
            ("key_passes", "key_pass"),
            ("accurate_passes", "accurate_pass"),
            ("tackles", "total_tackle"),
            ("interceptions", "interception"),
            ("dribble_attempts", "total_contest"),
            ("successful_dribbles", "won_contest"),
            ("clearances", "total_clearance"),
            ("recoveries", "ball_recovery"),
            ("accurate_long_passes", "accurate_long_balls"),
            ("errors_leading_to_goal", "error_lead_to_a_goal"),
            ("goals_conceded", "goals_conceded"),
            ("penalties_saved", "penalty_save"),
        )
        values = {target: _decimal(stats.get(source)) for target, source in direct_fields}
        metrics = [ProviderMetric(key, value, None, None, True) for key, value in values.items() if value is not None]

        total_shots = _decimal(stats.get("total_shots"))
        shot_metric = _rate_metric("shots", total_shots, values.get("goals"), total_shots)
        if shot_metric:
            metrics.append(shot_metric)

        total_pass = _decimal(stats.get("total_pass"))
        pass_metric = _rate_metric("passes", total_pass, values.get("accurate_passes"), total_pass)
        if pass_metric:
            metrics.append(pass_metric)

        total_long = _decimal(stats.get("total_long_balls"))
        long_metric = _rate_metric("long_passes", total_long, values.get("accurate_long_passes"), total_long)
        if long_metric:
            metrics.append(long_metric)

        duel_won = _decimal(stats.get("duel_won"))
        duel_lost = _decimal(stats.get("duel_lost"))
        if duel_won is not None and duel_lost is not None:
            duels_total = duel_won + duel_lost
            duel_metric = _rate_metric("duels", duels_total, duel_won, duels_total)
            if duel_metric:
                metrics.append(duel_metric)
            metrics.append(ProviderMetric("duels_won", duel_won, None, None, True))

        aerial_won = _decimal(stats.get("aerial_won"))
        aerial_lost = _decimal(stats.get("aerial_lost"))
        if aerial_won is not None and aerial_lost is not None:
            aerial_total = aerial_won + aerial_lost
            aerial_metric = _rate_metric("aerial_duels", aerial_total, aerial_won, aerial_total)
            if aerial_metric:
                metrics.append(aerial_metric)

        saves = _decimal(stats.get("saves"))
        conceded = values.get("goals_conceded")
        if saves is not None:
            denominator = saves + conceded if conceded is not None else None
            save_metric = _rate_metric("saves", saves, saves, denominator)
            if save_metric:
                metrics.append(save_metric)

        # v3.0 enrichment metrics (signed / xG / progression / GK / defensive / discipline)
        xg_tracked = (match_flags is None and stats.get("expected_goals") is not None) or (
            match_flags is not None and match_flags.get("xg")
        )
        if xg_tracked:
            xg = _decimal(stats.get("expected_goals"))
            if xg is None and match_flags is not None and match_flags.get("xg"):
                xg = Decimal("0")
            if xg is not None:
                metrics.append(ProviderMetric("expected_goals", xg, None, None, True))
                if values.get("goals") is not None:
                    metrics.append(ProviderMetric("goals_minus_xg", values["goals"] - xg, None, None, True))

        xa_tracked = (match_flags is None and stats.get("expected_assists") is not None) or (
            match_flags is not None and match_flags.get("xa")
        )
        if xa_tracked:
            xa = _decimal(stats.get("expected_assists"))
            if xa is None and match_flags is not None and match_flags.get("xa"):
                xa = Decimal("0")
            if xa is not None:
                metrics.append(ProviderMetric("expected_assists", xa, None, None, True))

        if (match_flags is None or match_flags.get("gp")) and stats.get("goals_prevented") is not None:
            gp = _decimal(stats.get("goals_prevented"))
            if gp is not None:
                metrics.append(ProviderMetric("goals_prevented", gp, None, None, True))

        if (match_flags is None or match_flags.get("tp")) and stats.get("total_progression") is not None:
            tp = _decimal(stats.get("total_progression"))
            if tp is not None:
                metrics.append(ProviderMetric("total_progression", tp, None, None, True))

        if stats.get("penalty_faced") is not None:
            pfaced = _decimal(stats.get("penalty_faced"))
            psaved = _decimal(stats.get("penalty_save")) or Decimal("0")
            if pfaced is not None and pfaced >= 0:
                numerator = min(psaved, pfaced) if pfaced > 0 else Decimal("0")
                metrics.append(ProviderMetric("penalty_saves", psaved, numerator, pfaced, True))

        if stats.get("won_tackle") is not None:
            tackles_won = _decimal(stats.get("won_tackle"))
            if tackles_won is not None:
                metrics.append(ProviderMetric("tackles_won", tackles_won, None, None, True))

        if stats.get("outfielder_block") is not None:
            blocks = _decimal(stats.get("outfielder_block"))
            if blocks is not None:
                metrics.append(ProviderMetric("blocks", blocks, None, None, True))

        if stats.get("challenge_lost") is not None:
            challenges_lost = _decimal(stats.get("challenge_lost"))
            if challenges_lost is not None:
                metrics.append(ProviderMetric("challenges_lost", challenges_lost, None, None, True))

        if stats.get("yellow_card") is not None or stats.get("red_card") is not None:
            yc = _decimal(stats.get("yellow_card")) or Decimal("0")
            rc = _decimal(stats.get("red_card")) or Decimal("0")
            metrics.append(ProviderMetric("card_points", yc + Decimal("3") * rc, None, None, True))

        return metrics
