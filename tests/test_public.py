"""Public matchmaking tables played in DMs: queue, seating, privacy, failures, reports, migration."""

import asyncio

import aiosqlite
import pytest
import pytest_asyncio

from pokerhubs.bot.context import App
from pokerhubs.core.cards import format_cards
from pokerhubs.core.engine import Action
from pokerhubs.db.database import Database
from pokerhubs.db.migrations import LATEST_VERSION, MIGRATIONS
from pokerhubs.db.store import AlreadySeated, Store
from pokerhubs.i18n import t
from pokerhubs.services.public import CONSENT_VERSION, PublicTables, buyin_for
from pokerhubs.services.tables import TableManager, UserError
from tests.conftest import GROUP, settle, user, with_settings
from tests.test_bot import cmd, press

START = 1000  # starting balance in the test settings


@pytest_asyncio.fixture
async def public(manager, store, notifier, settings):
    svc = PublicTables(manager, store, notifier, settings)
    yield svc
    await svc.stop()


@pytest_asyncio.fixture
async def app(store, manager, notifier, settings, public):
    return App(settings=settings, store=store, tables=manager, notifier=notifier, bot_username="PokerHubsTestBot")


async def ready(store, *uids):
    for uid in uids:
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")
        await store.give_consent(uid, CONSENT_VERSION)


async def settle_all(manager):
    """settle() plus the matchmaking fill tasks."""
    for _ in range(100):
        await settle(manager)
        pending = [x for x in manager.public._fill_tasks.values() if not x.done()]
        if not pending:
            await settle(manager)
            if not [x for x in manager.public._fill_tasks.values() if not x.done()]:
                return
        await asyncio.gather(*pending, return_exceptions=True)


async def act_once(manager, session):
    eng = session.engine
    uid = eng.seats[eng.current].user_id
    code = "k" if Action.CHECK in eng.legal(eng.current).actions else "c"
    await manager.act(uid, session.table_id, session.hand_no, session.seq, code)
    return uid


async def play_hand(manager, session):
    hand = session.hand_no
    while session.in_hand and session.hand_no == hand:
        await act_once(manager, session)
    await settle_all(manager)


async def invariants(store, uids):
    audit = await store.chip_audit()
    assert audit["ok"], audit
    wallets = 0
    for uid in uids:
        wallets += (await store.get_player(uid))["current_balance"]
    seats = await store.db.scalar("SELECT COALESCE(SUM(stack), 0) FROM seats WHERE status = 'active'")
    assert wallets + seats == START * len(uids)


async def open_table(manager, public, store, uids, lobby="ru", stake="low"):
    await ready(store, *uids)
    for uid in uids:
        await public.quick_seat(user(uid), lobby, stake)
    await settle_all(manager)
    session = manager.session_for_user(uids[0])
    assert session is not None and session.public
    return session


# ------------------------------------------------------------------ matchmaking
async def test_one_player_waits_and_no_empty_table_is_created(manager, public, store):
    await ready(store, 1)
    assert await public.quick_seat(user(1), "ru", "low") == ("queued", 1)
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables") == 0
    assert (await store.get_player(1))["current_balance"] == START  # nothing charged while waiting


async def test_two_compatible_players_sit_at_exactly_one_table_and_play(manager, public, store, notifier):
    await ready(store, 1, 2)
    assert (await public.quick_seat(user(1), "ru", "low"))[0] == "queued"
    outcome, table_id = await public.quick_seat(user(2), "ru", "low")
    assert outcome == "seated"
    await settle_all(manager)
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables WHERE kind = 'public'") == 1
    session = manager.sessions[table_id]
    assert session.public and session.chat_id == 0 and set(session.seats) == {1, 2}
    assert session.in_hand and session.hand_no == 1
    buyin = buyin_for(START, "low")
    assert buyin == 1000  # 50 BB of 20, capped by the balance
    assert await store.db.scalar("SELECT COUNT(*) FROM ledger WHERE kind = 'buyin'") == 2
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue WHERE status = 'seated'") == 2
    # Nothing goes to a group or channel: every message is a DM to a seated player.
    assert {m["chat_id"] for m in notifier.messages} <= {1, 2}
    await play_hand(manager, session)
    assert session.hand_no == 2 or not session.in_hand
    await invariants(store, [1, 2])


async def test_hole_cards_reach_only_their_owner(manager, public, store, notifier):
    session = await open_table(manager, public, store, [1, 2, 3])
    holes = {s.user_id: format_cards(s.hole) for s in session.engine.seats}
    for owner, cards in holes.items():
        for other in holes:
            texts = "\n".join(notifier.texts(other))
            assert (cards in texts) == (owner == other), (owner, other)


async def test_shared_table_view_is_the_same_for_everyone(manager, public, store, notifier):
    session = await open_table(manager, public, store, [1, 2, 3])
    await act_once(manager, session)
    await settle_all(manager)
    logs = {s.user_id: s.log_text for s in session.seats.values()}
    assert len(set(logs.values())) == 1 and next(iter(logs.values()))


async def test_incompatible_lobbies_and_stakes_do_not_match(manager, public, store):
    await ready(store, 1, 2, 3)
    await public.quick_seat(user(1), "ru", "low")
    await public.quick_seat(user(2), "en", "low")
    await public.quick_seat(user(3), "ru", "micro")
    await settle_all(manager)
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables") == 0
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue WHERE status = 'waiting'") == 3


async def test_cancel_wait_never_touches_balance(manager, public, store):
    await ready(store, 1)
    await public.quick_seat(user(1), "ru", "low")
    ledger = await store.db.scalar("SELECT COUNT(*) FROM ledger")
    assert await public.cancel(1) is True
    assert await public.cancel(1) is False
    assert (await store.get_player(1))["current_balance"] == START
    assert await store.db.scalar("SELECT COUNT(*) FROM ledger") == ledger
    # Can wait again afterwards.
    assert (await public.quick_seat(user(1), "ru", "low"))[0] == "queued"


async def test_repeated_presses_give_one_wait(manager, public, store):
    await ready(store, 1)
    results = await asyncio.gather(*(public.quick_seat(user(1), "ru", "low") for _ in range(6)),
                                   return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    assert len(ok) == 1
    assert all(isinstance(r, UserError) and r.key == "public.already_waiting" for r in results if r not in ok)
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue") == 1


async def test_concurrent_presses_of_two_players_seat_each_once_and_charge_once(manager, public, store):
    await ready(store, 1, 2)
    calls = [public.quick_seat(user(u), "ru", "low") for u in (1, 2, 1, 2, 1, 2)]
    await asyncio.gather(*calls, return_exceptions=True)
    await settle_all(manager)
    assert await store.db.scalar("SELECT COUNT(*) FROM seats WHERE status = 'active'") == 2
    assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables") == 1
    for uid in (1, 2):
        assert await store.db.scalar("SELECT COUNT(*) FROM ledger WHERE kind = 'buyin' AND user_id = ?", (uid,)) == 1
    await invariants(store, [1, 2])


async def test_third_player_joins_running_table_between_hands(manager, public, store):
    session = await open_table(manager, public, store, [1, 2])
    await ready(store, 3)
    assert await public.quick_seat(user(3), "ru", "low") == ("seated", session.table_id)
    assert 3 in session.seats and 3 not in [s.user_id for s in session.engine.seats]  # not in this hand
    await play_hand(manager, session)
    assert 3 in [s.user_id for s in session.engine.seats]
    await invariants(store, [1, 2, 3])


async def test_free_seat_is_filled_from_the_queue(store, notifier, settings):
    mgr = TableManager(store, notifier, with_settings(settings, public_seats=2))
    pub = PublicTables(mgr, store, notifier, mgr.settings)
    try:
        session = await open_table(mgr, pub, store, [1, 2])
        await ready(store, 3)
        assert (await pub.quick_seat(user(3), "ru", "low"))[0] == "queued"  # table full, no new table for one
        assert await store.db.scalar("SELECT COUNT(*) FROM poker_tables") == 1
        assert await mgr.leave(1) == "after_hand"
        await settle_all(mgr)
        assert set(session.seats) == {2, 3}
        assert await store.waiting_entry(3) is None
        await invariants(store, [1, 2, 3])
    finally:
        await pub.stop()
        await mgr.shutdown()


# ------------------------------------------------------------- busy players
async def test_seated_or_waiting_player_never_gets_a_second_place(manager, public, store):
    await ready(store, 1, 2, 3)
    group = await manager.create_table(GROUP, user(1), "ru")
    await manager.join(group.table_id, user(1), 400)
    with pytest.raises(UserError) as e:
        await public.quick_seat(user(1), "ru", "low")
    assert e.value.key == "public.already_seated"
    await public.quick_seat(user(2), "ru", "low")
    with pytest.raises(UserError) as e:
        await manager.join(group.table_id, user(2), 400)
    assert e.value.key == "public.in_queue"
    assert (await store.get_player(2))["current_balance"] == START


async def test_database_enforces_one_wait_or_seat(store):
    await ready(store, 1, 2)
    await store.enqueue(1, "ru", "low")
    table_id = await store.create_table(GROUP, 2, 10, 20, 400, 2000, 6, "ru")
    with pytest.raises(AlreadySeated):  # trigger: no seat while waiting
        await store.sit_down(table_id, 1, 400)
    await store.sit_down(table_id, 2, 400)
    with pytest.raises(AlreadySeated):  # no wait while seated
        await store.enqueue(2, "ru", "low")
    with pytest.raises(Exception):
        await store.db.conn.execute(
            "INSERT INTO public_queue (user_id, lobby, stake, status, created_at, updated_at)"
            " VALUES (2, 'ru', 'low', 'waiting', 'x', 'x')")


async def test_not_enough_chips_is_refused_before_anything_changes(manager, public, store):
    await ready(store, 1)
    with pytest.raises(UserError) as e:
        await public.quick_seat(user(1), "ru", "mid")  # min buy-in 2000 > 1000
    assert e.value.key == "public.not_enough"
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue") == 0


async def test_wait_expires_without_charge(manager, public, store, notifier):
    await ready(store, 1)
    await public.quick_seat(user(1), "ru", "low")
    await store.db.conn.execute("UPDATE public_queue SET created_at = '2000-01-01T00:00:00+00:00'")
    assert await public.expire_waits() == 1
    assert await store.waiting_entry(1) is None
    assert (await store.get_player(1))["current_balance"] == START
    assert t("ru", "public.queue_expired") in notifier.texts(1)


# ------------------------------------------------------------------ failures
async def test_player_who_blocked_the_bot_is_folded_without_stalling_others(manager, public, store, notifier):
    session = await open_table(manager, public, store, [1, 2])
    eng = session.engine
    waiting = eng.seats[1 - eng.current].user_id  # the player who acts second
    notifier.unreachable.add(waiting)
    await act_once(manager, session)  # their prompt cannot be delivered
    await settle_all(manager)
    assert session.hand_no == 1 and not session.in_hand  # hand ended immediately, no turn timer
    assert waiting not in session.seats  # stood up, stack returned
    await invariants(store, [1, 2])


async def test_unreachable_waiting_player_is_skipped_when_table_opens(manager, public, store, notifier):
    await ready(store, 1, 2, 3)
    await public.quick_seat(user(1), "ru", "low")
    notifier.unreachable.add(1)
    await public.quick_seat(user(2), "ru", "low")  # 1 cannot be reached: table undone, 2 waits again
    await settle_all(manager)
    assert await store.waiting_entry(1) is None
    assert await store.waiting_entry(2) is not None
    assert manager.session_for_user(2) is None
    await public.quick_seat(user(3), "ru", "low")
    await settle_all(manager)
    assert manager.session_for_user(2) is manager.session_for_user(3) is not None
    await invariants(store, [1, 2, 3])


async def test_leave_mid_hand_and_after(manager, public, store):
    session = await open_table(manager, public, store, [1, 2, 3])
    assert await manager.leave(1) == "after_hand"
    await play_hand(manager, session)
    assert 1 not in session.seats
    await invariants(store, [1, 2, 3])


async def test_restart_refunds_public_tables_and_resets_queue(store, notifier, settings):
    mgr = TableManager(store, notifier, settings)
    pub = PublicTables(mgr, store, notifier, settings)
    await open_table(mgr, pub, store, [1, 2])
    await ready(store, 3)
    await pub.quick_seat(user(3), "en", "micro")
    await pub.stop()
    for s in mgr.sessions.values():  # simulated crash: tasks die, nothing is closed
        for task in (s.timer, s.next_hand_task, s.idle_task):
            if task:
                task.cancel()
    fresh = TableManager(store, notifier, settings)
    pub2 = PublicTables(fresh, store, notifier, settings)
    await fresh.recover()
    assert await pub2.recover() == 1
    assert await store.waiting_entry(3) is None
    for uid in (1, 2, 3):
        assert (await store.get_player(uid))["current_balance"] == START
    assert await store.db.scalar("SELECT COUNT(*) FROM hands WHERE status = 'voided'") == 1
    await invariants(store, [1, 2, 3])
    await pub2.stop()


# ------------------------------------------------------------------- reports
async def test_reports_are_deduplicated_limited_and_never_ban(manager, public, store):
    session = await open_table(manager, public, store, [1, 2, 3])
    seat2, seat3 = session.seats[2].seat_id, session.seats[3].seat_id
    report = await public.report(1, seat2, "collusion")
    assert report["reported_id"] == 2
    with pytest.raises(UserError) as e:
        await public.report(1, seat2, "stalling")
    assert e.value.key == "public.report_duplicate"
    with pytest.raises(UserError):
        await public.report(2, seat2, "other")  # not about yourself
    await ready(store, 9)
    with pytest.raises(UserError):
        await public.report(9, seat3, "other")  # never shared the table
    await public.report(3, seat2, "collusion")
    assert not await store.is_banned(2) and await store.restriction_of(2) is None
    assert 2 in session.seats
    rows = await store.open_reports()
    assert rows[0]["reporters"] == 2


async def test_daily_report_limit(store):
    await ready(store, *range(1, 9))
    for n, target in enumerate(range(2, 9)):
        table_id = await store.create_public_table("ru", "low", 1, 10, 20, 400, 2000, 6)
        await store.sit_down(table_id, 1, 400)
        row = await store.sit_down(table_id, target, 400)
        outcome, _ = await store.create_report(1, row.id, "other", None, daily_limit=5)
        assert outcome == ("ok" if n < 5 else "limit")
        await store.close_table(table_id, "test")


async def test_report_flow_and_admin_review(app, manager, public, store, notifier):
    session = await open_table(manager, public, store, [1, 2])
    r = await press(app, 1, f"p:rep:{session.table_id}")
    target = [d for _, d in r.last_buttons if d.startswith("p:rr:")]
    assert len(target) == 1  # one opponent, addressed by seat id, not by Telegram id
    r = await press(app, 1, target[0])
    reason = [d for _, d in r.last_buttons if d.endswith(":collusion")][0]
    before = len(notifier.to(2))
    r = await press(app, 1, reason)
    assert t("ru", "public.report_sent") in r.last_text
    assert any("report #" in m["text"] for m in notifier.to(999))
    assert len(notifier.to(2)) == before  # the reported player is not told anything, least of all who
    # Only admins see and act on reports.
    r = await press(app, 5, "a:reports")
    assert t("ru", "admin.reports_title", n=1) not in r.all_text
    r = await press(app, 999, "a:reports")
    assert t("ru", "admin.reports_title", n=1) in r.last_text
    report_id = (await store.open_reports())[0]["id"]
    await press(app, 999, f"a:rx:{report_id}")
    assert await store.restriction_of(2) is not None
    assert not await store.is_banned(2)
    assert 2 not in session.seats or session.seats[2].leaving
    assert await store.db.scalar("SELECT COUNT(*) FROM admin_log WHERE action IN ('report_actioned', 'mm_restrict')") == 2
    with pytest.raises(UserError) as e:
        await public.quick_seat(user(2), "ru", "low")
    assert e.value.key == "public.restricted"
    r = await cmd(app, 2, "/game", chat=GROUP)  # a restriction is not a ban
    assert manager.session_for_chat(GROUP) is not None


# -------------------------------------------------------------- bot screens
async def test_menu_has_public_tables_in_both_languages(app, store):
    r = await cmd(app, 1, "/menu")
    assert ("🌍 Общие столы", "m:public") in r.last_buttons
    await store.set_language(1, "en")
    r = await cmd(app, 1, "/menu")
    assert ("🌍 Public tables", "m:public") in r.last_buttons


async def test_consent_is_required_and_cannot_be_skipped(app, store):
    r = await press(app, 1, "m:public")
    assert "18" in r.last_text and ("✅ Мне есть 18, принимаю", "p:ok") in r.last_buttons
    r = await press(app, 1, "p:q:ru:low")  # forged button without consent
    assert r.answers and r.answers[0][0] == t("ru", "public.need_consent")
    r = await press(app, 1, "p:l:ru")
    assert r.answers[0][0] == t("ru", "public.need_consent")
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue") == 0
    r = await press(app, 1, "p:ok")
    assert await store.has_consent(1, CONSENT_VERSION)
    assert ("✅ 🇷🇺 Русское лобби", "p:l:ru") in r.last_buttons


async def test_empty_lobby_is_honest_and_has_an_invite_link(app, store):
    await ready(store, 1)
    r = await press(app, 1, "p:l:ru")
    assert t("ru", "public.nobody_yet") in r.last_text
    invite = [d for _, d in r.last_buttons if d.startswith("url:")][0]
    assert "t.me%2FPokerHubsTestBot%3Fstart%3Dpublic" in invite
    r = await cmd(app, 1, "/start public")
    assert ("🇷🇺 Русское лобби", "p:l:ru") in r.last_buttons or ("✅ 🇷🇺 Русское лобби", "p:l:ru") in r.last_buttons


async def test_lobby_shows_real_counts_and_queue_state(app, manager, public, store):
    await ready(store, 1, 2, 3)
    r = await press(app, 1, "p:q:ru:low")
    assert t("ru", "public.queued_toast") == r.answers[0][0]
    assert ("❌ Отменить ожидание", "p:cancel") in r.last_buttons
    r = await press(app, 3, "p:l:ru")
    assert "ждут: 1" in r.last_text
    await press(app, 2, "p:q:ru:low")
    await settle_all(manager)
    r = await press(app, 3, "p:l:ru")
    assert "за столами 2/6" in r.last_text
    r = await press(app, 1, "p:l:ru")
    assert ("🚪 Выйти", "p:leave") in r.last_buttons
    r = await press(app, 1, "p:cancel")
    assert r.answers[0][0] == t("ru", "public.not_waiting")


async def test_english_lobby(app, store):
    await ready(store, 1)
    await store.set_language(1, "en")
    r = await press(app, 1, "p:l:en")
    assert "English lobby" in r.last_text and "Quick seat 10/20" in " ".join(lbl for lbl, _ in r.last_buttons)


async def test_public_actions_refused_in_groups_and_with_forged_data(app, store):
    await ready(store, 1)
    r = await press(app, 1, "p:q:ru:low", chat=GROUP)
    assert r.answers[0][0] == t("ru", "public.dm_only")
    for data in ("p:q:xx:low", "p:q:ru:huge", "p:l:kz", "p:rs:1:hack", "p:rep:abc", "p:zzz"):
        r = await press(app, 1, data)
        assert r.answers and r.answers[0][0] == t("ru", "error.outdated"), data
    assert await store.db.scalar("SELECT COUNT(*) FROM public_queue") == 0


async def test_group_controls_cannot_reconfigure_a_public_table(app, manager, public, store):
    session = await open_table(manager, public, store, [1, 2])
    for cmd_name in ("blinds", "seats", "start", "end"):
        r = await press(app, 1, f"t:{session.table_id}:{cmd_name}")
        assert r.answers[0][0] == t("ru", "public.no_creator"), cmd_name
    assert session.status == "running"


async def test_disabled_flag_hides_button_and_refuses(store, manager, notifier, settings):
    off = with_settings(settings, public_tables=False)
    manager.settings = off
    app = App(settings=off, store=store, tables=manager, notifier=notifier, bot_username="B")
    await ready(store, 1)
    r = await cmd(app, 1, "/menu")
    assert "m:public" not in [d for _, d in r.last_buttons]
    r = await press(app, 1, "p:q:ru:low")
    assert r.answers[0][0] == t("ru", "public.disabled")


async def test_old_group_callbacks_still_work(app, manager, store):
    await cmd(app, 1, "/game", chat=GROUP)
    session = manager.session_for_chat(GROUP)
    r = await press(app, 2, f"t:{session.table_id}:j:400", chat=GROUP)
    assert 2 in session.seats and not r.answers[0][1]


# ------------------------------------------------------------------ migration
async def _v4_database(path):
    conn = await aiosqlite.connect(path, isolation_level=None)
    for version, step in enumerate(MIGRATIONS[:4], start=1):
        await conn.execute("BEGIN IMMEDIATE")
        await step(conn)
        await conn.execute(f"PRAGMA user_version = {version}")
        await conn.execute("COMMIT")
    now = "2026-11-30T10:00:00+00:00"
    await conn.executescript(f"""
        INSERT INTO players (user_id, username, first_name, current_balance, created_at) VALUES (7, 'u7', 'Old', 600, '{now}');
        INSERT INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at)
            VALUES (7, 'chips', 1000, 1000, 'opening', 'v3', '{now}');
        INSERT INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at)
            VALUES (7, 'chips', -400, 600, 'buyin', 'seat:1', '{now}');
        INSERT INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at)
            VALUES (7, 'gold', 0, 0, 'opening', 'v3', '{now}');
        INSERT INTO poker_tables (chat_id, creator_id, status, small_blind, big_blind, min_buyin, max_buyin, max_seats,
            language, created_at) VALUES (-100555, 7, 'lobby', 10, 20, 400, 2000, 6, 'ru', '{now}');
        INSERT INTO seats (table_id, user_id, seat_no, stack, buyin_total, status, joined_at)
            VALUES (1, 7, 0, 400, 400, 'active', '{now}');
    """)
    await conn.close()


async def test_migration_v4_to_v5_keeps_data_and_is_idempotent(tmp_path):
    path = tmp_path / "v4.db"
    await _v4_database(path)
    db = await Database(path).connect()
    try:
        assert await db.scalar("PRAGMA user_version") == LATEST_VERSION == 5
        table = await db.fetchone("SELECT * FROM poker_tables WHERE id = 1")
        assert table["kind"] == "group" and table["chat_id"] == -100555 and table["status"] == "lobby"
        assert await db.scalar("SELECT stack FROM seats WHERE user_id = 7 AND status = 'active'") == 400
        store = Store(db)
        assert (await store.chip_audit())["ok"]
        # Still one open group table per chat; public tables (chat 0) do not collide with each other.
        with pytest.raises(Exception):
            await store.create_table(-100555, 7, 10, 20, 400, 2000, 6, "ru")
        await store.create_public_table("ru", "low", 7, 10, 20, 400, 2000, 6)
        await store.create_public_table("ru", "low", 7, 10, 20, 400, 2000, 6)
        # The old seat is recovered and refunded exactly once.
        await store.recover_after_restart()
        assert (await store.get_player(7))["current_balance"] == 1000
        assert (await store.chip_audit())["ok"]
    finally:
        await db.close()
    db = await Database(path).connect()  # re-opening is a no-op
    assert await db.scalar("SELECT COUNT(*) FROM players") == 1
    await db.close()


async def test_retention_purges_only_finished_records(store):
    await ready(store, 1, 2)
    await store.enqueue(1, "ru", "low")
    await store.enqueue(2, "ru", "low")
    await store.cancel_queue(2)
    await store.db.conn.execute("UPDATE public_queue SET updated_at = '2000-01-01T00:00:00+00:00'")
    purged = await store.purge_old_public_records()
    assert purged["queue"] == 1
    assert await store.waiting_entry(1) is not None


async def test_leave_button_cancels_wait_or_stands_up(app, manager, public, store):
    await ready(store, 1, 2, 3)
    await press(app, 3, "p:q:ru:micro")
    r = await press(app, 3, "p:leave")
    assert t("ru", "public.cancelled") in r.last_text and await store.waiting_entry(3) is None
    r = await press(app, 3, "p:leave")
    assert r.answers[0][0] == t("ru", "public.not_in_public")
    session = await open_table(manager, public, store, [1, 2])
    r = await press(app, 1, "p:leave")
    assert r.answers[0][0] == t("ru", "table.leave_after_hand")
    await play_hand(manager, session)
    assert 1 not in session.seats
    await invariants(store, [1, 2, 3])


async def test_lonely_public_table_closes_and_refunds(store, notifier, settings):
    mgr = TableManager(store, notifier, with_settings(settings, lobby_seconds=0.05))
    pub = PublicTables(mgr, store, notifier, mgr.settings)
    try:
        session = await open_table(mgr, pub, store, [1, 2])
        await mgr.leave(1)
        await play_hand(mgr, session)
        await asyncio.sleep(0.2)
        await settle_all(mgr)
        assert session.status == "closed" and mgr.session_for_user(2) is None
        assert await store.db.scalar("SELECT COUNT(*) FROM seats WHERE status = 'active'") == 0
        await invariants(store, [1, 2])
    finally:
        await pub.stop()


async def test_sweeper_expires_waits_in_the_background(store, notifier, settings, monkeypatch):
    import pokerhubs.services.public as public_module
    monkeypatch.setattr(public_module, "SWEEP_SECONDS", 0.01)
    mgr = TableManager(store, notifier, with_settings(settings, public_queue_seconds=0))
    pub = PublicTables(mgr, store, notifier, mgr.settings)
    await ready(store, 1)
    await pub.quick_seat(user(1), "ru", "low")
    pub.start()
    pub.start()  # idempotent: still one sweeper
    for _ in range(100):
        await asyncio.sleep(0.01)
        if await store.waiting_entry(1) is None:
            break
    await pub.stop()
    assert await store.waiting_entry(1) is None
    assert await store.db.scalar("SELECT status FROM public_queue") == "expired"
