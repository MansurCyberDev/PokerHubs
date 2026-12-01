"""Economy: chips, daily bonus, gold, cosmetics, Telegram Stars and admin corrections.

Every test ends with the ledger audit: each balance must be explained by its ledger.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from pokerhubs.bot.context import App
from pokerhubs.bot.handlers import menu
from pokerhubs.db.store import InsufficientChips
from pokerhubs.skins import CARD_SKINS, GOLD_PACKS, TABLE_SKINS
from tests.test_bot import cmd, make_ctx, press

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def app(store, manager, notifier, settings):
    return App(settings=settings, store=store, tables=manager, notifier=notifier, bot_username="PokerHubsTestBot")


@pytest_asyncio.fixture
async def stars_app(store, manager, notifier, settings):
    import dataclasses
    return App(settings=dataclasses.replace(settings, stars_gold=True), store=store, tables=manager,
               notifier=notifier, bot_username="PokerHubsTestBot")


async def audit_ok(store):
    audit = await store.chip_audit()
    assert audit["ok"], audit


# ------------------------------------------------------------ signup
async def test_signup_bonus_only_once_even_when_racing(store):
    await asyncio.gather(*(store.ensure_player(1, "u", "U") for _ in range(10)))
    p = await store.get_player(1)
    assert p["current_balance"] == 1000
    assert await store.db.scalar("SELECT COUNT(*) FROM ledger WHERE user_id=1 AND kind='signup'") == 1
    await audit_ok(store)


async def test_name_change_keeps_balance(store):
    await store.ensure_player(1, "old", "Old")
    await store.ensure_player(1, "new", "New")
    p = await store.get_player(1)
    assert (p["username"], p["first_name"], p["current_balance"]) == ("new", "New", 1000)


# ------------------------------------------------------------ daily bonus
async def test_bonus_exactly_24h_boundary(store):
    await store.ensure_player(1, "u", "U")
    assert (await store.claim_daily_bonus(1, now=T0))[0]
    granted, left = await store.claim_daily_bonus(1, now=T0 + timedelta(hours=24, seconds=-1))
    assert not granted and left == 1
    granted, amount = await store.claim_daily_bonus(1, now=T0 + timedelta(hours=24))
    assert granted and amount == 500
    p = await store.get_player(1)
    assert p["current_balance"] == 2000 and p["gold"] == 40
    await audit_ok(store)


async def test_bonus_wait_time_reported(store):
    await store.ensure_player(1, "u", "U")
    await store.claim_daily_bonus(1, now=T0)
    granted, left = await store.claim_daily_bonus(1, now=T0 + timedelta(hours=1))
    assert not granted and left == 23 * 3600


async def test_bonus_for_unknown_player(store):
    from pokerhubs.db.store import NotFound
    with pytest.raises(NotFound):
        await store.claim_daily_bonus(404)


async def test_bonus_two_players_same_second(store):
    for u in (1, 2):
        await store.ensure_player(u, "u", "U")
    res = await asyncio.gather(store.claim_daily_bonus(1, now=T0), store.claim_daily_bonus(2, now=T0))
    assert all(r[0] for r in res)
    await audit_ok(store)


async def test_bonus_while_seated_goes_to_wallet_not_stack(manager, store):
    from tests.test_tables import _seat
    session = await _seat(manager, store, [1, 2], buyin=400)
    await store.claim_daily_bonus(1)
    assert (await store.get_player(1))["current_balance"] == 600 + 500
    assert session.seats[1].stack == 400
    await audit_ok(store)


async def test_bonus_screen_texts(app, store):
    r = await cmd(app, 1, "/bonus")
    assert "500" in r.last_text
    r = await cmd(app, 1, "/bonus")
    assert "500" not in r.last_text.split("\n")[0] or "ч" in r.last_text or "h" in r.last_text


def test_bonus_ready_handles_garbage(store):
    assert store.bonus_ready({"last_bonus": None})
    assert store.bonus_ready({"last_bonus": "not a date"})
    assert not store.bonus_ready({"last_bonus": T0.isoformat()}, now=T0 + timedelta(hours=1))


# ------------------------------------------------------------ cosmetics
async def test_buy_every_skin_with_exact_gold(store):
    await store.ensure_player(1, "u", "U")
    total = sum(i["price"] for i in CARD_SKINS.values()) + sum(i["price"] for i in TABLE_SKINS.values())
    await store.credit_stars_gold(1, total, "charge-all")
    for kind, catalog in (("card", CARD_SKINS), ("table", TABLE_SKINS)):
        for item_id, item in catalog.items():
            outcome = await store.buy_cosmetic(1, kind, item_id, item["price"])
            assert outcome in ("bought", "owned")
    p = await store.get_player(1)
    assert p["gold"] == 0 and p["current_balance"] == 1000
    await audit_ok(store)


async def test_buy_without_enough_gold_changes_nothing(store):
    await store.ensure_player(1, "u", "U")
    assert await store.buy_cosmetic(1, "table", "space", 2000) == "no_gold"
    p = await store.get_player(1)
    assert p["gold"] == 0 and "space" not in p["owned_table_skins"] and p["table_skin"] == "classic"
    await audit_ok(store)


async def test_concurrent_double_buy_charges_once(store):
    await store.ensure_player(1, "u", "U")
    await store.credit_stars_gold(1, 1000, "c1")
    res = await asyncio.gather(*(store.buy_cosmetic(1, "table", "royal", 1000) for _ in range(5)))
    assert sorted(res).count("bought") == 1
    assert (await store.get_player(1))["gold"] == 0
    await audit_ok(store)


async def test_equip_requires_ownership(store):
    await store.ensure_player(1, "u", "U")
    assert not await store.equip_cosmetic(1, "table", "royal")
    assert await store.equip_cosmetic(1, "table", "classic")
    assert not await store.equip_cosmetic(404, "card", "classic")


@pytest.mark.parametrize("data", ["s:buy:c:nope", "s:buy:x:classic", "s:c", "s", "s:buy", "s:t:../../etc",
                                  "s:cat:z", "s:stars:zz", "s:buy:t:royal:extra"])
async def test_forged_shop_buttons(app, store, data):
    await cmd(app, 1, "/start")
    await press(app, 1, data)
    p = await store.get_player(1)
    assert p["gold"] == 0 and p["table_skin"] == "classic"
    assert await store.db.scalar("SELECT COUNT(*) FROM app_errors") == 0


async def test_shop_buy_through_buttons_then_equip(app, store):
    await cmd(app, 1, "/start")
    await store.credit_stars_gold(1, 150, "c")
    r = await press(app, 1, "s:t:blue")
    assert any(d == "s:buy:t:blue" for _, d in r.last_buttons)
    await press(app, 1, "s:buy:t:blue")
    p = await store.get_player(1)
    assert p["gold"] == 0 and p["table_skin"] == "blue"
    await press(app, 1, "s:t:classic")
    assert (await store.get_player(1))["table_skin"] == "classic"
    await press(app, 1, "s:buy:t:blue")  # already owned: no second charge
    assert (await store.get_player(1))["gold"] == 0
    await audit_ok(store)


# ------------------------------------------------------------ Telegram Stars
@pytest.mark.parametrize("payload,currency,amount", [
    ("gold:m:1", "USD", 125),
    ("gold:m:1", "XTR", 124),
    ("gold:m:1", "XTR", 0),
    ("gold:m:1", "XTR", -125),
    ("gold:m:2", "XTR", 125),
    ("gold:xl:1", "XTR", 125),
    ("gold:m", "XTR", 125),
    ("gold:m:1:x", "XTR", 125),
    ("chips:m:1", "XTR", 125),
    ("", "XTR", 125),
    ("gold:s:1", "XTR", 125),
])
async def test_stars_precheckout_rejects_anything_unexpected(stars_app, payload, currency, amount):
    assert menu.check_stars_payment(stars_app, 1, payload, currency, amount) != ""


async def test_stars_precheckout_accepts_every_real_pack(stars_app, app):
    for pack_id, pack in GOLD_PACKS.items():
        assert menu.check_stars_payment(stars_app, 1, f"gold:{pack_id}:1", "XTR", pack["stars"]) == ""
        assert menu.check_stars_payment(app, 1, f"gold:{pack_id}:1", "XTR", pack["stars"]) == "gold.sale_off"


async def test_stars_payment_same_charge_racing_credits_once(stars_app, store):
    await store.ensure_player(1, "u", "U")
    ctxs = [make_ctx(stars_app, 1) for _ in range(5)]
    await asyncio.gather(*(menu.on_stars_paid(stars_app, c, "gold:l:1", "charge-X", "XTR", 250) for c in ctxs))
    assert (await store.get_player(1))["gold"] == 2000
    await audit_ok(store)


async def test_stars_paid_after_sale_switched_off_is_still_credited(app, store):
    """The owner disabled sales after the user paid: the user must still get the gold."""
    await store.ensure_player(1, "u", "U")
    await menu.on_stars_paid(app, make_ctx(app, 1), "gold:s:1", "charge-late", "XTR", 50)
    assert (await store.get_player(1))["gold"] == 250


async def test_stars_never_give_chips(stars_app, store):
    await store.ensure_player(1, "u", "U")
    for i, (pack_id, pack) in enumerate(GOLD_PACKS.items()):
        await menu.on_stars_paid(stars_app, make_ctx(stars_app, 1), f"gold:{pack_id}:1", f"ch{i}", "XTR", pack["stars"])
    p = await store.get_player(1)
    assert p["current_balance"] == 1000
    assert p["gold"] == sum(pk["gold"] for pk in GOLD_PACKS.values())


async def test_stars_invoice_only_in_private(stars_app):
    r = await press(stars_app, 1, "s:stars:m", chat=-100)
    assert not getattr(r, "invoices", [])
    r = await press(stars_app, 1, "s:stars:m")
    assert r.invoices and r.invoices[0]["stars"] == GOLD_PACKS["m"]["stars"]
    assert r.invoices[0]["payload"] == "gold:m:1"


async def test_gold_screen_lists_packs_only_when_enabled(stars_app, app):
    r = await press(stars_app, 1, "m:gold")
    assert any(d.startswith("s:stars:") for _, d in r.last_buttons)
    r = await press(app, 2, "m:gold")
    assert not any(d.startswith("s:stars:") for _, d in r.last_buttons)


# ------------------------------------------------------------ admin corrections
async def test_admin_can_grant_twice_in_a_row(store):
    await store.ensure_player(1, "u", "U")
    await store.admin_grant_chips(999, 1, 100, "refund 1")
    await store.admin_grant_chips(999, 1, 100, "refund 2")  # same second, same admin
    assert (await store.get_player(1))["current_balance"] == 1200
    await audit_ok(store)


async def test_admin_grant_command_twice_quickly(app, store):
    await cmd(app, 1, "/start")
    for _ in range(3):
        await cmd(app, 999, "/grant 1 50 support")
    assert (await store.get_player(1))["current_balance"] == 1150
    assert await store.db.scalar("SELECT COUNT(*) FROM app_errors") == 0


async def test_admin_negative_grant_floor(store):
    await store.ensure_player(1, "u", "U")
    with pytest.raises(InsufficientChips):
        await store.admin_grant_chips(999, 1, -1001, "too much")
    assert await store.admin_grant_chips(999, 1, -1000, "all") == 0
    await audit_ok(store)


@pytest.mark.parametrize("args", ["", "1", "1 50", "x 50 r", "1 x r", "1 0 r", "1 1000001 r", "404 10 r"])
async def test_admin_grant_bad_arguments(app, store, args):
    await cmd(app, 1, "/start")
    await cmd(app, 999, f"/grant {args}".strip())
    assert (await store.get_player(1))["current_balance"] == 1000
    assert await store.db.scalar("SELECT COUNT(*) FROM app_errors") == 0


# ------------------------------------------------------------ leaderboard
async def test_leaderboard_order_and_escaping(app, store):
    await store.ensure_player(1, "a", "<i>Al</i>")
    await store.ensure_player(2, "b", "Bo")
    await store.db.conn.execute("UPDATE players SET total_winnings = 500 WHERE user_id = 2")
    await store.db.conn.execute("UPDATE players SET total_winnings = 100 WHERE user_id = 1")
    rows = await store.leaderboard()
    assert [r["user_id"] for r in rows][:2] == [2, 1]
    r = await cmd(app, 3, "/top")
    assert "<i>Al</i>" not in r.last_text and "&lt;i&gt;" in r.last_text
