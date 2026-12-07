"""Bot layer end-to-end with a mocked Telegram (router + handlers + table service).

Live Telegram E2E is not part of the automated suite (see TESTING.md).
"""

import asyncio

import pytest_asyncio

from pokerhubs.bot.context import App, Ctx, RateLimiter, RecordingResponder
from pokerhubs.bot.health import HealthServer
from pokerhubs.bot.router import dispatch_callback, dispatch_command, dispatch_private_text
from pokerhubs.bot.telegram import markup
from pokerhubs.services.rewards import Rewards
from tests.conftest import GROUP, settle

ADMIN = 999


@pytest_asyncio.fixture
async def app(store, manager, notifier, settings):
    manager.bot_username = "PokerHubsTestBot"
    return App(settings=settings, store=store, tables=manager, notifier=notifier, bot_username="PokerHubsTestBot",
               rewards=Rewards(store, notifier, settings, manager=manager))


def make_ctx(app, uid, chat=None, callback=False, name=None):
    chat_id = chat if chat is not None else uid
    return Ctx(user_id=uid, username=f"u{uid}", first_name=name or f"P{uid}", chat_id=chat_id,
               chat_type="private" if chat_id == uid else "supergroup", chat_title="Friends", lang="ru",
               is_admin=app.settings.is_admin(uid), responder=RecordingResponder(), is_callback=callback)


async def cmd(app, uid, text, chat=None):
    ctx = make_ctx(app, uid, chat)
    name, *args = text.lstrip("/").split()
    await dispatch_command(app, ctx, name, args)
    return ctx.responder


async def press(app, uid, data, chat=None):
    ctx = make_ctx(app, uid, chat, callback=True)
    await dispatch_callback(app, ctx, data)
    return ctx.responder


async def say(app, uid, text):
    ctx = make_ctx(app, uid)
    await dispatch_private_text(app, ctx, text)
    return ctx.responder


# ----------------------------------------------------------------- menu
async def test_start_onboarding_is_honest_and_then_menu(app):
    r = await cmd(app, 1, "/start")
    assert "1000" in r.last_text and "виртуальн" in r.last_text.lower()
    assert ("🇬🇧 English", "l:en") in r.last_buttons
    r = await cmd(app, 1, "/start menu")
    assert "PokerHubs" in r.last_text and any(d == "m:bonus" for _, d in r.last_buttons)


async def test_language_choice_is_persisted(app, store):
    await cmd(app, 1, "/start")
    r = await press(app, 1, "l:en")
    assert await store.get_language(1) == "en"
    assert "Chips" in r.last_text
    r = await cmd(app, 1, "/profile")
    assert "Hands played" in r.last_text


async def test_daily_bonus_once_per_day_from_db(app, store):
    await cmd(app, 1, "/start")
    r = await press(app, 1, "m:bonus")
    assert "500" in r.last_text
    r = await press(app, 1, "m:bonus")
    assert "⏳" in r.last_text
    assert (await store.get_player(1))["current_balance"] == 1500


async def test_every_menu_screen_renders(app):
    await cmd(app, 1, "/start")
    for screen in ("main", "play", "profile", "history", "top", "shop", "lang", "rules", "help", "privacy", "support",
                   "settings", "gold"):
        app.limiter = RateLimiter()  # more screens than the per-user rate limit allows in 10 s
        r = await press(app, 1, f"m:{screen}")
        assert r.last_text and "{" not in r.last_text, screen


async def test_shop_is_gold_only_and_needs_confirmation(app, store):
    await cmd(app, 1, "/start")
    r = await press(app, 1, "s:t:red")  # no gold yet: show what is missing and where to get it
    assert "100" in r.last_text and ("💎 Получить золото", "m:gold") in r.last_buttons
    r = await press(app, 1, "s:buy:t:red")
    assert r.answers and r.answers[0][1] is True  # not enough gold: alert
    async with store.db.tx() as conn:
        await store._wallet(conn, 1, 120, "test_gold", "1", currency="gold")
    r = await press(app, 1, "s:t:red")
    assert ("🛒 Купить", "s:buy:t:red") in r.last_buttons and r.style_of("s:buy:t:red") == "success"
    await press(app, 1, "s:buy:t:red")
    p = await store.get_player(1)
    assert p["gold"] == 20 and p["table_skin"] == "red" and p["current_balance"] == 1000  # chips untouched
    await press(app, 1, "s:t:classic")
    assert (await store.get_player(1))["table_skin"] == "classic"
    r = await press(app, 1, "s:t:nope")
    assert r.answers


async def test_support_issue_reaches_admin_and_reply_reaches_user(app, store, notifier):
    await cmd(app, 1, "/start")
    await press(app, 1, "m:support")
    r = await say(app, 1, "Не пришли карты в раздаче")
    assert "#1" in r.last_text
    assert any("Не пришли карты" in m["text"] for m in notifier.to(ADMIN))
    await cmd(app, ADMIN, "/reply 1 Откройте личку с ботом")
    assert any("Откройте личку" in m["text"] for m in notifier.to(1))
    assert (await store.get_issue(1))["status"] == "replied"


async def test_unknown_private_text_gets_menu_hint(app):
    r = await say(app, 1, "привет")
    assert r.last_buttons == [("🏠 Меню", "m:main")]


# ------------------------------------------------------------ protection
async def test_banned_user_is_blocked_everywhere(app, store):
    await cmd(app, 1, "/start")
    await cmd(app, ADMIN, "/ban 1 spam")
    r = await cmd(app, 1, "/bonus")
    assert "⛔" in r.last_text
    r = await press(app, 1, "m:main")
    assert r.answers[0][1] is True
    assert (await store.get_player(1))["current_balance"] == 1000
    await cmd(app, ADMIN, "/unban 1")
    r = await cmd(app, 1, "/bonus")
    assert "500" in r.last_text


async def test_admin_commands_are_silent_for_players(app, store):
    await cmd(app, 1, "/start")
    for text in ("/admin", "/grant 1 100 x", "/ban 2", "/broadcast hi", "/find u1"):
        r = await cmd(app, 1, text)
        assert r.shown == [], text
    assert (await store.get_player(1))["current_balance"] == 1000


async def test_rate_limit(app):
    app.limiter = RateLimiter(limit=3, window=60)
    await cmd(app, 1, "/start")
    for _ in range(2):
        await press(app, 1, "m:main")
    r = await press(app, 1, "m:main")
    assert r.answers and "часто" in r.answers[0][0]


async def test_stale_and_forged_buttons_are_refused(app, store):
    await cmd(app, 1, "/start")
    for data in ("zzz", "g:1:2", "g:x:y:z:f", "t:abc:j:400", "t:999:j:400", "a:stats", "m:nope", "l:de", ""):
        r = await press(app, 1, data)
        assert r.answers, data
    assert (await store.get_player(1))["current_balance"] == 1000


async def test_handler_crash_is_recorded_and_user_gets_error(app, store, monkeypatch):
    from pokerhubs.bot.handlers import menu

    async def boom(app, ctx):
        raise RuntimeError("kaboom")

    monkeypatch.setitem(menu.SCREENS, "top", boom)
    r = await press(app, 1, "m:top")
    assert r.answers[-1][1] is True
    errors = await store.recent_errors()
    assert errors and "kaboom" in errors[0]["message"]


# ----------------------------------------------------------------- tables
async def _table_with(app, uids, buyin=400):
    for uid in uids:
        await cmd(app, uid, "/start")
    await cmd(app, uids[0], "/game", chat=GROUP)
    session = app.tables.session_for_chat(GROUP)
    for uid in uids:
        await press(app, uid, f"t:{session.table_id}:j:{buyin}", chat=GROUP)
    return session


async def test_group_flow_join_start_play_leave(app, store, notifier):
    session = await _table_with(app, [1, 2])
    assert len(session.seats) == 2
    r = await press(app, 2, f"t:{session.table_id}:start", chat=GROUP)
    assert r.answers and r.answers[0][1] is True  # only the creator can start
    await press(app, 1, f"t:{session.table_id}:start", chat=GROUP)
    await press(app, 1, f"t:{session.table_id}:go", chat=GROUP)
    assert session.in_hand
    # play the first hand through the DM buttons (the next one starts automatically)
    for _ in range(50):
        if session.hand_no != 1 or not session.in_hand:
            break
        eng = session.engine
        uid = eng.seats[eng.current].user_id
        rows = [b for m in notifier.to(uid) if m.get("buttons") for row in m["buttons"] for b in row]
        data = [d for _, d in rows if d.startswith(f"g:{session.table_id}:{session.hand_no}:{session.seq}:")]
        choice = next(d for d in data if d.endswith((":c", ":k")))
        r = await press(app, uid, choice)
        assert not any(a[1] for a in r.answers)
        await settle(app.tables)
    assert session.hand_no >= 2
    await cmd(app, 2, "/leave", chat=GROUP)
    await settle(app.tables)
    total = 0
    for uid in (1, 2):
        total += (await store.get_player(uid))["current_balance"]
    seats = await store.db.scalar("SELECT COALESCE(SUM(stack),0) FROM seats WHERE status='active'")
    assert total + seats == 2000
    assert (await store.chip_audit())["ok"]


async def test_join_without_open_dm_explains_how(app, notifier):
    await cmd(app, 1, "/start")
    await cmd(app, 1, "/game", chat=GROUP)
    session = app.tables.session_for_chat(GROUP)
    notifier.unreachable.add(7)
    r = await press(app, 7, f"t:{session.table_id}:j:400", chat=GROUP)
    assert r.answers[0][1] is True and "личный чат" in r.answers[0][0]
    lobby_buttons = notifier.last_buttons(GROUP)
    assert any(d.startswith("url:https://t.me/PokerHubsTestBot") for row in lobby_buttons for _, d in row)


async def test_game_command_in_private_points_to_groups(app):
    r = await cmd(app, 1, "/game")
    assert any(d.startswith("url:") for _, d in r.last_buttons)


async def test_custom_amount_typed_in_dm(app, notifier):
    session = await _table_with(app, [1, 2])
    await press(app, 1, f"t:{session.table_id}:start", chat=GROUP)
    await press(app, 1, f"t:{session.table_id}:go", chat=GROUP)
    eng = session.engine
    uid = eng.seats[eng.current].user_id
    await press(app, uid, f"g:{session.table_id}:{session.hand_no}:{session.seq}:x")
    legal = eng.legal(eng.current)
    r = await say(app, uid, "1")  # below the minimum: range reminder, still waiting
    assert any("от" in m["text"] for m in notifier.to(uid)[-1:])
    await say(app, uid, str(legal.min_raise_to))
    assert eng.current_bet == legal.min_raise_to
    assert r is not None


# ------------------------------------------------------------------ admin
async def test_admin_panel_screens(app, store):
    await cmd(app, 1, "/start")
    r = await cmd(app, ADMIN, "/admin")
    assert "Админ" in r.last_text
    for screen in ("stats", "users:0", "tables", "issues", "errors", "log", "audit", "legacy"):
        r = await press(app, ADMIN, f"a:{screen}")
        assert r.last_text and "{" not in r.last_text, screen
    r = await press(app, ADMIN, "a:audit")
    assert "✅" in r.last_text


async def test_admin_grant_is_audited_and_cannot_go_negative(app, store):
    await cmd(app, 1, "/start")
    await cmd(app, ADMIN, "/grant 1 250 refund for lost hand")
    assert (await store.get_player(1))["current_balance"] == 1250
    r = await cmd(app, ADMIN, "/grant 1 -5000 oops")
    assert "отрицательным" in r.last_text
    log = await store.recent_admin_log()
    assert log[0]["action"] == "adjust_chips" and "+250" in log[0]["details"]
    r = await cmd(app, ADMIN, "/grant 1 100")  # reason required
    assert (await store.get_player(1))["current_balance"] == 1250
    assert (await store.chip_audit())["ok"]
    assert r.last_text


async def test_admin_stops_table_with_refund(app, store):
    session = await _table_with(app, [1, 2])
    await press(app, 1, f"t:{session.table_id}:start", chat=GROUP)
    await press(app, 1, f"t:{session.table_id}:go", chat=GROUP)
    r = await press(app, ADMIN, f"a:stop:{session.table_id}")
    assert ("✅ Подтвердить", f"a:stopyes:{session.table_id}") in r.last_buttons
    await press(app, ADMIN, f"a:stopyes:{session.table_id}")
    assert not app.tables.sessions
    for uid in (1, 2):
        assert (await store.get_player(uid))["current_balance"] == 1000
    assert (await store.recent_admin_log())[0]["action"] == "stop_table"


async def test_ban_removes_player_from_table(app, store):
    session = await _table_with(app, [1, 2, 3])
    await cmd(app, ADMIN, "/ban 3 cheating")
    assert 3 not in session.seats
    assert (await store.get_player(3))["current_balance"] == 1000


async def test_broadcast_requires_confirmation(app, notifier):
    for uid in (1, 2):
        await cmd(app, uid, "/start")
    r = await cmd(app, ADMIN, "/broadcast Завтра турнир <b>")
    assert "&lt;b&gt;" in r.last_text
    assert not any("Завтра" in m["text"] for m in notifier.to(1))
    await press(app, ADMIN, "a:bc:yes")
    for _ in range(100):
        await asyncio.sleep(0.01)
        if any("Рассылка завершена" in m["text"] for m in notifier.to(ADMIN)):
            break
    assert any("Завтра турнир &lt;b&gt;" == m["text"] for m in notifier.to(1))
    r = await press(app, ADMIN, "a:bc:yes")  # nothing pending any more
    assert "отменена" in r.last_text


async def test_admin_cannot_ban_admin(app):
    r = await cmd(app, ADMIN, f"/ban {ADMIN}")
    assert "администратора" in r.last_text


# ------------------------------------------------------------- adapters
def test_markup_passes_button_style_to_telegram():
    m = markup([[("Play", "m:play", "success"), ("Odd", "m:x", "rainbow")]])
    play, odd = m.inline_keyboard[0]
    assert play.to_dict()["style"] == "success"
    assert "style" not in odd.to_dict()  # unknown styles are dropped, not sent to Telegram


def test_markup_builds_url_and_callback_buttons():
    m = markup([[("A", "m:main"), ("B", "url:https://t.me/x")]])
    a, b = m.inline_keyboard[0]
    assert a.callback_data == "m:main" and b.url == "https://t.me/x"
    assert markup(None) is None and markup([[]]) is None


async def test_health_endpoint():
    async def probe():
        return {"ok": True}

    server = HealthServer(probe, port=0)
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        await writer.drain()
        data = await reader.read()
        writer.close()
        assert data.startswith(b"HTTP/1.1 200") and b'"ok": true' in data
    finally:
        await server.stop()


async def test_health_endpoint_reports_failure():
    async def probe():
        raise RuntimeError("db down")

    server = HealthServer(probe, port=0)
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        writer.write(b"GET /health HTTP/1.1\r\n\r\n")
        await writer.drain()
        assert (await reader.read()).startswith(b"HTTP/1.1 503")
        writer.close()
    finally:
        await server.stop()
