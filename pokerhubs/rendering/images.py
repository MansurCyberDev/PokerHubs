"""Table and hand images (Pillow). CPU-bound: call through ``asyncio.to_thread``.

Card faces come from the existing ``Cards Design`` assets. Decoded and scaled
card images are cached, so a table render only composites pre-scaled sprites.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..core.cards import Card
from ..skins import CARD_SKINS, DEFAULT_CARD_SKIN, table_skin_info

ASSETS = Path(__file__).resolve().parents[2] / "Cards Design"
_SUIT_FILE = {"♠": "spade", "♥": "heart", "♦": "diamond", "♣": "club"}
_RESAMPLE = Image.Resampling.LANCZOS
WIDTH, HEIGHT = 1600, 900


def _hex(color: str) -> tuple[int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def card_path(card: Card, skin: str) -> Path:
    folder = CARD_SKINS.get(skin, CARD_SKINS[DEFAULT_CARD_SKIN])["folder"]
    return ASSETS / folder / f"{card.rank}_{_SUIT_FILE[card.suit]}.png"


def back_path() -> Path:
    return ASSETS / "Backs" / "back03.png"


@lru_cache(maxsize=512)
def _sprite(path: str, height: int) -> Image.Image:
    p = Path(path)
    if not p.exists():
        img = Image.new("RGBA", (int(height * 0.7), height), (240, 240, 240, 255))
        ImageDraw.Draw(img).rectangle((0, 0, img.width - 1, img.height - 1), outline=(60, 60, 60, 255), width=3)
        return img
    with Image.open(p) as raw:
        img = raw.convert("RGBA")
    scale = height / img.height
    return img.resize((max(1, int(img.width * scale)), height), _RESAMPLE)


def _card_sprite(card: Card | None, skin: str, height: int) -> Image.Image:
    return _sprite(str(card_path(card, skin) if card else back_path()), height)


@lru_cache(maxsize=16)
def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/Library/Fonts/Arial.ttf",
    ):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


@lru_cache(maxsize=16)
def _felt(table_skin: str) -> Image.Image:
    info = table_skin_info(table_skin)
    base = _hex(info["color"])
    rails = {
        "gold": ((139, 69, 19), (184, 134, 11)),
        "platinum": ((64, 64, 64), (192, 192, 192)),
        "rustic": ((101, 67, 33), (139, 90, 43)),
        "metal": ((40, 40, 40), (80, 80, 80)),
        "neon": ((20, 20, 60), (90, 60, 200)),
    }
    outer, rail = rails.get(info.get("border_style", "wood"), ((24, 22, 23), (53, 49, 50)))
    canvas = Image.new("RGBA", (WIDTH, HEIGHT), (33, 35, 38, 255))
    draw = ImageDraw.Draw(canvas)
    dark = tuple(max(0, c - 20) for c in base)
    draw.rounded_rectangle((95, 70, WIDTH - 95, HEIGHT - 70), radius=230, fill=outer + (255,))
    draw.rounded_rectangle((112, 86, WIDTH - 112, HEIGHT - 86), radius=215, fill=rail + (255,))
    draw.rounded_rectangle((152, 126, WIDTH - 152, HEIGHT - 126), radius=185, fill=dark + (255,))
    draw.rounded_rectangle((170, 144, WIDTH - 170, HEIGHT - 144), radius=170, fill=base + (255,))
    font = _font(56)
    text = "PokerHubs"
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((WIDTH - (box[2] - box[0])) // 2, int(HEIGHT * 0.62)), text, font=font, fill=(255, 255, 255, 40))
    return canvas


def _seat_points(count: int) -> list[tuple[int, int]]:
    w, h = WIDTH, HEIGHT
    layouts = {
        2: [(0.50, 0.78), (0.50, 0.18)],
        3: [(0.50, 0.78), (0.27, 0.20), (0.73, 0.20)],
        4: [(0.50, 0.78), (0.17, 0.48), (0.50, 0.18), (0.83, 0.48)],
        5: [(0.50, 0.78), (0.22, 0.65), (0.26, 0.22), (0.74, 0.22), (0.78, 0.65)],
        6: [(0.50, 0.78), (0.17, 0.63), (0.22, 0.24), (0.50, 0.16), (0.78, 0.24), (0.83, 0.63)],
        7: [(0.50, 0.78), (0.15, 0.67), (0.14, 0.42), (0.30, 0.20), (0.70, 0.20), (0.86, 0.42), (0.85, 0.67)],
        8: [(0.50, 0.78), (0.18, 0.70), (0.13, 0.49), (0.21, 0.23), (0.50, 0.16), (0.79, 0.23), (0.87, 0.49), (0.82, 0.70)],
        9: [(0.50, 0.78), (0.23, 0.74), (0.13, 0.56), (0.14, 0.31), (0.33, 0.18), (0.67, 0.18), (0.86, 0.31), (0.87, 0.56), (0.77, 0.74)],
    }
    return [(int(w * x), int(h * y)) for x, y in layouts[max(2, min(9, count))]]


def render_table(seats: Sequence[dict], board: Sequence[Card], card_skin: str = DEFAULT_CARD_SKIN,
                 table_skin: str = "classic") -> bytes:
    """``seats``: dicts with name, stack, cards (list of Card or None = face down),
    and optional flags ``folded``, ``active``, ``dealer``. The first seat is
    drawn at the bottom (the viewer)."""
    canvas = _felt(table_skin).copy()
    draw = ImageDraw.Draw(canvas)

    centers = [int(WIDTH * x) for x in (0.34, 0.42, 0.50, 0.58, 0.66)]
    slot_y = int(HEIGHT * 0.46)
    for i, cx in enumerate(centers):
        draw.rounded_rectangle((cx - 56, slot_y - 82, cx + 56, slot_y + 82), radius=12, outline=(235, 205, 140, 90), width=4)
        if i < len(board):
            img = _card_sprite(board[i], card_skin, 160)
            canvas.alpha_composite(img, (cx - img.width // 2, slot_y - img.height // 2))

    name_font, small_font = _font(24), _font(20)
    for seat, (cx, cy) in zip(seats, _seat_points(len(seats)), strict=True):
        cards = list(seat.get("cards") or [None, None])[:2]
        sprites = [_card_sprite(c, card_skin, 118) for c in cards]
        if seat.get("folded"):
            sprites = [s.copy() for s in sprites]
            for s in sprites:
                s.putalpha(s.getchannel("A").point(lambda a: a // 3))
        total_w = sum(s.width for s in sprites) + 14
        x, y = cx - total_w // 2, cy - 59
        for s in sprites:
            canvas.alpha_composite(s, (x, y))
            x += s.width + 14
        pw, ph = 220, 64
        py = y + 128 if cy > HEIGHT * 0.5 else y - 74
        px = cx - pw // 2
        fill = (255, 214, 102, 255) if seat.get("active") else (224, 188, 119, 255)
        draw.rounded_rectangle((px, py, px + pw, py + ph), radius=28, fill=fill, outline=(248, 226, 175, 180), width=3)
        name = str(seat.get("name") or "Player")[:14]
        draw.text((px + 18, py + 6), name, font=name_font, fill=(60, 44, 20, 255))
        draw.text((px + 18, py + 36), f"{seat.get('stack', 0)}", font=small_font, fill=(60, 44, 20, 255))
        if seat.get("dealer"):
            draw.ellipse((px + pw - 46, py + 14, px + pw - 10, py + 50), fill=(255, 255, 255, 255), outline=(0, 0, 0, 255), width=2)
            draw.text((px + pw - 36, py + 18), "D", font=small_font, fill=(0, 0, 0, 255))

    return _png(canvas)


def render_hand(cards: Sequence[Card], card_skin: str = DEFAULT_CARD_SKIN, table_skin: str = "classic") -> bytes:
    info = table_skin_info(table_skin)
    sprites = [_card_sprite(c, card_skin, 520) for c in cards]
    gap = 40
    w = sum(s.width for s in sprites) + gap * (len(sprites) + 1)
    canvas = Image.new("RGBA", (max(w, 900), 640), _hex(info["color"]) + (255,))
    x = (canvas.width - (w - 2 * gap)) // 2
    for s in sprites:
        canvas.alpha_composite(s, (x, 60))
        x += s.width + gap
    return _png(canvas)


def render_menu(chips: int, gold: int, subtitle: str, chips_label: str, gold_label: str,
                note: str, seated: str = "") -> bytes:
    """Render the private-chat menu card in the PokerHubs dark-blue and gold theme."""
    width, height = 1200, 650
    background = (16, 26, 33, 255)
    panel = (31, 49, 63, 255)
    gold_color = (232, 194, 111, 255)
    muted = (174, 183, 191, 255)
    canvas = Image.new("RGBA", (width, height), background)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((18, 18, width - 18, height - 18), radius=30,
                           fill=(17, 28, 37, 255), outline=(43, 57, 67, 255), width=3)
    draw.rounded_rectangle((44, 44, width - 44, height - 112), radius=28, fill=panel)

    title = "♠ PokerHubs"
    title_font = _font(66)
    title_box = draw.textbbox((0, 0), title, font=title_font)
    draw.text(((width - (title_box[2] - title_box[0])) // 2, 73), title, font=title_font, fill=gold_color)

    subtitle_font = _font(30)
    subtitle_box = draw.textbbox((0, 0), subtitle, font=subtitle_font)
    draw.text(((width - (subtitle_box[2] - subtitle_box[0])) // 2, 160), subtitle,
              font=subtitle_font, fill=muted)

    draw.line((70, 220, width - 70, 220), fill=(75, 91, 103, 255), width=2)
    regular = _regular_font(27)
    value_font = _font(64)
    for center_x, label, value in (
        (width // 3, chips_label, f"{chips:,}".replace(",", " ")),
        (2 * width // 3, gold_label, f"{gold:,}".replace(",", " ")),
    ):
        label_box = draw.textbbox((0, 0), label, font=regular)
        draw.text((center_x - (label_box[2] - label_box[0]) // 2, 260), label, font=regular, fill=muted)
        value_box = draw.textbbox((0, 0), value, font=value_font)
        draw.text((center_x - (value_box[2] - value_box[0]) // 2, 314), value, font=value_font, fill=gold_color)

    if seated:
        seated_font = _regular_font(21)
        seated_box = draw.textbbox((0, 0), seated, font=seated_font)
        draw.text(((width - (seated_box[2] - seated_box[0])) // 2, 410), seated,
                  font=seated_font, fill=muted)

    note_font = _regular_font(20)
    note_box = draw.textbbox((0, 0), note, font=note_font)
    draw.text(((width - (note_box[2] - note_box[0])) // 2, height - 78), note, font=note_font, fill=muted)
    return _png(canvas)


def _regular_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
    ):
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


def _png(img: Image.Image) -> bytes:
    """Encode as JPEG: ~5x smaller and faster than PNG for photos sent to Telegram."""
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=85)
    return buf.getvalue()
