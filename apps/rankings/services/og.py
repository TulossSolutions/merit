"""Pillow renderer for cached 1200x630 Museum-Light Prestige OG posters.

Strictly offline: renders exclusively from local DB snapshot data, static
brand geometry, and local TTF fonts. Never fetches external image URLs.
"""
from io import BytesIO
from pathlib import Path

from django.conf import settings
from PIL import Image, ImageDraw, ImageFont

WIDTH = 1200
HEIGHT = 630

IVORY = "#FAF8F3"
WHITE = "#FFFFFF"
INK = "#111318"
PILLAR_DARK = "#202224"
MUTED = "#6B7280"
LINE = "#E5E7EB"
GOLD = "#C6A252"
GOLD_SOFT = "#F5EFE0"
GOLD_LINE = "#E4D4AD"
GHOST_GOLD = "#EFE9DA"

FONT_CANDIDATES = {
    True: (
        "static/fonts/Inter-Bold.ttf",
        "static/fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
    ),
    False: (
        "static/fonts/Inter-Regular.ttf",
        "static/fonts/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ),
}


def _load_font(size: int, *, bold: bool = False):
    base_dir = Path(settings.BASE_DIR)
    for candidate in FONT_CANDIDATES[bold]:
        path = Path(candidate)
        if not path.is_absolute():
            path = base_dir / path
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _load_serif_font(size: int):
    for candidate in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        "C:/Windows/Fonts/BOD_R.TTF",
        "C:/Windows/Fonts/georgia.ttf",
    ):
        path = Path(candidate)
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size=size)
            except OSError:
                continue
    return _load_font(size, bold=False)


def _fit_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    value = (text or "").strip()
    if draw.textlength(value, font=font) <= max_width:
        return value
    ellipsis = "…"
    while value and draw.textlength(value + ellipsis, font=font) > max_width:
        value = value[:-1].rstrip()
    return (value + ellipsis) if value else ellipsis


def _draw_merit_crest(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    size: float,
    *,
    dark_color=PILLAR_DARK,
    gold_color=GOLD,
):
    """Draw the Merit pediment-shield emblem scaled to a square of `size` px."""
    def pt(nx: float, ny: float):
        return (x + nx * size, y + ny * size)

    # Upper pediment bar & lower architrave bar
    draw.polygon([pt(0.06, 0.06), pt(0.94, 0.06), pt(0.91, 0.15), pt(0.09, 0.15)], fill=dark_color)
    draw.polygon([pt(0.13, 0.21), pt(0.87, 0.21), pt(0.85, 0.29), pt(0.15, 0.29)], fill=dark_color)
    # 5 fluted columns descending into a pointed V-shield base
    draw.polygon([pt(0.18, 0.36), pt(0.275, 0.36), pt(0.275, 0.816), pt(0.18, 0.76)], fill=dark_color)
    draw.polygon([pt(0.316, 0.36), pt(0.411, 0.36), pt(0.411, 0.897), pt(0.316, 0.841)], fill=gold_color)
    draw.polygon(
        [pt(0.4525, 0.36), pt(0.5475, 0.36), pt(0.5475, 0.922), pt(0.50, 0.95), pt(0.4525, 0.922)],
        fill=gold_color,
    )
    draw.polygon([pt(0.589, 0.36), pt(0.684, 0.36), pt(0.684, 0.841), pt(0.589, 0.897)], fill=gold_color)
    draw.polygon([pt(0.725, 0.36), pt(0.82, 0.36), pt(0.82, 0.76), pt(0.725, 0.816)], fill=dark_color)


def _new_canvas() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    image = Image.new("RGB", (WIDTH, HEIGHT), IVORY)
    draw = ImageDraw.Draw(image)
    # Crisp outer prestige border
    draw.rectangle([(18, 18), (WIDTH - 19, HEIGHT - 19)], outline=GOLD_LINE, width=2)
    draw.rectangle([(18, 18), (WIDTH - 19, 24)], fill=GOLD)
    return image, draw


def _draw_footer(draw: ImageDraw.ImageDraw):
    y_line = HEIGHT - 78
    draw.line([(56, y_line), (WIDTH - 56, y_line)], fill=GOLD_LINE, width=1)
    _draw_merit_crest(draw, 56, y_line + 15, 28)
    brand_font = _load_font(20, bold=True)
    tagline_font = _load_font(15, bold=False)
    draw.text((96, y_line + 17), "M E R I T", fill=INK, font=brand_font)
    tagline = "No votes. Just performance."
    tw = draw.textlength(tagline, font=tagline_font)
    draw.text((WIDTH - 56 - tw, y_line + 20), tagline, fill=MUTED, font=tagline_font)


def _to_png_bytes(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def render_empty_og() -> bytes:
    """Render a fallback branded poster when no completed edition exists yet."""
    image, draw = _new_canvas()
    eyebrow_font = _load_font(16, bold=True)
    title_font = _load_font(62, bold=True)
    sub_font = _load_font(24, bold=False)

    _draw_merit_crest(draw, WIDTH / 2 - 42, 130, 84)
    eyebrow = "HALL OF MERIT"
    ew = draw.textlength(eyebrow, font=eyebrow_font)
    draw.text(((WIDTH - ew) / 2, 246), eyebrow, fill=GOLD, font=eyebrow_font)

    title = "Four roles. One standard."
    tw = draw.textlength(title, font=title_font)
    draw.text(((WIDTH - tw) / 2, 286), title, fill=INK, font=title_font)

    sub = "Finalized football performance laureates by position and year."
    sw = draw.textlength(sub, font=sub_font)
    draw.text(((WIDTH - sw) / 2, 376), sub, fill=MUTED, font=sub_font)

    _draw_footer(draw)
    return _to_png_bytes(image)


def render_edition_og(edition: dict) -> bytes:
    """Render a 1200x630 Museum-Light Prestige poster for one completed edition."""
    image, draw = _new_canvas()
    year = edition["year"]
    season_name = edition["season"].name
    formula_version = edition.get("formula_version", "")

    # Monumental ghosted year watermark aligned cleanly in upper-right header band
    ghost_font = _load_serif_font(168)
    ghost_text = str(year)
    gw = draw.textlength(ghost_text, font=ghost_font)
    draw.text((WIDTH - 56 - gw, 10), ghost_text, fill=GHOST_GOLD, font=ghost_font)

    eyebrow_font = _load_font(15, bold=True)
    title_font = _load_font(48, bold=True)
    sub_font = _load_font(18, bold=False)

    draw.text((56, 52), f"THE {year} MERIT  ·  {season_name} SEASON", fill=GOLD, font=eyebrow_font)
    draw.text((56, 82), "Four roles. Proven on the pitch.", fill=INK, font=title_font)
    subtitle = "Finalized performance laureates. No votes, no panels."
    if formula_version:
        subtitle += f"  ·  Formula v{formula_version}"
    draw.text((56, 146), subtitle, fill=MUTED, font=sub_font)

    winners = edition.get("winners") or []
    card_top = 198
    card_bottom = 524
    margin_x = 56
    gap = 20
    num_cards = max(1, min(4, len(winners)))
    usable_w = WIDTH - margin_x * 2 - gap * (num_cards - 1)
    card_w = usable_w / num_cards

    role_font = _load_font(13, bold=True)
    name_font = _load_font(22, bold=True)
    club_font = _load_font(15, bold=False)
    score_font = _load_font(44, bold=True)
    pill_font = _load_font(13, bold=True)
    stat_font = _load_font(13, bold=False)
    mono_font = _load_font(24, bold=True)

    for idx, laureate in enumerate(winners[:4]):
        left = int(margin_x + idx * (card_w + gap))
        right = int(left + card_w)
        cx = (left + right) / 2
        pad_x = 18
        inner_w = int(card_w - pad_x * 2)

        # Card container with champagne-gold top rule
        draw.rectangle([(left, card_top), (right, card_bottom)], fill=WHITE, outline=GOLD_LINE, width=1)
        draw.rectangle([(left, card_top), (right, card_top + 6)], fill=GOLD)
        _draw_merit_crest(draw, right - 40, card_top + 18, 22, dark_color="#ECE6DA", gold_color="#ECE6DA")

        # Monogram medallion ring
        r = 32
        cy = card_top + 56
        draw.ellipse([(cx - r, cy - r), (cx + r, cy + r)], fill=GOLD_SOFT, outline=GOLD, width=3)
        mono = laureate["monogram"]
        mw = draw.textlength(mono, font=mono_font)
        draw.text((cx - mw / 2, cy - 16), mono, fill=INK, font=mono_font)

        # Role label
        role = laureate["role_singular"].upper()
        rw = draw.textlength(role, font=role_font)
        draw.text((cx - rw / 2, card_top + 102), role, fill=GOLD, font=role_font)

        # Player name
        entry = laureate["entry"]
        name = _fit_text(draw, entry.player.name, name_font, inner_w)
        nw = draw.textlength(name, font=name_font)
        draw.text((cx - nw / 2, card_top + 124), name, fill=INK, font=name_font)

        # Club name
        club_raw = entry.team.name if entry.team else "—"
        club = _fit_text(draw, club_raw, club_font, inner_w)
        cw = draw.textlength(club, font=club_font)
        draw.text((cx - cw / 2, card_top + 154), club, fill=MUTED, font=club_font)

        # Score
        score_text = f"{float(entry.score):.2f}"
        sw = draw.textlength(score_text, font=score_font)
        draw.text((cx - sw / 2, card_top + 190), score_text, fill=INK, font=score_font)

        # Margin pill
        if laureate.get("margin") is not None:
            pill_text = f"+{float(laureate['margin']):.2f} over #2"
            pw = draw.textlength(pill_text, font=pill_font)
            px1 = cx - pw / 2 - 12
            px2 = cx + pw / 2 + 12
            py1 = card_top + 250
            py2 = py1 + 26
            draw.rounded_rectangle([(px1, py1), (px2, py2)], radius=13, fill=GOLD_SOFT, outline=GOLD_LINE, width=1)
            draw.text((cx - pw / 2, py1 + 5), pill_text, fill=INK, font=pill_font)

        # Top defining metric at bottom
        proofs = laureate.get("proof_metrics") or []
        if proofs:
            stat = f"{proofs[0]['label']}: {proofs[0]['formatted']}"
            stat = _fit_text(draw, stat, stat_font, inner_w)
            stw = draw.textlength(stat, font=stat_font)
            draw.line([(left + pad_x, card_bottom - 42), (right - pad_x, card_bottom - 42)], fill=LINE, width=1)
            draw.text((cx - stw / 2, card_bottom - 30), stat, fill=MUTED, font=stat_font)

    _draw_footer(draw)
    return _to_png_bytes(image)


def render_position_og(roll: dict) -> bytes:
    """Render a 1200x630 Museum-Light Prestige poster for a position honour roll."""
    image, draw = _new_canvas()
    role_plural = roll["role_plural"]
    role_singular = roll["role_singular"]
    year_span = roll.get("year_span") or ""
    rows = roll.get("rows") or []

    eyebrow_font = _load_font(15, bold=True)
    title_font = _load_font(50, bold=True)
    sub_font = _load_font(18, bold=False)

    eyebrow = f"MERIT HONOUR ROLL  ·  {year_span}" if year_span else "MERIT HONOUR ROLL"
    draw.text((56, 52), eyebrow, fill=GOLD, font=eyebrow_font)
    draw.text((56, 82), f"Best {role_plural} by Year", fill=INK, font=title_font)
    draw.text(
        (56, 148),
        f"Every finalized Merit {role_singular} winner, ranked strictly on match performance.",
        fill=MUTED,
        font=sub_font,
    )

    reigning = roll.get("reigning")
    if reigning:
        laureate = reigning["laureate"]
        entry = laureate["entry"]
        # Left spotlight card for reigning winner
        lx, ly, rx, ry = 56, 200, 500, 520
        draw.rectangle([(lx, ly), (rx, ry)], fill=WHITE, outline=GOLD_LINE, width=1)
        draw.rectangle([(lx, ly), (rx, ly + 6)], fill=GOLD)
        _draw_merit_crest(draw, rx - 52, ly + 22, 30, dark_color="#ECE6DA", gold_color="#ECE6DA")

        badge_font = _load_font(14, bold=True)
        name_font = _load_font(34, bold=True)
        club_font = _load_font(19, bold=False)
        score_font = _load_font(56, bold=True)
        pill_font = _load_font(14, bold=True)

        draw.text((lx + 30, ly + 30), f"REIGNING {reigning['year']} WINNER", fill=GOLD, font=badge_font)
        draw.text((lx + 30, ly + 66), _fit_text(draw, entry.player.name, name_font, 390), fill=INK, font=name_font)
        club_raw = entry.team.name if entry.team else "—"
        draw.text((lx + 30, ly + 114), _fit_text(draw, club_raw, club_font, 390), fill=MUTED, font=club_font)
        draw.text((lx + 30, ly + 162), f"{float(entry.score):.2f}", fill=INK, font=score_font)
        if laureate.get("margin") is not None:
            pill_text = f"+{float(laureate['margin']):.2f} over #2"
            pw = draw.textlength(pill_text, font=pill_font)
            draw.rounded_rectangle(
                [(lx + 30, ly + 240), (lx + 56 + pw, ly + 270)],
                radius=15,
                fill=GOLD_SOFT,
                outline=GOLD_LINE,
                width=1,
            )
            draw.text((lx + 43, ly + 247), pill_text, fill=INK, font=pill_font)

        # Right chronological list of recent winners
        rx1, rx2 = 532, WIDTH - 56
        row_h = 52
        yr_font = _load_font(17, bold=True)
        r_name_font = _load_font(19, bold=True)
        r_score_font = _load_font(19, bold=True)
        r_club_font = _load_font(15, bold=False)
        list_top = 200
        for idx, row in enumerate(rows[:6]):
            top = list_top + idx * row_h
            bottom = top + row_h - 6
            bg = GOLD_SOFT if idx == 0 else WHITE
            border = GOLD_LINE if idx == 0 else LINE
            draw.rectangle([(rx1, top), (rx2, bottom)], fill=bg, outline=border, width=1)
            item_entry = row["laureate"]["entry"]
            draw.text((rx1 + 18, top + 12), str(row["year"]), fill=GOLD if idx == 0 else MUTED, font=yr_font)
            winner_name = _fit_text(draw, item_entry.player.name, r_name_font, 260)
            draw.text((rx1 + 88, top + 11), winner_name, fill=INK, font=r_name_font)
            if item_entry.team:
                club_str = _fit_text(draw, item_entry.team.name, r_club_font, 150)
                draw.text((rx1 + 362, top + 14), club_str, fill=MUTED, font=r_club_font)
            sc = f"{float(item_entry.score):.2f}"
            sw = draw.textlength(sc, font=r_score_font)
            draw.text((rx2 - 18 - sw, top + 11), sc, fill=INK, font=r_score_font)

    _draw_footer(draw)
    return _to_png_bytes(image)
