# Players without verified profile positions (31 December 2026)

Production checked: 31 December 2026 (active formula v4.0, `consensus_profile_with_reviewed_fallback`).

This supplement resolves the 14 remaining real `api_football` player records lacking a verified profile position across `2015/16`, `2023/24`, `2024/25`, and `2025/26`. The earlier review file `docs/unknown_profile_positions.md` remains frozen and unmodified.

Accepted positions: **Goalkeeper**, **Defender**, **Midfielder**, **Attacker**.

## Important identity warnings

- **Do not assign a position to API ID `0` (`Jose Marroquín`).** It remains an invalid multi-player placeholder spanning unrelated clubs and national teams across `2018/19`–`2025/26` (55 appearances, 2,286 minutes) and stays excluded from award categories (`invalid_provider_player_id`).
- **Eight `profile_not_found` rows correspond to existing canonical `api_football` records** that already have verified profile positions (noted in the Problem column). Because all 8 old records already carry historical `PlayerSeasonScore` rows (and `546798` also carries `RankingEntry` rows), `link_identity()` blocks alias merging without a separate history-aware repair. They are resolved here via `ReviewedPlayerPosition` fallback without modifying historical identities.
- **Judgment calls:**
  - `546798` (Miguel Sierra): assigned **Midfielder** to match canonical profiles (`api_football:438263` and `bzzoiro:77411`).
  - `91251` (Alejandro Domínguez): assigned **Midfielder** to match his attacking midfielder / playmaker role at Olympiakos (all 3 UCL appearances listed as `MID`).

## Reviewed position corrections

| API ID | Player | Teams in this season | Minutes | Problem | Correct position |
| --- | --- | --- | ---: | --- | --- |
| 2101 | Reginal Goreux | Haiti | 180 | Profile position unavailable | Defender |
| 29433 | Peter Odemwingie | Stoke City | 101 | Profile position unavailable | Attacker |
| 70569 | Nelson Valdez | Paraguay | 17 | Profile position unavailable | Attacker |
| 90712 | Ivica Olić | Hamburger SV | 168 | Profile position unavailable | Attacker |
| 91251 | Alejandro Domínguez | Olympiakos Piraeus | 97 | Profile position unavailable | Midfielder |
| 354861 | Joseph N'Duquidi | Metz | 758 | Profile not found (canonical ID 327548) | Midfielder |
| 394294 | Tyreece Campbell | Jamaica | 0 | Profile not found | Attacker |
| 535086 | Luka Duric | 1899 Hoffenheim | 9 | Profile not found (canonical ID 279913) | Midfielder |
| 546703 | Triston Rowe | Aston Villa | 0 | Profile not found (canonical ID 360269) | Defender |
| 546798 | Miguel Sierra | Sevilla | 63 | Profile not found (canonical ID 438263) | Midfielder |
| 546872 | Alex Costa | Sevilla | 0 | Profile not found (canonical ID 437594) | Attacker |
| 551365 | Pablo López Gómez | Valencia | 0 | Profile not found (canonical ID 406046) | Attacker |
| 551461 | Ruben Montero | Alaves | 0 | Profile not found (canonical ID 439032) | Goalkeeper |
| 561057 | Rafa Fernandez | Osasuna | 0 | Profile not found (canonical ID 400901) | Goalkeeper |
