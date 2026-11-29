"""Service-level end-to-end tests of persistent tables (Telegram mocked by RecordingNotifier)."""

import asyncio
import random

import pytest

from pokerhubs.services.tables import TableManager, UserError
from tests.conftest import GROUP, settle, user, with_settings


async def _seat(manager, store, uids, buyin=400):
    for uid in uids:
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")
    session = await manager.create_table(GROUP, user(uids[0]), "ru")
    for uid in uids:
        await manager.join(session.table_id, user(uid), buyin)
    return session


async def _start(manager, session):
    await manager.request_start(session.table_id, session.creator_id)
    await manager.confirm_start(session.table_id, session.creator_id)


def _current(session):
    eng = session.engine
    return eng.seats[eng.current].user_id


def _press(notifier, uid, prefer=None, rng=None):
    """Find the latest action buttons sent to ``uid`` and choose one."""
    rows = notifier.last_buttons(uid)
    flat = [b for row in rows for b in row if b[1].startswith("g:")]
    if prefer:
        for code in prefer:
            for label, data in flat:
                parts = data.split(":")
                if parts[4] == code:
                    return parts
    label, data = (rng or random).choice([b for b in flat if b[1].split(":")[4] != "x"])
    return data.split(":")


async def _do(manager, uid, parts):
    _, tid, hand_no, seq, code, *rest = parts
    return await manager.act(uid, int(tid), int(hand_no), int(seq), code, int(rest[0]) if rest else 0)


async def total_chips(store, uids):
    wallets = 0
    for u in uids:
        wallets += (await store.get_player(u))["current_balance"]
    seats = await store.db.scalar("SELECT COALESCE(SUM(stack),0) FROM seats WHERE status='active'")
    return wallets + seats


async def test_lobby_requires_two_and_creator_confirmation(manager, store, notifier):
    session = await _seat(manager, store, [1])
    with pytest.raises(UserError) as e:
        await manager.request_start(session.table_id, 1)
    assert e.value.key == "table.need_two"
    await store.ensure_player(2, "u2", "P2")
    await manager.join(session.table_id, user(2), 400)
    with pytest.raises(UserError):
        await manager.request_start(session.table_id, 2)  # not the creator
    await manager.request_start(session.table_id, 1)
    assert session.confirming and session.status == "lobby"
    await manager.confirm_start(session.table_id, 1)
    assert session.status == "running" and session.in_hand


async def test_buyin_is_chosen_not_whole_balance(manager, store):
    session = await _seat(manager, store, [1, 2], buyin=400)
    assert (await store.get_player(1))["current_balance"] == 600
    assert session.seats[1].stack == 400


async def test_join_refused_without_dm(manager, store, notifier):
    session = await _seat(manager, store, [1])
    await store.ensure_player(5, "u5", "P5")
    notifier.unreachable.add(5)
    with pytest.raises(UserError) as e:
        await manager.join(session.table_id, user(5), 400)
    assert e.value.key == "table.open_dm_first"
    assert (await store.get_player(5))["current_balance"] == 1000


async def test_join_validation(manager, store):
    session = await _seat(manager, store, [1])
    with pytest.raises(UserError):
        await manager.join(session.table_id, user(1), 400)  # already seated
    await store.ensure_player(2, "u2", "P2")
    with pytest.raises(UserError):
        await manager.join(session.table_id, user(2), 50)  # below min buy-in
    with pytest.raises(UserError):
        await manager.join(session.table_id, user(2), 2000)  # more than wallet
    with pytest.raises(UserError):
        await manager.create_table(GROUP, user(2), "ru")  # one table per chat


async def test_ten_consecutive_hands_without_new_lobby(manager, store, notifier):
    uids = [1, 2, 3]
    session = await _seat(manager, store, uids, buyin=1000)
    before = await total_chips(store, uids)
    await _start(manager, session)
    rng = random.Random(7)
    buttons_seen = []
    while session.hand_no <= 10 and session.status == "running":
        if not session.in_hand:
            await settle(manager)
            if not session.in_hand:
                break
            continue
        if session.engine.seats[session.engine.button].user_id not in buttons_seen[-1:]:
            buttons_seen.append(session.engine.seats[session.engine.button].user_id)
        uid = _current(session)
        # mostly check/call, sometimes the smallest raise or a fold; never all-in, so nobody
        # busts and the session really plays 10 hands whatever the (truly random) deck is
        roll = rng.random()
        prefer = ["c", "k"] if roll < 0.75 else (["r", "c", "k"] if roll < 0.9 else ["f", "k"])
        await _do(manager, uid, _press(notifier, uid, prefer=prefer, rng=rng))
        await settle(manager)
        if session.hand_no == 11:
            break
    complete = await store.db.scalar("SELECT COUNT(*) FROM hands WHERE status='complete' AND table_id=?", (session.table_id,))
    assert complete >= 10
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables") == 1  # one lobby for the whole session
    assert await store.db.scalar("SELECT COUNT(DISTINCT hand_id) FROM hand_history") == complete
    assert await total_chips(store, uids) == before
    assert (await store.chip_audit())["ok"]
    assert len(set(buttons_seen)) >= 2  # dealer button rotates


async def test_split_pot_end_to_end_keeps_balances(manager, store, notifier, monkeypatch):
    import pokerhubs.services.tables as tables_mod
    from tests.helpers import stacked_deck

    real = tables_mod.HandEngine

    def rigged_for_test(players, button, sb, bb, deck=None):
        return real(players, button, sb, bb, deck=stacked_deck(len(players), button, {0: "2c 3d", 1: "4c 5d"}, "Ah Kh Qh Jh Th"))

    monkeypatch.setattr(tables_mod, "HandEngine", rigged_for_test)
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    first = _current(session)
    await _do(manager, first, _press(notifier, first, prefer=["a"]))
    second = _current(session)
    await _do(manager, second, _press(notifier, second, prefer=["c", "a"]))
    assert not session.in_hand
    assert [s.stack for s in session.ordered_seats()] == [400, 400]
    rows = await store.db.fetchall("SELECT amount, result FROM hand_history")
    assert [r["amount"] for r in rows] == [0, 0]


async def test_outdated_and_foreign_buttons_rejected(manager, store, notifier):
    session = await _seat(manager, store, [1, 2])
    await _start(manager, session)
    uid = _current(session)
    other = 2 if uid == 1 else 1
    parts = _press(notifier, uid, prefer=["c"])
    with pytest.raises(UserError) as e:
        await _do(manager, other, parts)
    assert e.value.key == "turn.not_yours"
    await _do(manager, uid, parts)
    with pytest.raises(UserError) as e:
        await _do(manager, uid, parts)  # same button pressed twice
    assert e.value.key == "error.outdated"
    with pytest.raises(UserError):
        await manager.act(uid, 9999, 1, 0, "f")


async def test_double_press_race_applies_once(manager, store, notifier):
    session = await _seat(manager, store, [1, 2])
    await _start(manager, session)
    uid = _current(session)
    parts = _press(notifier, uid, prefer=["c"])
    res = await asyncio.gather(_do(manager, uid, parts), _do(manager, uid, parts), return_exceptions=True)
    assert sum(1 for r in res if isinstance(r, UserError)) == 1


async def test_timeout_auto_folds_and_hand_continues(store, notifier, settings):
    mgr = TableManager(store, notifier, with_settings(settings, turn_seconds=0))
    try:
        session = await _seat(mgr, store, [1, 2])
        await _start(mgr, session)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while session.hand_no < 2 and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert session.hand_no >= 2  # first hand ended on the timer, next started
        assert any("Авто" in m["text"] or "auto" in m["text"].lower() for m in notifier.to(GROUP) if m.get("text"))
    finally:
        for s in list(mgr.sessions.values()):
            async with s.lock:
                await mgr._close(s, "test", "table.closed_creator")


async def test_leave_mid_hand_folds_and_cashes_out_after_hand(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    eng = session.engine
    leaver = next(s.user_id for s in eng.seats if s.user_id != _current(session))
    assert await manager.leave(leaver) == "after_hand"
    assert eng.seats[eng.seat_of(leaver)].folded
    while session.in_hand:
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, prefer=["k", "c"]))
    assert leaver not in session.seats
    wallet = (await store.get_player(leaver))["current_balance"]
    assert wallet in (1000, 990, 980)  # got back the stack minus any blind posted
    await settle(manager)


async def test_leave_in_lobby_returns_buyin(manager, store):
    await _seat(manager, store, [1, 2])
    assert await manager.leave(2) == "now"
    assert (await store.get_player(2))["current_balance"] == 1000
    with pytest.raises(UserError):
        await manager.leave(2)


async def test_busted_player_stands_up_and_table_waits(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    first = _current(session)
    await _do(manager, first, _press(notifier, first, prefer=["a"]))
    second = _current(session)
    await _do(manager, second, _press(notifier, second, prefer=["c", "a"]))
    await settle(manager)
    if len(session.seats) == 1:  # someone busted: table waits for players instead of closing
        assert session.status == "running" and not session.in_hand
        assert any("Ждём" in m["text"] or "Waiting" in m["text"] for m in notifier.to(GROUP))
        await store.ensure_player(3, "u3", "P3")
        await manager.join(session.table_id, user(3), 400)
        await settle(manager)
        assert session.in_hand  # new player joined between hands -> next hand starts


async def test_end_table_refunds_and_posts_results(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    with pytest.raises(UserError):
        await manager.end_table(session.table_id, 2)  # not creator
    await manager.end_table(session.table_id, 1)
    assert session.status == "closed" and not manager.sessions
    total = 0
    for u in (1, 2):
        total += (await store.get_player(u))["current_balance"]
    assert total == 2000  # running hand voided, stacks returned
    assert any("Итоги" in m["text"] for m in notifier.to(GROUP))


async def test_admin_can_stop_table(manager, store):
    session = await _seat(manager, store, [1, 2])
    await manager.end_table(session.table_id, 999, is_admin=True)
    assert session.status == "closed"


async def test_restart_recovery_refunds_and_notifies(manager, store, notifier, settings):
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    # Simulate a crash: a fresh manager over the same database.
    fresh_notifier = type(notifier)()
    fresh = TableManager(store, fresh_notifier, settings)
    recovered = await fresh.recover()
    assert len(recovered) == 1
    assert [(await store.get_player(u))["current_balance"] for u in (1, 2)] == [1000, 1000]
    assert fresh_notifier.to(GROUP) and fresh_notifier.to(1) and fresh_notifier.to(2)
    assert await fresh.recover() == []  # no double refund
    for task in (session.timer, session.next_hand_task):
        if task:
            task.cancel()


async def test_graceful_shutdown(manager, store):
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    await manager.shutdown()
    assert [(await store.get_player(u))["current_balance"] for u in (1, 2)] == [1000, 1000]


async def test_custom_amount_flow(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=1000)
    await _start(manager, session)
    uid = _current(session)
    await _do(manager, uid, _press(notifier, uid, prefer=["x"]))
    assert not await manager.custom_amount(2 if uid == 1 else 1, 100)
    assert await manager.custom_amount(uid, 5)  # out of range -> message, still consumed
    assert session.engine.seats[session.engine.seat_of(uid)].bet < 100
    assert await manager.custom_amount(uid, 100)
    assert session.engine.current_bet == 100


async def test_lobby_settings_cycle(manager, store):
    session = await _seat(manager, store, [1])
    await manager.change_setting(session.table_id, 1, "blinds")
    assert (session.small_blind, session.big_blind) == (25, 50)
    assert 1 not in session.seats  # 400 no longer fits 1000..5000 -> refunded
    assert (await store.get_player(1))["current_balance"] == 1000
    await manager.change_setting(session.table_id, 1, "seats")
    assert 2 <= session.max_seats <= 9


async def test_html_in_names_is_escaped(manager, store, notifier):
    await store.ensure_player(1, "x", "<b>Evil</b>&")
    session = await manager.create_table(GROUP, user(1, "<b>Evil</b>&"), "ru")
    await manager.join(session.table_id, user(1, "<b>Evil</b>&"), 400)
    assert all("<b>Evil</b>" not in m.get("text", "") for m in notifier.to(GROUP))
    assert any("&lt;b&gt;Evil&lt;/b&gt;&amp;" in m.get("text", "") for m in notifier.to(GROUP))


async def test_show_state_resends_buttons(manager, store, notifier):
    session = await _seat(manager, store, [1, 2])
    await _start(manager, session)
    uid = _current(session)
    assert await manager.show_state(uid)
    assert notifier.last_buttons(uid)
    assert not await manager.show_state(77)
