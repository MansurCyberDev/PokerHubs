"""Robustness of the bot layer: garbage buttons, odd text, every command in every
chat type, for players and admins. Nothing may crash (no recorded app error)."""

import random
import string

import pytest
import pytest_asyncio

from pokerhubs.bot.context import App, RateLimiter
from pokerhubs.bot.router import COMMANDS
from tests.conftest import GROUP
from tests.test_bot import cmd, make_ctx, press, say


@pytest_asyncio.fixture
async def app(store, manager, notifier, settings):
    manager.bot_username = "PokerHubsTestBot"
    return App(settings=settings, store=store, tables=manager, notifier=notifier, bot_username="PokerHubsTestBot",
               limiter=RateLimiter(limit=10**9))


async def errors(store):
    return await store.db.fetchall("SELECT source, message FROM app_errors")


KNOWN = ["m:main", "m:play", "m:profile", "m:history", "m:top", "m:bonus", "m:shop", "m:lang", "m:rules",
         "m:help", "m:support", "m:privacy", "m:settings", "m:gold", "m:cancel", "s:cat:c", "s:cat:t",
         "l:ru", "l:en", "l:en:set", "t:1:j:400", "t:1:leave", "t:1:rules", "t:1:start", "t:1:go", "t:1:no",
         "t:1:end", "t:1:blinds", "t:1:seats", "g:1:1:0:c", "g:1:1:0:r:40", "a:panel", "a:stats", "a:users:0",
         "a:tables", "a:issues", "a:errors", "a:log", "a:audit", "a:legacy", "a:stop:1", "a:bc:no"]


def mutations(rng):
    alphabet = string.ascii_letters + string.digits + ":-_²١٣ 🃏"
    out = []
    for base in KNOWN:
        out.append(base + ":" + "9" * 30)
        out.append(base.replace("1", "-1"))
        out.append(base.replace("1", "²"))
        out.append(base + ":" * 5)
        out.append(base.split(":")[0])
        out.append("".join(rng.choice(alphabet) for _ in range(rng.randint(0, 64))))
    out += ["", ":", "::::", "x" * 64, "g:" + "1:" * 30, "t:" + "9" * 400 + ":j:400", "a:users:" + "9" * 40,
            "g:1:1:0:r:" + "9" * 5000, "t:1:j:" + "9" * 5000]
    return out


@pytest.mark.parametrize("is_admin", [False, True])
async def test_garbage_callbacks_never_crash(app, store, is_admin):
    rng = random.Random(42)
    uid = 999 if is_admin else 5
    await cmd(app, uid, "/start")
    for data in KNOWN + mutations(rng):
        for chat in (None, GROUP):
            await press(app, uid, data, chat=chat)
    assert await errors(store) == []


async def test_every_command_in_every_chat_with_odd_arguments(app, store):
    weird = ["", "1", "-1", "abc", "9" * 40, "<b>x</b>", "@someone", "²", "0 0 0", "1 1000 reason"]
    for name in COMMANDS:
        for uid in (5, 999):
            for chat in (None, GROUP):
                for arg in weird:
                    await cmd(app, uid, f"/{name} {arg}".strip(), chat=chat)
    errs = await errors(store)
    assert errs == []


@pytest.mark.parametrize("text", ["", " ", "12", "١٢٣", "²", "9" * 5000, "-5", "1 000", "<script>", "🃏" * 100,
                                  "help", "/notacommand"], ids=lambda x: repr(x)[:20])
async def test_private_text_never_crashes(app, store, text):
    await cmd(app, 5, "/start")
    await say(app, 5, text)
    assert await errors(store) == []


async def test_typed_number_during_custom_raise_with_unicode_digits(app, store, notifier):
    from tests.test_tables import _current, _do, _press, _seat, _start
    session = await _seat(app.tables, store, [1, 2], buyin=1000)
    await _start(app.tables, session)
    uid = _current(session)
    await _do(app.tables, uid, _press(notifier, uid, prefer=["x"]))
    for text in ("²", "9" * 5000, "١٠٠"):
        await say(app, uid, text)
    assert await errors(store) == []
    assert session.in_hand


async def test_menu_navigation_random_walk(app, store):
    """Follow random buttons from the main menu like a curious user would."""
    rng = random.Random(3)
    await cmd(app, 7, "/start")
    r = await cmd(app, 7, "/menu")
    buttons = r.last_buttons
    for _ in range(300):
        cb = [d for _, d in buttons if not d.startswith("url:")]
        if not cb:
            cb = ["m:main"]
        data = rng.choice(cb)
        r = await press(app, 7, data)
        buttons = r.last_buttons or [("menu", "m:main")]
    assert await errors(store) == []


async def test_every_screen_has_a_way_back(app, store):
    from pokerhubs.bot.handlers.menu import SCREENS
    await cmd(app, 8, "/start")
    for screen in SCREENS:
        r = await press(app, 8, f"m:{screen}")
        if screen in ("support",):
            assert any(d == "m:cancel" for _, d in r.last_buttons)
            continue
        assert any(d in ("m:main", "m:shop", "m:settings", "m:profile") for _, d in r.last_buttons), screen


async def test_both_languages_render_every_screen(app, store):
    from pokerhubs.bot.handlers.menu import SCREENS
    await cmd(app, 9, "/start")
    for lang in ("ru", "en"):
        await press(app, 9, f"l:{lang}")
        for screen in SCREENS:
            r = await press(app, 9, f"m:{screen}")
            assert r.last_text and "{" not in r.last_text, (lang, screen, r.last_text)
    assert await errors(store) == []


async def test_group_commands_from_many_users_at_once(app, store):
    import asyncio
    await asyncio.gather(*(cmd(app, uid, "/game", chat=GROUP) for uid in range(10, 20)))
    assert len([s for s in app.tables.sessions.values() if s.chat_id == GROUP]) == 1
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables WHERE status != 'closed'") == 1


async def test_callbacks_are_always_answered(app, store):
    for data in ["m:main", "zzz", "t:1:leave", "g:1:1:1:f", "s:cat:c"]:
        ctx = make_ctx(app, 11, callback=True)
        from pokerhubs.bot.router import dispatch_callback
        await dispatch_callback(app, ctx, data)
        assert ctx.responder.answers, data  # the spinner on the button always stops
