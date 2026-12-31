"""Static registry for Merit research essays (zero models, migrations, or CMS)."""

ARTICLES = [
    {
        "slug": "re-awarding-2016-2026-without-votes",
        "title": "Re-awarding 2016–2026 Without Votes: Where Performance Disagrees With the Ballon d'Or",
        "short_title": "Re-awarding 2016–2026 Without Votes",
        "eyebrow": "Archive study · 2016–2026 · v4.0",
        "deck": (
            "Eleven completed seasons under Formula v4.0, four separate positions, zero voting "
            "panels. Where Merit agrees with football's biggest awards, where it breaks sharply "
            "against them — and the new trade-off v4.0 introduces."
        ),
        "description": (
            "Comparing Merit v4.0's deterministic 2016–2026 winners against voted football awards, "
            "including Messi's 4× run, Ronaldo's 2× peak, Oblak's 3× GK streak, and v4.0 trade-offs."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "updated_at": "2026-12-31",
        "updated_display": "31 Dec 2026",
        "reading_time": "7 min read",
        "template": "articles/re_awarding_2016_2026.html",
    },
    {
        "slug": "trophies-by-minutes-not-squad-lists",
        "title": "Trophies by Minutes, Not Squad Lists",
        "short_title": "Trophies by Minutes, Not Squad Lists",
        "eyebrow": "Methodology · Achievements · v4.0",
        "deck": (
            "A backup goalkeeper and a 90-minute ironman do not earn the same Champions League "
            "credit. How Merit v4.0 weights 88 winning campaigns by stage and minutes across 10% "
            "of the final score — and why Nations League was cut from 5 points to 2."
        ),
        "description": (
            "How Merit v4.0 calculates participation-weighted trophy contribution across 88 winning "
            "campaigns and 30,920 records, with 10% weight, 12-point cap, and Nations League re-weighting."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "updated_at": "2026-12-31",
        "updated_display": "31 Dec 2026",
        "reading_time": "6 min read",
        "template": "articles/trophies_by_minutes.html",
    },
    {
        "slug": "underrated-goalkeepers-and-defenders",
        "title": "Goalkeepers and Defenders Under Merit v4.0: From Jan Oblak's 3× Run to Fixing the Raw-Volume Trap",
        "short_title": "Goalkeepers and Defenders Under v4.0",
        "eyebrow": "Archive study · GK & DEF · v4.0",
        "deck": (
            "Comparing v1.6 against v4.0 shows why raw defensive volume over-rewarded busy mid-table "
            "sides — and how team goals conceded, clean sheets, and Bzzoiro goals prevented flipped "
            "every goalkeeper and defender podium."
        ),
        "description": (
            "How Merit v4.0 reshaped 2016–2026 GK and DEF rankings: Jan Oblak's 3× run, Alisson's "
            "84.99 peak, Virgil van Dijk's #69 to #1 jump, Mile Svilar's upset, and shipped PSxG."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "updated_at": "2026-12-31",
        "updated_display": "31 Dec 2026",
        "reading_time": "6 min read",
        "template": "articles/underrated_gk_def.html",
    },
    {
        "slug": "every-way-football-data-apis-lie-to-you",
        "title": "Every Way Football Data APIs Lie to You",
        "short_title": "Every Way Football Data APIs Lie to You",
        "eyebrow": "Engineering · Data integrity · v4.0",
        "deck": (
            "Ghost IDs, duplicate humans, sparse zero-event omissions, more goals than shots, and "
            "whole-league holes. Field notes from normalizing 25,295 fixtures and 870,005 "
            "player-match rows without inventing a single stat."
        ),
        "description": (
            "Engineering postmortem on cleaning 25,295 football fixtures, 870,005 player-match rows, "
            "3,495 aliases, 34 reconstructed fixtures, v3.1 sparse zeros, and v4.0 league gates."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "updated_at": "2026-12-31",
        "updated_display": "31 Dec 2026",
        "reading_time": "8 min read",
        "template": "articles/football_data_apis_lie.html",
    },
    {
        "slug": "the-michael-olise-problem",
        "title": "The Michael Olise Problem: Why Match Formations Break Football Rankings",
        "short_title": "The Michael Olise Problem",
        "eyebrow": "Methodology · Classification · v4.0",
        "deck": (
            "Change one player's position label from Midfielder to Attacker — without touching "
            "a single match stat — and he jumps 15 points from #18 to #3. How Merit grew from "
            "one audited exception to 24 overrides and 2-of-3 position consensus."
        ),
        "description": (
            "Why match formations and static API profiles distort football rankings, told through "
            "Michael Olise, Florian Wirtz, Phil Foden, Luis Díaz, and Merit v4.0's 2-of-3 consensus."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "updated_at": "2026-12-31",
        "updated_display": "31 Dec 2026",
        "reading_time": "6 min read",
        "template": "articles/the_michael_olise_problem.html",
    },
]

ARTICLES_BY_SLUG = {article["slug"]: article for article in ARTICLES}
