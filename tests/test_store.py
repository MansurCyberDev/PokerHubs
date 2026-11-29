import asyncio
import json
import sqlite3
from datetime import timedelta

import pytest

from pokerhubs.core.engine import HandEngine
from pokerhubs.db.database import Database, backup_database, restore_database
from pokerhubs.db.migrations import LATEST_VERSION
from pokerhubs.db.store import AlreadySeated, InsufficientChips, Store, StoreError, TableExists, utcnow
from tests.helpers import stacked_deck


async def _players(store, *ids):
    for uid in ids:
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")


async def total_chips(store):
    wallets = await store.db.scalar("SELECT SUM(current_balance) FROM players")
    seats = await store.db.scalar("SELECT COALESCE(SUM(stack), 0) FROM seats WHERE status = 'active'")
    return wallets + seats


async def test_new_player_gets_starting_balance(store):
    p = await store.ensure_player(1, "a", "A")
    assert p["current_balance"] == 1000 and p["language"] == "ru"
    p = await store.ensure_player(1, "b", "B")  # name refresh, no duplicate
    assert p["username"] == "b" and await store.count_players() == 1


async def test_buyin_and_cashout_are_atomic_and_idempotent(store):
    await _players(store, 1)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    seat = await store.sit_down(tid, 1, 400)
    assert (await store.get_player(1))["current_balance"] == 600
    with pytest.raises(AlreadySeated):
        await store.sit_down(tid, 1, 100)
    assert (await store.get_player(1))["current_balance"] == 600  # failed sit rolled back
    assert await store.stand_up(seat.id) == 400
    assert await store.stand_up(seat.id) == 0  # second cash-out does nothing
    assert (await store.get_player(1))["current_balance"] == 1000


async def test_cannot_buy_in_more_than_wallet(store):
    await _players(store, 1)
    tid = await store.create_table(-1, 1, 10, 20, 100, 5000, 9, "ru")
    with pytest.raises(InsufficientChips):
        await store.sit_down(tid, 1, 1500)
    assert await store.seat_of_user(1) is None
    assert (await store.get_player(1))["current_balance"] == 1000


async def test_one_open_table_per_chat(store):
    await _players(store, 1)
    await store.create_table(-5, 1, 10, 20, 100, 2000, 9, "ru")
    with pytest.raises(TableExists):
        await store.create_table(-5, 1, 10, 20, 100, 2000, 9, "ru")


async def _play_tie_hand(store, tid, seats):
    deck = stacked_deck(2, 0, {0: "2c 3d", 1: "4c 5d"}, "Ah Kh Qh Jh Th")
    eng = HandEngine([(s.user_id, "x", s.stack) for s in seats], 0, 10, 20, deck=deck)
    eng.act(seats[0].user_id, "all_in")
    eng.act(seats[1].user_id, "call")
    return eng.result


async def test_complete_hand_applies_once_and_conserves_chips(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    s1 = await store.sit_down(tid, 1, 500)
    s2 = await store.sit_down(tid, 2, 500)
    before = await total_chips(store)
    eng = HandEngine([(1, "a", 500), (2, "b", 500)], 0, 10, 20)
    eng.act(1, "all_in")
    eng.act(2, "call")
    await store.start_hand("h1", tid, 1, [])
    ok = await store.complete_hand("h1", tid, -1, {1: s1.id, 2: s2.id}, eng.result.seats, {"board": []}, 1)
    again = await store.complete_hand("h1", tid, -1, {1: s1.id, 2: s2.id}, eng.result.seats, {"board": []}, 1)
    assert ok is True and again is False
    assert await total_chips(store) == before
    rows = await store.db.fetchall("SELECT * FROM hand_history WHERE hand_id = 'h1'")
    assert len(rows) == 2 and sum(r["amount"] for r in rows) == 0
    stacks = sorted(s.stack for s in await store.active_seats(tid))
    assert stacks in ([0, 1000], [500, 500])


async def test_tie_keeps_both_balances(store):
    """Regression for audit P0-3 at the database level."""
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    seats = [await store.sit_down(tid, 1, 500), await store.sit_down(tid, 2, 500)]
    result = await _play_tie_hand(store, tid, seats)
    await store.start_hand("tie", tid, 1, [])
    await store.complete_hand("tie", tid, -1, {s.user_id: s.id for s in seats}, result.seats, {"board": []}, 1)
    assert [s.stack for s in await store.active_seats(tid)] == [500, 500]
    for s in seats:
        assert await store.stand_up(s.id) == 500
    assert [(await store.get_player(u))["current_balance"] for u in (1, 2)] == [1000, 1000]


async def test_complete_hand_rejects_stale_stacks(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    s1, s2 = await store.sit_down(tid, 1, 500), await store.sit_down(tid, 2, 500)
    eng = HandEngine([(1, "a", 400), (2, "b", 500)], 0, 10, 20)  # wrong start stack for 1
    eng.act(1, "fold")
    await store.start_hand("h", tid, 1, [])
    with pytest.raises(StoreError):
        await store.complete_hand("h", tid, -1, {1: s1.id, 2: s2.id}, eng.result.seats, {}, 1)
    # Whole transaction rolled back: hand still in progress, no history, stacks untouched.
    assert await store.db.scalar("SELECT status FROM hands WHERE id='h'") == "in_progress"
    assert await store.db.scalar("SELECT COUNT(*) FROM hand_history") == 0


async def test_close_table_voids_hand_and_refunds_once(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    await store.sit_down(tid, 1, 300)
    await store.sit_down(tid, 2, 700)
    await store.start_hand("h", tid, 1, [])
    returned = await store.close_table(tid, "test")
    assert returned == {1: 300, 2: 700}
    assert await store.close_table(tid, "test") == {}
    assert await store.db.scalar("SELECT status FROM hands WHERE id='h'") == "voided"
    assert [(await store.get_player(u))["current_balance"] for u in (1, 2)] == [1000, 1000]


async def test_recover_after_restart(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    await store.sit_down(tid, 1, 300)
    await store.start_hand("h", tid, 1, [])
    rec = await store.recover_after_restart()
    assert len(rec) == 1 and rec[0]["returned"] == {1: 300}
    assert await store.recover_after_restart() == []
    assert (await store.get_player(1))["current_balance"] == 1000


async def test_daily_bonus_persisted(store):
    await _players(store, 1)
    now = utcnow()
    assert await store.claim_daily_bonus(1, now) == (True, 500)
    ok, left = await store.claim_daily_bonus(1, now + timedelta(hours=1))
    assert not ok and 0 < left <= 23 * 3600
    assert (await store.claim_daily_bonus(1, now + timedelta(hours=24, seconds=1)))[0]
    assert (await store.get_player(1))["current_balance"] == 2000


async def test_concurrent_bonus_claims_pay_once(store):
    await _players(store, 1)
    now = utcnow()
    results = await asyncio.gather(*(store.claim_daily_bonus(1, now) for _ in range(10)))
    assert sum(1 for ok, _ in results if ok) == 1
    assert (await store.get_player(1))["current_balance"] == 1500


async def test_concurrent_buyins_cannot_overdraw(store):
    await _players(store, 1)
    t1 = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    t2 = await store.create_table(-2, 1, 10, 20, 100, 2000, 9, "ru")
    res = await asyncio.gather(store.sit_down(t1, 1, 800), store.sit_down(t2, 1, 800), return_exceptions=True)
    assert sum(1 for r in res if not isinstance(r, Exception)) == 1
    assert (await store.get_player(1))["current_balance"] == 200


async def test_shop_spends_gold_only(store):
    await _players(store, 1)
    assert await store.buy_cosmetic(1, "table", "red", 100) == "no_gold"
    async with store.db.tx() as conn:
        await conn.execute("UPDATE players SET gold = 120 WHERE user_id = 1")
    assert await store.buy_cosmetic(1, "table", "red", 100) == "bought"
    assert await store.buy_cosmetic(1, "table", "red", 100) == "owned"
    p = await store.get_player(1)
    assert p["gold"] == 20 and p["table_skin"] == "red" and p["current_balance"] == 1000
    assert await store.equip_cosmetic(1, "table", "classic")
    assert not await store.equip_cosmetic(1, "table", "space")


async def test_admin_adjust_is_logged_and_cannot_go_negative(store):
    await _players(store, 1)
    assert await store.admin_grant_chips(999, 1, 250, "refund") == 1250
    with pytest.raises(InsufficientChips):
        await store.admin_grant_chips(999, 1, -5000, "oops")
    log = await store.recent_admin_log()
    assert log[0]["action"] == "adjust_chips"


async def test_issue_reply_only_once(store):
    await _players(store, 1)
    iid = await store.create_issue(1, "u", "U", "<b>bug</b>")
    assert await store.reply_issue(iid, 999, "fixed")
    assert await store.reply_issue(iid, 999, "again") is None


async def test_ban_unban(store):
    await _players(store, 1)
    assert await store.ban(1, "spam", 999)
    assert await store.is_banned(1)
    assert await store.unban(1, 999)
    assert not await store.is_banned(1)


async def test_ledger_explains_every_wallet(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 1, 10, 20, 100, 2000, 9, "ru")
    s = await store.sit_down(tid, 1, 300)
    await store.claim_daily_bonus(2)
    await store.stand_up(s.id)
    audit = await store.chip_audit()
    assert audit["mismatched"] == []
    assert audit["negative_balances"] == 0
    assert audit["seat_mismatch"] == 0
    assert audit["ok"]


def _legacy_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE players (user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            games_played INTEGER DEFAULT 0, games_won INTEGER DEFAULT 0, total_winnings INTEGER DEFAULT 0,
            biggest_win INTEGER DEFAULT 0, current_balance INTEGER DEFAULT 1000, gold INTEGER DEFAULT 0,
            card_skin TEXT DEFAULT 'classic', owned_skins TEXT DEFAULT '["classic"]', table_skin TEXT DEFAULT 'classic',
            owned_table_skins TEXT DEFAULT '["classic"]', language TEXT DEFAULT 'ru', last_bonus TEXT,
            luck_multiplier INTEGER DEFAULT 0);
        CREATE TABLE hand_history (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, user_id INTEGER,
            hand_data TEXT, result TEXT, amount INTEGER, timestamp TEXT);
        CREATE TABLE kaspi_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
            first_name TEXT, item_type TEXT, item_id TEXT, amount_kzt INTEGER, amount_item INTEGER,
            status TEXT DEFAULT 'pending', receipt_photo_id TEXT, admin_comment TEXT, created_at TEXT,
            processed_at TEXT, processed_by INTEGER);
        CREATE TABLE issue_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT,
            first_name TEXT, message TEXT, status TEXT DEFAULT 'pending', admin_reply TEXT, created_at TEXT,
            replied_at TEXT, replied_by INTEGER);
        CREATE TABLE banned_users (user_id INTEGER PRIMARY KEY, reason TEXT, banned_by INTEGER,
            banned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE ad_cooldowns (user_id INTEGER PRIMARY KEY, last_watched_at TIMESTAMP);
        INSERT INTO players (user_id, username, first_name, current_balance, gold, language, luck_multiplier, owned_skins)
            VALUES (10, 'alice', 'Alice', 7350, 40, 'en', 100, '["classic","ornate"]'),
                   (11, 'bob', 'Bob', -20, 0, 'xx', 0, '["classic"]');
        INSERT INTO kaspi_payments (user_id, item_type, amount_kzt, status) VALUES (10, 'chips', 100, 'approved');
        INSERT INTO issue_messages (user_id, message) VALUES (11, 'hi');
        """
    )
    conn.commit()
    conn.close()


async def test_migration_from_legacy_keeps_data_and_drops_luck(tmp_path):
    path = tmp_path / "legacy.db"
    _legacy_db(path)
    db = await Database(path).connect()
    try:
        assert await db.scalar("PRAGMA user_version") == LATEST_VERSION
        alice = await db.fetchone("SELECT * FROM players WHERE user_id = 10")
        bob = await db.fetchone("SELECT * FROM players WHERE user_id = 11")
        assert "luck_multiplier" not in alice
        assert alice["current_balance"] == 7350 and alice["gold"] == 40 and alice["language"] == "en"
        assert json.loads(alice["owned_skins"]) == ["classic", "ornate"]
        assert bob["current_balance"] == 0 and bob["language"] == "ru"  # repaired invalid values
        assert await db.scalar("SELECT COUNT(*) FROM kaspi_payments") == 1  # archived, untouched
        assert await db.scalar("SELECT COUNT(*) FROM issue_messages") == 1
        audit = await Store(db).chip_audit()  # opening balances recorded in the ledger
        assert audit["ok"], audit
        with pytest.raises(sqlite3.IntegrityError):
            await db.conn.execute("UPDATE players SET current_balance = -1 WHERE user_id = 10")
    finally:
        await db.close()
    # Re-opening is a no-op.
    db = await Database(path).connect()
    assert await db.scalar("SELECT COUNT(*) FROM players") == 2
    await db.close()


async def test_backup_and_restore_roundtrip(tmp_path, store, settings):
    await _players(store, 1)
    dest = backup_database(settings.db_path, tmp_path / "b" / "snap.db")
    await store.admin_grant_chips(999, 1, 5, "after backup")
    await store.db.close()
    restore_database(dest, settings.db_path)
    db = await Database(settings.db_path).connect()
    assert await db.scalar("SELECT current_balance FROM players WHERE user_id = 1") == 1000
    await db.close()
    store.db._conn = None  # fixture teardown closes nothing


async def test_restore_rejects_corrupt_backup(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a database")
    with pytest.raises(Exception):
        restore_database(bad, tmp_path / "x.db")
