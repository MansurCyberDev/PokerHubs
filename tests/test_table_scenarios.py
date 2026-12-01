"""Table scenarios with real players' habits: leaving at odd moments, joining
mid-hand, racing for seats, spamming buttons, and long random sessions."""

import asyncio
import random

import pytest

import pokerhubs.services.tables as tables_mod
from pokerhubs.core.engine import Action
from pokerhubs.services.tables import TableManager, UserError
from tests.conftest import GROUP, settle, user, with_settings
from tests.helpers import stacked_deck
from tests.test_tables import _current, _do, _press, _seat, _start, total_chips


def legal_codes(session):
    eng = session.engine
    return eng.legal(eng.current).actions


async def play_out(manager, notifier, session, prefer=("k", "c")):
    while session.in_hand:
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, prefer=list(prefer)))
    await settle(manager)


# ------------------------------------------------------------------ leaving
async def test_leave_on_own_turn_when_check_is_free(manager, store, notifier):
    """Big blind leaves while they could check: they fold, the hand goes on, chips come back."""
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    eng = session.engine
    bb = eng.seats[eng.bb_index].user_id
    while _current(session) != bb:
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, prefer=["c"]))
    assert Action.CHECK in legal_codes(session)
    assert await manager.leave(bb) == "after_hand"
    assert eng.seats[eng.seat_of(bb)].folded
    await play_out(manager, notifier, session)
    assert bb not in session.seats
    assert (await store.get_player(bb))["current_balance"] == 1000 - 20
    assert (await store.chip_audit())["ok"]


async def test_leave_postflop_when_checked_to_heads_up(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    first = _current(session)
    await _do(manager, first, _press(notifier, first, prefer=["c"]))
    second = _current(session)
    await _do(manager, second, _press(notifier, second, prefer=["k"]))
    on_turn = _current(session)
    assert await manager.leave(on_turn) == "after_hand"
    await settle(manager)
    assert on_turn not in session.seats
    assert await total_chips(store, [1, 2]) == 2000


async def test_ban_on_own_turn_with_free_check(manager, store, notifier):
    """An admin bans a player while it is their turn and they could check."""
    from pokerhubs.bot.context import App
    from tests.test_bot import cmd
    app = App(settings=manager.settings, store=store, tables=manager, notifier=notifier, bot_username="b")
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    first = _current(session)
    await _do(manager, first, _press(notifier, first, prefer=["c"]))
    target = _current(session)
    r = await cmd(app, 999, f"/ban {target} cheating")
    assert "ошибка" not in r.last_text.lower() and "error" not in r.last_text.lower()
    assert await store.is_banned(target)
    await settle(manager)
    assert target not in session.seats
    assert await store.db.scalar("SELECT COUNT(*) FROM app_errors") == 0


async def test_everyone_but_one_leaves_mid_hand(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3, 4], buyin=500)
    await _start(manager, session)
    for uid in (2, 3, 4):
        await manager.leave(uid)
    await settle(manager)
    assert list(session.seats) == [1] and not session.in_hand
    assert await total_chips(store, [1, 2, 3, 4]) == 4000
    assert (await store.chip_audit())["ok"]


async def test_leave_twice_is_harmless(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    leaver = next(s.user_id for s in session.engine.seats if s.user_id != _current(session))
    assert await manager.leave(leaver) == "after_hand"
    assert await manager.leave(leaver) == "after_hand"
    await play_out(manager, notifier, session)
    with pytest.raises(UserError):
        await manager.leave(leaver)
    assert await total_chips(store, [1, 2, 3]) == 3000


# ------------------------------------------------------------------ dealer button
async def test_button_moves_to_next_seat_when_button_player_leaves(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3, 4], buyin=500)
    session.button_user = 1  # the first hand's button is the next seat: player 2
    await _start(manager, session)
    seat_no = {s.user_id: s.seat_no for s in session.seats.values()}
    button_uid = session.button_user
    assert button_uid == 2
    # The button leaves during the hand; the next hand's button is the next seat clockwise.
    await manager.leave(button_uid)
    await play_out(manager, notifier, session)
    assert session.in_hand
    expected = min((s for s in session.seats.values() if s.seat_no > seat_no[button_uid]),
                   key=lambda s: s.seat_no, default=min(session.seats.values(), key=lambda s: s.seat_no))
    assert session.button_user == expected.user_id == 3


async def test_button_visits_every_player(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3, 4], buyin=1000)
    await _start(manager, session)
    seen = []
    for _ in range(8):
        seen.append(session.button_user)
        await play_out(manager, notifier, session, prefer=("k", "c"))
    assert set(seen) == {1, 2, 3, 4}
    # strictly clockwise: consecutive buttons are neighbours in seat order
    order = [s.user_id for s in session.ordered_seats()]
    for a, b in zip(seen, seen[1:]):
        assert order.index(b) == (order.index(a) + 1) % 4


# ------------------------------------------------------------------ joining
async def test_join_mid_hand_waits_for_next_hand(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    await store.ensure_player(3, "u3", "P3")
    await manager.join(session.table_id, user(3), 500)
    assert 3 not in [s.user_id for s in session.engine.seats]
    assert await manager.show_state(3)  # "waiting for the next hand"
    await play_out(manager, notifier, session)
    assert 3 in [s.user_id for s in session.engine.seats]


async def test_two_players_race_for_the_last_seat(manager, store, notifier):
    session = await _seat(manager, store, [1], buyin=500)
    session.max_seats = 2
    for uid in (2, 3):
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")
    res = await asyncio.gather(manager.join(session.table_id, user(2), 500),
                               manager.join(session.table_id, user(3), 500), return_exceptions=True)
    errors = [r for r in res if isinstance(r, UserError)]
    assert len(errors) == 1 and errors[0].key == "table.full"
    assert len(session.seats) == 2
    assert await total_chips(store, [1, 2, 3]) == 3000


async def test_same_player_cannot_sit_at_two_tables(manager, store, notifier):
    for uid in (1, 2):
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")
    a = await manager.create_table(GROUP, user(1), "ru")
    b = await manager.create_table(GROUP - 1, user(2), "ru")
    await manager.join(a.table_id, user(1), 400)
    with pytest.raises(UserError) as e:
        await manager.join(b.table_id, user(1), 400)
    assert e.value.key == "table.seated_elsewhere"
    assert (await store.get_player(1))["current_balance"] == 600


async def test_same_player_double_join_race(manager, store, notifier):
    await store.ensure_player(1, "u1", "P1")
    session = await manager.create_table(GROUP, user(1), "ru")
    res = await asyncio.gather(*(manager.join(session.table_id, user(1), 400) for _ in range(5)),
                               return_exceptions=True)
    assert sum(1 for r in res if not isinstance(r, Exception)) == 1
    assert (await store.get_player(1))["current_balance"] == 600


@pytest.mark.parametrize("amount", [0, 1, 199, 2001, 10**12])
async def test_forged_buyin_amounts_refused(manager, store, amount):
    session = await _seat(manager, store, [1])
    await store.ensure_player(2, "u2", "P2")
    with pytest.raises(UserError):
        await manager.join(session.table_id, user(2), amount)
    assert (await store.get_player(2))["current_balance"] == 1000


async def test_join_closed_table(manager, store):
    session = await _seat(manager, store, [1])
    await manager.end_table(session.table_id, 1)
    await store.ensure_player(2, "u2", "P2")
    with pytest.raises(UserError) as e:
        await manager.join(session.table_id, user(2), 400)
    assert e.value.key == "error.table_gone"


# ------------------------------------------------------------------ buttons
async def test_everyone_presses_at_once_only_current_counts(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3, 4], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    parts = _press(notifier, uid, prefer=["c"])
    res = await asyncio.gather(*(_do(manager, u, parts) for u in (1, 2, 3, 4)), return_exceptions=True)
    ok = [r for r in res if not isinstance(r, Exception)]
    assert len(ok) == 1
    assert all(isinstance(r, UserError) for r in res if isinstance(r, Exception))


async def test_button_from_previous_hand_is_outdated(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    old = _press(notifier, uid, prefer=["f", "k"])
    await play_out(manager, notifier, session, prefer=("f", "k"))
    assert session.hand_no == 2
    with pytest.raises(UserError) as e:
        await _do(manager, uid, old)
    assert e.value.key == "error.outdated"


@pytest.mark.parametrize("code", ["z", "", "rr", "F"])
async def test_unknown_action_code(manager, store, notifier, code):
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    with pytest.raises(UserError):
        await manager.act(uid, session.table_id, session.hand_no, session.seq, code)
    assert session.in_hand


async def test_raise_button_with_forged_amount(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    for amount in (1, 10**9):
        with pytest.raises(UserError) as e:
            await manager.act(uid, session.table_id, session.hand_no, session.seq, "r", amount)
        assert e.value.key == "turn.illegal"
    assert session.engine.seats[session.engine.seat_of(uid)].bet <= 20


async def test_check_button_when_facing_bet(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    with pytest.raises(UserError) as e:
        await manager.act(uid, session.table_id, session.hand_no, session.seq, "k")
    assert e.value.key == "turn.illegal"


async def test_custom_amount_typed_after_turn_moved_on(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=1000)
    await _start(manager, session)
    uid = _current(session)
    await _do(manager, uid, _press(notifier, uid, prefer=["x"]))
    await _do(manager, uid, _press(notifier, uid, prefer=["c"]))  # changed their mind and called
    assert not await manager.custom_amount(uid, 100)  # the late number is not a raise


async def test_custom_amount_all_in_exact_max(manager, store, notifier):
    session = await _seat(manager, store, [1, 2], buyin=1000)
    await _start(manager, session)
    uid = _current(session)
    await _do(manager, uid, _press(notifier, uid, prefer=["x"]))
    assert await manager.custom_amount(uid, 1000)
    assert session.engine is None or session.engine.seats[session.engine.seat_of(uid)].all_in


async def test_action_buttons_never_offer_illegal_amounts(manager, store, notifier):
    rng = random.Random(11)
    session = await _seat(manager, store, [1, 2, 3], buyin=400)
    await _start(manager, session)
    for _ in range(60):
        if not session.in_hand:
            await settle(manager)
            if not session.in_hand:
                break
        eng = session.engine
        uid = _current(session)
        legal = eng.legal(eng.current)
        for row in notifier.last_buttons(uid):
            for _label, data in row:
                if not data.startswith("g:"):
                    continue
                parts = data.split(":")
                if parts[4] == "r":
                    assert legal.min_raise_to <= int(parts[5]) <= legal.max_raise_to
                assert len(data.encode()) <= 64  # Telegram callback_data limit
        await _do(manager, uid, _press(notifier, uid, rng=rng))
        await settle(manager)


# ------------------------------------------------------------------ timers
async def test_press_and_timeout_race_applies_once(store, notifier, settings):
    mgr = TableManager(store, notifier, with_settings(settings, turn_seconds=0, pause_between_hands=3600))
    try:
        session = await _seat(mgr, store, [1, 2], buyin=500)
        await _start(mgr, session)
        uid = _current(session)
        parts = _press(notifier, uid, prefer=["c"])
        try:
            await _do(mgr, uid, parts)
        except UserError as exc:
            assert exc.key == "error.outdated"  # the timer was faster
        await asyncio.sleep(0.2)
        assert await total_chips(store, [1, 2]) == 1000 * 2
        assert (await store.chip_audit())["ok"]
    finally:
        for s in list(mgr.sessions.values()):
            async with s.lock:
                await mgr._close(s, "test", "table.closed_creator")


async def test_idle_lobby_closes_and_refunds(store, notifier, settings):
    mgr = TableManager(store, notifier, with_settings(settings, lobby_seconds=0))
    session = await _seat(mgr, store, [1, 2], buyin=500)
    mgr.settings = with_settings(settings, lobby_seconds=1)
    mgr._arm_idle(session)
    mgr.settings = with_settings(settings, lobby_seconds=0)
    session.idle_task.cancel()
    # run the idle body directly with a tiny sleep
    async with session.lock:
        await mgr._close(session, "idle", announce_key="table.closed_idle")
    assert session.status == "closed"
    assert await total_chips(store, [1, 2]) == 2000


# ------------------------------------------------------------------ scripted hands
async def test_scripted_all_in_showdown_moves_exact_chips(manager, store, notifier, monkeypatch):
    real = tables_mod.HandEngine

    def scripted(players, button, sb, bb, deck=None):
        holes = {(button + 1) % len(players): "As Ah", (button + 2) % len(players): "Ks Kh"}
        return real(players, button, sb, bb, deck=stacked_deck(len(players), button, holes, "2c 7d 9s 3h 4d"))

    monkeypatch.setattr(tables_mod, "HandEngine", scripted)
    session = await _seat(manager, store, [1, 2], buyin=400)
    await _start(manager, session)
    eng = session.engine
    aces = eng.seats[(eng.button + 1) % 2].user_id
    kings = eng.seats[eng.button].user_id
    first = _current(session)
    await _do(manager, first, _press(notifier, first, prefer=["a"]))
    second = _current(session)
    await _do(manager, second, _press(notifier, second, prefer=["c", "a"]))
    await settle(manager)
    assert kings not in session.seats  # busted and stood up
    assert (await store.get_player(kings))["current_balance"] == 600
    assert session.seats[aces].stack == 800
    assert (await store.get_player(aces))["gold"] >= 5  # a win also gives gold
    assert (await store.chip_audit())["ok"]


# ------------------------------------------------------------------ long random sessions
@pytest.mark.parametrize("seed", range(4))
async def test_long_random_session_with_comings_and_goings(manager, store, notifier, seed):
    """Random actions incl. all-ins, players leave and rejoin; nothing is lost or created."""
    rng = random.Random(seed)
    uids = [1, 2, 3, 4, 5, 6]
    for u in uids:
        await store.ensure_player(u, f"u{u}", f"P{u}")
    session = await manager.create_table(GROUP, user(1), "ru")
    for u in uids[:4]:
        await manager.join(session.table_id, user(u), rng.choice([400, 600, 1000]))
    await _start(manager, session)
    for _step in range(250):
        await settle(manager)
        if session.status != "running":
            break
        roll = rng.random()
        if roll < 0.04:  # someone leaves
            seated = list(session.seats)
            if seated:
                await manager.leave(rng.choice(seated))
            continue
        if roll < 0.08:  # someone (re)joins
            free = [u for u in uids if u not in manager.by_user]
            if free:
                u = rng.choice(free)
                bal = (await store.get_player(u))["current_balance"]
                if bal >= session.min_buyin:
                    await manager.join(session.table_id, user(u), min(bal, session.max_buyin))
            continue
        if not session.in_hand:
            continue
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, rng=rng))
    await settle(manager)
    total = await total_chips(store, uids)
    assert total == 1000 * len(uids)
    audit = await store.chip_audit()
    assert audit["ok"], audit
    assert await store.db.scalar("SELECT COUNT(*) FROM app_errors") == 0
    await manager.end_table(session.table_id, 1, is_admin=True) if session.status != "closed" else None
    assert await total_chips(store, uids) == 1000 * len(uids)
    assert await store.db.scalar("SELECT COALESCE(SUM(stack),0) FROM seats WHERE status='active'") == 0


# ------------------------------------------------------------------ away players
async def _timeout_now(mgr, session):
    """Run the current player's turn timeout now (as if the time ran out)."""
    async with session.lock:
        await mgr._turn_timed_out(session, session.hand_no, session.seq)
    await settle(mgr)


async def test_two_timeouts_in_a_row_stand_the_player_up(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    away = _current(session)
    await _timeout_now(manager, session)  # first timeout: normal auto check/fold
    assert session.seats[away].timeouts == 1 and not session.seats[away].leaving
    while session.in_hand or session.hand_no < 2:
        if not session.in_hand:
            await settle(manager)
            continue
        uid = _current(session)
        if uid == away:
            break
        await _do(manager, uid, _press(notifier, uid, prefer=["k", "c"]))
        await settle(manager)
    assert _current(session) == away
    await _timeout_now(manager, session)  # second timeout in a row: folded and stood up after the hand
    eng = session.engine
    if eng is not None and session.in_hand and away in [s.user_id for s in eng.seats]:
        assert eng.seats[eng.seat_of(away)].folded
    while session.in_hand and away in session.seats:
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, prefer=["k", "c"]))
        await settle(manager)
    await settle(manager)
    assert away not in session.seats and away not in manager.by_user
    assert any("дважды подряд" in m.get("text", "") for m in notifier.to(GROUP))
    assert await total_chips(store, [1, 2, 3]) == 3000
    assert (await store.chip_audit())["ok"]


async def test_acting_resets_the_timeout_count(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    uid = _current(session)
    session.seats[uid].timeouts = 1
    await _do(manager, uid, _press(notifier, uid, prefer=["c", "k"]))
    assert session.seats[uid].timeouts == 0


async def test_timeout_when_check_is_free_still_stands_up_away_player(manager, store, notifier):
    session = await _seat(manager, store, [1, 2, 3], buyin=500)
    await _start(manager, session)
    eng = session.engine
    bb = eng.seats[eng.bb_index].user_id
    while _current(session) != bb:
        uid = _current(session)
        await _do(manager, uid, _press(notifier, uid, prefer=["c"]))
    session.seats[bb].timeouts = 1  # already missed a turn before
    await _timeout_now(manager, session)
    assert eng.seats[eng.seat_of(bb)].folded
    await play_out(manager, notifier, session)
    assert bb not in session.seats
    assert (await store.get_player(bb))["current_balance"] == 1000 - 20
