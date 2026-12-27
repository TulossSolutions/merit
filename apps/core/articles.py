"""Static registry for Merit research essays (zero models, migrations, or CMS)."""

ARTICLES = [
    {
        "slug": "re-awarding-2016-2026-without-votes",
        "title": "Re-awarding 2016–2026 Without Votes: Where Performance Disagrees With the Ballon d'Or",
        "short_title": "Re-awarding 2016–2026 Without Votes",
        "eyebrow": "Archive study · 2016–2026",
        "deck": (
            "Eleven completed seasons, four separate positions, zero voting panels. "
            "Where Merit agrees with football's biggest awards, where it breaks sharply "
            "against them — and where our own model still looks wrong."
        ),
        "description": (
            "Comparing Merit's deterministic 2016–2026 winners against voted football awards, "
            "including Messi's 6× run, Rodri vs. Vinícius, and Merit's defender blind spots."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "reading_time": "7 min read",
        "template": "articles/re_awarding_2016_2026.html",
    },
    {
        "slug": "trophies-by-minutes-not-squad-lists",
        "title": "Trophies by Minutes, Not Squad Lists",
        "short_title": "Trophies by Minutes, Not Squad Lists",
        "eyebrow": "Methodology · Achievements",
        "deck": (
            "A backup goalkeeper and a 90-minute ironman do not earn the same Champions League "
            "credit. Here is how Merit weights 88 winning campaigns by stage and minutes — and "
            "what it refuses to double-count."
        ),
        "description": (
            "How Merit calculates participation-weighted trophy contribution across 88 winning "
            "campaigns, with real UCL, World Cup, Euro, Copa América, and mid-season transfer receipts."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "reading_time": "6 min read",
        "template": "articles/trophies_by_minutes.html",
    },
    {
        "slug": "underrated-goalkeepers-and-defenders",
        "title": "The Most Underrated Goalkeepers and Defenders of the Last Decade (And What the Numbers Miss)",
        "short_title": "Underrated Goalkeepers and Defenders",
        "eyebrow": "Archive study · GK & DEF",
        "deck": (
            "Voted awards obsess over attackers and trophy parades. Merit's 2016–2026 record "
            "surfaces mid-table shot-stoppers and zero repeat defenders — while exposing exactly "
            "why raw volume stats fall short."
        ),
        "description": (
            "A decade of Merit's goalkeeper and defender winners from Walter Benítez and Michele "
            "Di Gregorio to Mats Hummels, plus why PSxG and possession adjustment still matter."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "reading_time": "6 min read",
        "template": "articles/underrated_gk_def.html",
    },
    {
        "slug": "every-way-football-data-apis-lie-to-you",
        "title": "Every Way Football Data APIs Lie to You",
        "short_title": "Every Way Football Data APIs Lie to You",
        "eyebrow": "Engineering · Data integrity",
        "deck": (
            "Ghost IDs, duplicate humans, more goals than shots, ambiguous penalty shootouts, "
            "and silent archive holes. Field notes from normalizing 25,282 fixtures and 868,671 "
            "player-match rows without inventing a single stat."
        ),
        "description": (
            "Engineering postmortem on cleaning 25,282 football fixtures, 868,671 player-match rows, "
            "3,492 identity aliases, impossible shot ratios, and immutable ranking snapshots."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "reading_time": "7 min read",
        "template": "articles/football_data_apis_lie.html",
    },
    {
        "slug": "the-michael-olise-problem",
        "title": "The Michael Olise Problem: Why Match Formations Break Football Rankings",
        "short_title": "The Michael Olise Problem",
        "eyebrow": "Methodology · Classification",
        "deck": (
            "Change one player's position label from Midfielder to Attacker — without touching "
            "a single match stat — and he jumps 15 points from #18 to #3. Position classification "
            "is the hardest quiet problem in football analytics."
        ),
        "description": (
            "Why match formations and static API profiles distort football rankings, told through "
            "Michael Olise's #18 MID to #3 FWD jump, Florian Wirtz, and Merit's audited v1.6–v2.0 overrides."
        ),
        "published_at": "2026-12-27",
        "published_display": "27 Dec 2026",
        "reading_time": "5 min read",
        "template": "articles/the_michael_olise_problem.html",
    },
]

ARTICLES_BY_SLUG = {article["slug"]: article for article in ARTICLES}
