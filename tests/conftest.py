import asyncio
import dataclasses

import pytest
import pytest_asyncio

from pokerhubs.config import Settings
from pokerhubs.db.database import Database
from pokerhubs.db.store import Store
from pokerhubs.services.notifier import RecordingNotifier
from pokerhubs.services.tables import TableManager

GROUP = -100123


@pytest.fixture
def settings(tmp_path):
    return Settings(
        token="TEST",
        admin_ids=frozenset({999}),
        db_path=tmp_path / "test.db",
        backup_dir=tmp_path / "backups",
        turn_seconds=3600,
        lobby_seconds=0,
        pause_between_hands=0,
        render_images=False,
    )


@pytest_asyncio.fixture
async def db(settings):
    database = await Database(settings.db_path).connect()
    yield database
    await database.close()


@pytest_asyncio.fixture
async def store(db, settings):
    return Store(db, starting_balance=settings.starting_balance, daily_bonus=settings.daily_bonus,
                 daily_gold=settings.daily_gold)


@pytest.fixture
def notifier():
    return RecordingNotifier()


@pytest_asyncio.fixture
async def manager(store, notifier, settings):
    mgr = TableManager(store, notifier, settings, bot_username="PokerHubsTestBot")
    yield mgr
    for s in list(mgr.sessions.values()):
        for task in (s.timer, s.next_hand_task, s.idle_task):
            if task:
                task.cancel()


async def settle(manager, timeout: float = 5.0):
    """Wait until scheduled work (next hand, 0-second timers) has finished.

    aiosqlite runs queries in a worker thread, so plain ``sleep(0)`` is not
    enough: we poll with tiny real sleeps until no table lock is held and no
    next-hand task is pending.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    quiet = 0
    while loop.time() < deadline:
        busy = any(
            s.lock.locked() or (s.next_hand_task and not s.next_hand_task.done())
            for s in manager.sessions.values()
        )
        quiet = 0 if busy else quiet + 1
        if quiet >= 3:
            return
        await asyncio.sleep(0.002)


def user(uid, name=None):
    return {"user_id": uid, "username": f"u{uid}", "first_name": name or f"P{uid}"}


def with_settings(settings, **kw):
    return dataclasses.replace(settings, **kw)
