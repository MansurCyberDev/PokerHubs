"""Localisation: ``t(lang, key, **params)`` backed by locales/<lang>.json."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

LANGS = ("ru", "en")
DEFAULT_LANG = "ru"
_DIR = Path(__file__).resolve().parent / "locales"


@lru_cache(maxsize=None)
def catalog(lang: str) -> Dict[str, str]:
    with open(_DIR / f"{lang}.json", encoding="utf-8") as fh:
        data = json.load(fh)
    return {k: ("\n".join(v) if isinstance(v, list) else v) for k, v in data.items()}


def normalize(lang: str | None) -> str:
    return lang if lang in LANGS else DEFAULT_LANG


def t(lang: str | None, key: str, **params: Any) -> str:
    lang = normalize(lang)
    text = catalog(lang).get(key)
    if text is None:
        text = catalog(DEFAULT_LANG).get(key, key)
    if params:
        try:
            return text.format(**params)
        except (KeyError, IndexError, ValueError):
            return text
    return text
