"""Config parsing, image rendering and the Telegram notifier's error handling."""

import asyncio
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter

from pokerhubs.bot.telegram import TelegramNotifier, render
from pokerhubs.config import ConfigError, Settings
from pokerhubs.core.cards import parse_cards
from pokerhubs.rendering import images
from tests.conftest import GROUP, user


# ---------------------------------------------------------------- config
def test_config_requires_token_and_parses_values():
    with pytest.raises(ConfigError):
        Settings.from_env({})
    s = Settings.from_env({"POKER_BOT_TOKEN": "x", "POKER_ADMIN_IDS": "1, 2", "POKER_SMALL_BLIND": "25",
                           "POKER_BIG_BLIND": "50", "POKER_RENDER_IMAGES": "false", "POKER_SUPPORT_USERNAME": "@help"})
    assert s.admin_ids == frozenset({1, 2}) and s.is_admin(2) and not s.is_admin(3)
    assert (s.default_small_blind, s.default_big_blind) == (25, 50)
    assert s.render_images is False and s.support_username == "help"


@pytest.mark.parametrize("env", [
    {"POKER_ADMIN_IDS": "abc"},
    {"POKER_SMALL_BLIND": "20", "POKER_BIG_BLIND": "10"},
    {"POKER_TURN_TIME": "1"},
    {"POKER_MAX_PLAYERS": "12"},
    {"POKER_HEALTH_PORT": "x"},
])
def test_config_rejects_bad_values(env):
    with pytest.raises(ConfigError):
        Settings.from_env({"POKER_BOT_TOKEN": "x", **env})


def test_config_error_never_contains_the_token():
    try:
        Settings.from_env({"POKER_BOT_TOKEN": "123:SECRET", "POKER_TURN_TIME": "x"})
    except ConfigError as exc:
        assert "SECRET" not in str(exc)


# ------------------------------------------------------------- rendering
def test_render_table_and_hand_produce_jpeg():
    seats = [{"name": f"P{i}", "stack": 1000, "cards": parse_cards("Ah Kd") if i == 0 else None,
              "folded": i == 2, "active": i == 1, "dealer": i == 0} for i in range(6)]
    img = images.render_table(seats, parse_cards("2c 7d Th"), "ornate", "royal")
    assert img[:3] == b"\xff\xd8\xff" and len(img) > 10_000
    hand = images.render_hand(parse_cards("Qs Qh"), "classic", "space")
    assert hand[:3] == b"\xff\xd8\xff"


async def test_render_runs_off_the_event_loop():
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    task = asyncio.create_task(ticker())
    await render("hand", cards=parse_cards("As Ks"), card_skin="classic", table_skin="classic")
    task.cancel()
    assert ticks > 1  # the loop kept running while Pillow worked


# -------------------------------------------------------------- notifier
class FakeBot:
    def __init__(self, error=None, times=1):
        self.error, self.times, self.calls = error, times, 0

    async def _maybe_fail(self):
        self.calls += 1
        if self.error is not None and self.calls <= self.times:
            raise self.error
        return SimpleNamespace(message_id=42)

    async def send_message(self, chat_id, text, **kw):
        return await self._maybe_fail()

    async def edit_message_text(self, text, **kw):
        return await self._maybe_fail()

    async def send_photo(self, chat_id, **kw):
        return await self._maybe_fail()

    async def delete_message(self, chat_id, message_id):
        return await self._maybe_fail()


async def test_notifier_returns_none_when_user_blocked_bot():
    n = TelegramNotifier(FakeBot(Forbidden("bot was blocked by the user")))
    assert await n.send(1, "hi") is None


async def test_notifier_retries_after_flood_control(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    bot = FakeBot(RetryAfter(1))
    assert await TelegramNotifier(bot).send(1, "hi") == 42
    assert bot.calls == 2


async def _no_sleep(_=0):
    return None


async def test_notifier_edit_not_modified_counts_as_success():
    n = TelegramNotifier(FakeBot(BadRequest("Message is not modified: specified new message content")))
    assert await n.edit(1, 5, "same") is True
    n = TelegramNotifier(FakeBot(BadRequest("Message to edit not found")))
    assert await n.edit(1, 5, "x") is False


async def test_notifier_bad_request_on_send_and_photo_is_contained():
    assert await TelegramNotifier(FakeBot(BadRequest("chat not found"))).send(1, "x") is None
    assert await TelegramNotifier(FakeBot(BadRequest("PHOTO_INVALID"))).send_photo(1, b"x", "c") is None
    await TelegramNotifier(FakeBot(BadRequest("message can't be deleted"))).delete(1, 2)


# ---------------------------------------------- table service extras
async def test_repost_lobby_and_show_state(manager, store, notifier):
    for uid in (1, 2):
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")
    session = await manager.create_table(GROUP, user(1), "ru")
    await manager.join(session.table_id, user(1), 400)
    old = session.lobby_msg
    await manager.repost_lobby(session.table_id)
    assert session.lobby_msg != old
    assert await manager.show_state(1)
    assert "стек 400" in notifier.to(1)[-1]["text"]
    assert not await manager.show_state(2)


# ------------------------------------------------------------ ops CLI
def test_tools_backup_rotation_audit_restore(tmp_path, capsys):
    import sqlite3
    from contextlib import closing

    from pokerhubs import tools

    db = tmp_path / "live.db"
    assert tools.main(["migrate", "--db", str(db)]) == 0
    assert tools.main(["audit", "--db", str(db)]) == 0
    for _ in range(3):
        assert tools.main(["backup", "--db", str(db), "--dir", str(tmp_path / "bk"), "--keep", "2"]) == 0
    # names are per-second; at least one file exists and never more than --keep
    files = sorted((tmp_path / "bk").glob("pokerhubs-*.db"))
    assert 1 <= len(files) <= 2
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("INSERT INTO players (user_id, first_name, current_balance) VALUES (5, 'x', 77)")
        conn.commit()
    assert tools.main(["audit", "--db", str(db)]) == 1  # chips appeared without a ledger entry
    assert tools.main(["restore", str(files[-1]), "--db", str(db)]) == 0
    assert tools.main(["audit", "--db", str(db)]) == 0
    capsys.readouterr()
