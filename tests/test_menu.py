"""Menu layout, settings screen, shop sections and the gold / Telegram Stars flow."""

import dataclasses

from pokerhubs.bot.handlers import menu
from pokerhubs.skins import GOLD_PACKS
from tests.test_bot import app, cmd, make_ctx, press  # noqa: F401  (fixture re-export)


def _all_data(r):
    return [d for _, d in r.last_buttons]


async def test_main_menu_is_short_and_highlights_play(app):  # noqa: F811
    r = await cmd(app, 1, "/menu")
    data = _all_data(r)
    assert len(data) <= 8  # + 🌍 public tables next to Play, 🤝 invite next to Settings
    assert data[0] == "m:play" and r.style_of("m:play") == "success"
    assert "m:settings" in data and "m:shop" in data
    for moved in ("m:lang", "m:help", "m:support", "m:rules", "m:history"):
        assert moved not in data, moved


async def test_main_menu_is_text_without_a_picture(app):  # noqa: F811
    r = await cmd(app, 1, "/menu")
    assert not r.photos
    assert "PokerHubs" in r.last_text and "1000" in r.last_text


async def test_bonus_button_is_highlighted_only_while_it_can_be_claimed(app):  # noqa: F811
    r = await cmd(app, 1, "/menu")
    assert r.style_of("m:bonus") == "primary"
    await press(app, 1, "m:bonus")
    r = await press(app, 1, "m:main")
    assert r.style_of("m:bonus") == ""


async def test_daily_bonus_also_gives_gold(app, store):  # noqa: F811
    await cmd(app, 1, "/start")
    r = await press(app, 1, "m:bonus")
    assert "золота" in r.last_text
    p = await store.get_player(1)
    assert p["gold"] == store.daily_gold and p["current_balance"] == 1500


async def test_settings_groups_language_help_and_support(app, store):  # noqa: F811
    r = await press(app, 1, "m:settings")
    data = _all_data(r)
    for need in ("l:ru:set", "l:en:set", "m:rules", "m:help", "m:support", "m:privacy", "m:main"):
        assert need in data, need
    assert ("✅ 🇷🇺 Русский", "l:ru:set") in r.last_buttons
    r = await press(app, 1, "l:en:set")
    assert await store.get_language(1) == "en"
    assert "Settings" in r.last_text and ("✅ 🇬🇧 English", "l:en:set") in r.last_buttons
    r = await press(app, 1, "m:help")
    assert ("⬅️ Back", "m:settings") in r.last_buttons


async def test_history_is_reached_from_profile(app):  # noqa: F811
    r = await press(app, 1, "m:profile")
    assert "m:history" in _all_data(r)
    r = await press(app, 1, "m:history")
    assert "m:profile" in _all_data(r)


async def test_shop_has_sections_and_a_get_gold_button(app):  # noqa: F811
    r = await press(app, 1, "m:shop")
    assert _all_data(r)[:3] == ["m:gold", "s:cat:c", "s:cat:t"]
    assert r.style_of("m:gold") == "success"
    r = await press(app, 1, "s:cat:t")
    assert "s:t:red" in _all_data(r) and "s:c:ornate" not in _all_data(r)
    r = await press(app, 1, "s:cat:c")
    assert "s:c:ornate" in _all_data(r)


async def test_gold_screen_without_stars_lists_only_free_ways(app):  # noqa: F811
    r = await press(app, 1, "m:gold")
    assert "+5" in r.last_text and "недоступна" in r.last_text
    assert not any(d.startswith("s:stars") for d in _all_data(r))
    r = await press(app, 1, "s:stars:m")
    assert r.answers[0][1] is True and not r.invoices


def _stars_on(app):  # noqa: F811
    app.settings = dataclasses.replace(app.settings, stars_gold=True)


async def test_stars_pack_sends_an_invoice_in_xtr(app):  # noqa: F811
    _stars_on(app)
    r = await press(app, 1, "m:gold")
    assert "s:stars:m" in _all_data(r) and r.style_of("s:stars:m") == "primary"
    assert _all_data(r) == ["s:stars:s", "s:stars:m", "s:stars:l", "m:shop"]  # packs and Back only
    r = await press(app, 1, "s:stars:m")
    assert r.invoices == [{"title": "800 золота PokerHubs", "description": r.invoices[0]["description"],
                           "payload": "gold:m:1", "stars": 125}]


async def test_stars_precheck_rejects_wrong_user_price_or_disabled_sale(app):  # noqa: F811
    assert menu.check_stars_payment(app, 1, "gold:m:1", "XTR", 125) == "gold.sale_off"
    _stars_on(app)
    assert menu.check_stars_payment(app, 1, "gold:m:1", "XTR", 125) == ""
    assert menu.check_stars_payment(app, 2, "gold:m:1", "XTR", 125) == "error.outdated"
    assert menu.check_stars_payment(app, 1, "gold:m:1", "XTR", 1) == "error.outdated"
    assert menu.check_stars_payment(app, 1, "gold:zz:1", "XTR", 125) == "error.outdated"
    assert menu.check_stars_payment(app, 1, "gold:m:1", "USD", 125) == "error.outdated"


async def test_stars_payment_credits_gold_once_and_never_chips(app, store):  # noqa: F811
    _stars_on(app)
    await cmd(app, 1, "/start")
    ctx = make_ctx(app, 1)
    await menu.on_stars_paid(app, ctx, "gold:m:1", "charge-1", "XTR", 125)
    await menu.on_stars_paid(app, ctx, "gold:m:1", "charge-1", "XTR", 125)  # Telegram resent the update
    p = await store.get_player(1)
    assert p["gold"] == GOLD_PACKS["m"]["gold"] and p["current_balance"] == 1000
    assert (await store.chip_audit())["ok"]


async def test_unexpected_stars_payment_is_logged_not_credited(app, store):  # noqa: F811
    await cmd(app, 1, "/start")
    ctx = make_ctx(app, 1)
    await menu.on_stars_paid(app, ctx, "gold:m:1", "charge-2", "XTR", 7)
    assert (await store.get_player(1))["gold"] == 0
    assert "распознан" in ctx.responder.last_text


async def test_paysupport_opens_a_support_request(app, notifier):  # noqa: F811
    r = await cmd(app, 1, "/paysupport")
    assert "Stars" in r.last_text
    assert app.pending_input[1] == "issue"
