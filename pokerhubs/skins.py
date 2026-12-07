"""Cosmetic items, bought only with gold.

Gold is earned in play and from the daily bonus. If the owner enables it
(POKER_STARS_GOLD=1) gold can also be bought for Telegram Stars. Gold can
never be turned into chips or back into money: it only changes how cards
and tables look.
"""

from __future__ import annotations

from typing import Any

CARD_SKINS: dict[str, dict[str, Any]] = {
    "classic": {"name": {"ru": "🃏 Классическая", "en": "🃏 Classic"}, "price": 0, "folder": "Bordered"},
    "ornate": {"name": {"ru": "🪄 Орнамент", "en": "🪄 Ornamental"}, "price": 150, "folder": "Ornamental"},
}
DEFAULT_CARD_SKIN = "classic"

TABLE_SKINS: dict[str, dict[str, Any]] = {
    "classic": {"name": {"ru": "🟢 Классический", "en": "🟢 Classic"}, "price": 0, "color": "#2d5a27", "border_style": "wood"},
    "red": {"name": {"ru": "🔴 Красный", "en": "🔴 Red"}, "price": 100, "color": "#8b0000", "border_style": "wood"},
    "blue": {"name": {"ru": "🔵 Синий", "en": "🔵 Blue"}, "price": 150, "color": "#1e3a5f", "border_style": "wood"},
    "home": {"name": {"ru": "🏠 Домашний", "en": "🏠 Home"}, "price": 250, "color": "#8b4513", "border_style": "rustic"},
    "casino": {"name": {"ru": "🎰 Казино", "en": "🎰 Casino"}, "price": 500, "color": "#0d3b1a", "border_style": "gold"},
    "underground": {"name": {"ru": "🎭 Подполье", "en": "🎭 Underground"}, "price": 750, "color": "#1a1a1a", "border_style": "metal"},
    "royal": {"name": {"ru": "👑 Королевский", "en": "👑 Royal"}, "price": 1000, "color": "#4a0e4e", "border_style": "gold"},
    "luxury": {"name": {"ru": "💎 Люкс", "en": "💎 Luxury"}, "price": 1500, "color": "#1a1a2e", "border_style": "platinum"},
    "space": {"name": {"ru": "🌌 Космос", "en": "🌌 Space"}, "price": 2000, "color": "#0a0a2e", "border_style": "neon"},
    # Not sold: only the winner of the monthly top gets it (services/rewards.py).
    "champion": {"name": {"ru": "🏆 Чемпион", "en": "🏆 Champion"}, "price": 0, "exclusive": True,
                 "color": "#3a2a06", "border_style": "gold"},
}
DEFAULT_TABLE_SKIN = "classic"

# Telegram Stars packs (only offered when POKER_STARS_GOLD=1). Gold buys cosmetics only.
GOLD_PACKS: dict[str, dict[str, int]] = {
    "s": {"gold": 250, "stars": 50},
    "m": {"gold": 800, "stars": 125},
    "l": {"gold": 2000, "stars": 250},
}
BEST_PACK = "m"


def is_exclusive(kind: str, skin_id: str) -> bool:
    """Exclusive items are awarded, never bought; the shop lists them only to their owners."""
    catalog = CARD_SKINS if kind in ("card", "c") else TABLE_SKINS
    return bool(catalog.get(skin_id, {}).get("exclusive"))


def table_skin_info(skin_id: str) -> dict:
    return TABLE_SKINS.get(skin_id, TABLE_SKINS[DEFAULT_TABLE_SKIN])


def skin_name(kind: str, skin_id: str, lang: str) -> str:
    catalog = CARD_SKINS if kind == "card" else TABLE_SKINS
    item = catalog.get(skin_id) or catalog["classic"]
    return item["name"].get(lang, item["name"]["ru"])
