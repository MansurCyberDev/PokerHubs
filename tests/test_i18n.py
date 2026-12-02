"""Localisation completeness: both languages have the same keys and placeholders,
and every key referenced in code exists."""

import ast
import json
import pathlib
import string

import pytest

from pokerhubs.bot.router import PUBLIC_COMMANDS
from pokerhubs.core.engine import Street
from pokerhubs.core.evaluator import HandValue
from pokerhubs.i18n import LANGS, catalog, t
from pokerhubs.services.public import REPORT_REASONS

ROOT = pathlib.Path(__file__).resolve().parents[1] / "pokerhubs"


def _placeholders(text: str) -> set:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def _static_keys() -> dict:
    """Every literal key passed to t(lang, key), ctx.t(key) or UserError(key), with its kwargs."""
    found: dict = {}
    for path in ROOT.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            f, arg = node.func, None
            if isinstance(f, ast.Name) and f.id == "t" and len(node.args) >= 2:
                arg = node.args[1]
            elif isinstance(f, ast.Attribute) and f.attr == "t" and node.args:
                arg = node.args[0]
            elif isinstance(f, ast.Name) and f.id == "UserError" and node.args:
                arg = node.args[0]
            candidates = []
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                candidates = [arg.value]
            elif isinstance(arg, ast.IfExp):
                candidates = [x.value for x in (arg.body, arg.orelse) if isinstance(x, ast.Constant)]
            for key in candidates:
                found.setdefault(key, set()).update(kw.arg for kw in node.keywords if kw.arg)
            # string constants that look like keys passed around (announce_key=..., _stand_up(..., "table.left"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                v = node.value
                if v.count(".") >= 1 and v.split(".")[0] in {"table", "error", "turn", "result", "admin", "support", "public"} \
                        and " " not in v and not v.endswith(".") and v.replace(".", "").replace("_", "").isalnum():
                    found.setdefault(v, set())
    return found


def test_same_keys_in_every_language():
    ru, en = catalog("ru"), catalog("en")
    assert set(ru) - set(en) == set(), "missing in en"
    assert set(en) - set(ru) == set(), "missing in ru"


@pytest.mark.parametrize("lang", LANGS)
def test_no_empty_strings(lang):
    assert [k for k, v in catalog(lang).items() if not v.strip()] == []


def test_same_placeholders_in_every_language():
    ru, en = catalog("ru"), catalog("en")
    diff = {k: (_placeholders(ru[k]), _placeholders(en[k])) for k in ru if _placeholders(ru[k]) != _placeholders(en[k])}
    assert diff == {}


def test_every_key_used_in_code_exists_with_its_placeholders():
    ru = catalog("ru")
    missing, bad = [], []
    for key, kwargs in _static_keys().items():
        if key not in ru:
            missing.append(key)
            continue
        extra = _placeholders(ru[key]) - kwargs
        if kwargs and extra:
            bad.append((key, extra))
    assert missing == []
    assert bad == []


def test_dynamic_key_families_exist():
    ru = catalog("ru")
    for kind in ("fold", "check", "call", "bet", "raise", "all_in", "small_blind", "big_blind", "uncalled_return"):
        assert f"act.{kind}" in ru
    for street in Street:
        assert f"street.{street.value}" in ru
    for category in range(10):
        assert HandValue(category, ()).name_key in ru
    for reason in REPORT_REASONS:
        assert f"public.reason.{reason}" in ru
    for cmd in PUBLIC_COMMANDS:
        assert f"cmd.{cmd}" in ru
        assert len(t("en", f"cmd.{cmd}")) <= 256


def test_russian_texts_are_russian():
    """The old bot mixed English into Russian screens; keep menus in the user's language."""
    ru = catalog("ru")
    for key in ("menu.play", "menu.profile", "btn.fold", "btn.call", "lobby.title", "rules.text"):
        assert any("а" <= ch <= "я" for ch in ru[key].lower()), key


def test_fallback_to_key_and_bad_params_do_not_crash():
    assert t("ru", "no.such.key") == "no.such.key"
    assert t("xx", "btn.fold") == t("ru", "btn.fold")
    assert t("ru", "btn.call") == catalog("ru")["btn.call"]  # missing param: raw text, no exception


def test_locale_files_are_valid_json_sorted():
    for lang in LANGS:
        path = ROOT / "i18n" / "locales" / f"{lang}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert list(data) == sorted(data)
