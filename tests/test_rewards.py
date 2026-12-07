"""Referral links and the monthly top with automatic prizes (services/rewards.py)."""

import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest_asyncio

from pokerhubs.services import rewards as rw
from pokerhubs.services.rewards import Rewards
from pokerhubs.services.tables import TableManager
from tests.conftest import GROUP, settle, user
from tests.test_bot import app, cmd, press  # noqa: F401  (fixture re-export)


@pytest_asyncio.fixture
async def rewards(store, notifier, settings, manager):
    return Rewards(store, notifier, settings, manager=manager)


async def _players(store, *ids):
    for uid in ids:
        await store.ensure_player(uid, f"u{uid}", f"P{uid}")


async def add_hands(store, uid, n, amount, when):
    """Fake completed hands in hand_history (what the counters and the top read)."""
    async with store.db.tx() as conn:
        for _ in range(n):
            await conn.execute(
                "INSERT INTO hand_history (chat_id, user_id, hand_data, result, amount, timestamp, hand_id)"
                " VALUES (?, ?, '{}', 'win', ?, ?, ?)",
                (GROUP, uid, amount, when.astimezone(UTC).isoformat(timespec="seconds"), uuid.uuid4().hex),
            )


def settle_args(settings, cap=rw.REFERRAL_MONTHLY_CAP):
    return (settings.referral_hands, rw.REFERRAL_INVITEE_REWARD, rw.REFERRAL_INVITER_REWARD, cap)


# ============================================================== referrals
async def test_referral_registration_rules(store):
    await _players(store, 1, 2, 3, 4)
    assert await store.register_referral(2, 2) == "self"
    assert await store.register_referral(2, 777) == "unknown"  # inviter never used the bot
    assert await store.register_referral(2, 1) == "ok"
    assert await store.register_referral(2, 3) == "already"  # one inviter per player, first wins
    # an old account cannot be "invited"
    async with store.db.tx() as conn:
        await conn.execute("UPDATE players SET created_at = ? WHERE user_id = 3",
                           ((datetime.now(UTC) - timedelta(days=3)).isoformat(),))
    assert await store.register_referral(3, 1) == "not_new"
    # a banned inviter earns nothing
    await store.ban(1, "abuse", 999)
    assert await store.register_referral(4, 1) == "unknown"


async def test_player_who_already_sat_at_a_table_is_not_new(store):
    await _players(store, 1, 2)
    tid = await store.create_table(-1, 2, 10, 20, 100, 2000, 9, "ru")
    seat = await store.sit_down(tid, 2, 200)
    await store.stand_up(seat.id)
    assert await store.register_referral(2, 1) == "not_new"


async def test_rewards_wait_for_enough_hands_and_are_paid_once(store, settings):
    await _players(store, 1, 2)
    assert await store.register_referral(2, 1) == "ok"
    now = datetime.now(UTC)
    await add_hands(store, 2, settings.referral_hands - 1, -5, now)
    assert await store.settle_referrals([2], *settle_args(settings)) == []
    await add_hands(store, 2, 1, -5, now)
    paid = await store.settle_referrals([2, 1], *settle_args(settings))
    assert paid == [{"invitee_id": 2, "inviter_id": 1, "inviter_paid": True}]
    assert await store.settle_referrals([2], *settle_args(settings)) == []  # never twice
    p1, p2 = await store.get_player(1), await store.get_player(2)
    assert p1["current_balance"] == 1000 + rw.REFERRAL_INVITER_REWARD[0] and p1["gold"] == rw.REFERRAL_INVITER_REWARD[1]
    assert p2["current_balance"] == 1000 + rw.REFERRAL_INVITEE_REWARD[0] and p2["gold"] == rw.REFERRAL_INVITEE_REWARD[1]
    assert (await store.chip_audit())["ok"]
    assert await store.referral_stats(1) == {"invited": 1, "rewarded": 1, "pending": 0, "paid": 1}


async def test_inviter_rewards_are_capped_per_month_but_friend_still_gets_bonus(store, settings):
    await _players(store, 1, 2, 3)
    await store.register_referral(2, 1)
    await store.register_referral(3, 1)
    now = datetime.now(UTC)
    await add_hands(store, 2, settings.referral_hands, 0, now)
    await add_hands(store, 3, settings.referral_hands, 0, now)
    paid = await store.settle_referrals([2, 3], *settle_args(settings, cap=1))
    assert [p["inviter_paid"] for p in paid] == [True, False]
    assert (await store.get_player(1))["current_balance"] == 1000 + rw.REFERRAL_INVITER_REWARD[0]
    assert (await store.get_player(3))["current_balance"] == 1000 + rw.REFERRAL_INVITEE_REWARD[0]


async def test_start_with_referral_link_links_and_notifies(app, store, notifier):  # noqa: F811
    await cmd(app, 1, "/start")
    r = await cmd(app, 2, "/start ref_1")
    assert "пригласил друг" in r.last_text
    assert (await store.referral_of(2))["inviter_id"] == 1
    assert any("P2" in x for x in notifier.texts(1))
    # broken, self and repeated links are ignored quietly
    r = await cmd(app, 3, "/start ref_abc")
    assert "PokerHubs" in r.last_text or "1000" in r.last_text
    await cmd(app, 4, "/start ref_4")
    assert await store.referral_of(4) is None
    await cmd(app, 2, "/start ref_3")
    assert (await store.referral_of(2))["inviter_id"] == 1


async def test_invite_screen_has_personal_link_and_share_button(app):  # noqa: F811
    await cmd(app, 5, "/start")
    r = await press(app, 5, "m:invite")
    assert "https://t.me/PokerHubsTestBot?start=ref_5" in r.last_text
    share = [d for _, d in r.last_buttons if d.startswith("url:https://t.me/share/url")]
    assert share and "ref_5" in share[0]
    r = await cmd(app, 5, "/invite")
    assert "ref_5" in r.last_text


async def test_referral_paid_after_real_hands_at_a_table(store, notifier, settings):
    s = dataclasses.replace(settings, referral_hands=1)
    mgr = TableManager(store, notifier, s, bot_username="PokerHubsTestBot")
    Rewards(store, notifier, s, manager=mgr)
    await _players(store, 1, 2)
    assert await store.register_referral(2, 1) == "ok"
    session = await mgr.create_table(GROUP, user(1), "ru")
    await mgr.join(session.table_id, user(1), 400)
    await mgr.join(session.table_id, user(2), 400)
    await mgr.request_start(session.table_id, 1)
    await mgr.confirm_start(session.table_id, 1)
    eng = session.engine
    await mgr.act(eng.seats[eng.current].user_id, session.table_id, session.hand_no, session.seq, "f", 0)
    await settle(mgr)
    assert (await store.referral_of(2))["status"] == "rewarded"
    assert any("Бонус за приглашение" in x for x in notifier.texts(2))
    assert any("освоился" in x for x in notifier.texts(1))
    await mgr.end_table(session.table_id, 1)
    for sess in list(mgr.sessions.values()):
        for task in (sess.timer, sess.next_hand_task, sess.idle_task):
            if task:
                task.cancel()


# ============================================================ monthly top
async def test_month_bounds_use_local_time(rewards):
    start, end = rewards.month_bounds("2026-12")
    assert start.astimezone(UTC) == datetime(2026, 11, 30, 19, tzinfo=UTC)  # UTC+5
    assert end.astimezone(UTC) == datetime(2026, 12, 31, 19, tzinfo=UTC)
    assert rewards.previous_month("2027-01") == "2026-12"
    assert rewards.month_key(datetime(2026, 11, 30, 20, tzinfo=UTC)) == "2026-12"


async def test_standings_need_min_hands_positive_score_and_skip_banned(store, rewards):
    await _players(store, 1, 2, 3, 4, 5)
    start, _ = rewards.month_bounds("2026-12")
    when = start + timedelta(days=3)
    await add_hands(store, 1, 30, 10, when)                  # +300
    await add_hands(store, 2, 40, 10, when)                  # +400
    await add_hands(store, 3, 29, 100, when)                 # too few hands
    await add_hands(store, 4, 30, -1, when)                  # negative
    await add_hands(store, 5, 30, 50, when)                  # banned below
    await add_hands(store, 1, 5, 1000, start - timedelta(seconds=1))  # previous month: ignored
    await store.ban(5, "collusion", 999)
    rows = await rewards.standings("2026-12")
    assert [(r["user_id"], r["score"]) for r in rows] == [(2, 400), (1, 300)]


async def test_month_is_paid_once_with_champion_skin_and_announced(store, rewards, notifier):
    await _players(store, *range(1, 13))
    async with store.db.tx() as conn:
        await conn.execute("UPDATE app_meta SET value = '2026-11' WHERE key = 'monthly_since'")
    start, _ = rewards.month_bounds("2026-11")
    for uid in range(1, 13):
        await add_hands(store, uid, 30, uid, start + timedelta(days=1))  # player 12 has the best score
    now = datetime(2026, 12, 1, 0, 30, tzinfo=UTC)  # 05:30 on Dec 1 local time
    assert await rewards.pay_due(now) == ["2026-11"]
    assert await rewards.pay_due(now) == []  # idempotent
    awards = await store.month_awards("2026-11")
    assert [a["user_id"] for a in awards] == list(range(12, 2, -1))  # top 10
    champ = await store.get_player(12)
    assert champ["current_balance"] == 1000 + rw.MONTHLY_PRIZES[0]["chips"]
    assert champ["gold"] == rw.MONTHLY_PRIZES[0]["gold"]
    assert champ["table_skin"] == "champion" and "champion" in json.loads(champ["owned_table_skins"])
    assert (await store.get_player(3))["current_balance"] == 1000 + rw.MONTHLY_PRIZES[9]["chips"]
    assert (await store.get_player(2))["current_balance"] == 1000  # 11th: nothing
    assert (await store.chip_audit())["ok"]
    assert any("Твоё место" in x for x in notifier.texts(12))
    assert any("Итоги месяца" in x for x in notifier.texts(1))  # everyone who played hears the results
    assert (await store.month_paid("2026-11"))["announced_at"]


async def test_months_before_the_feature_started_are_never_paid(store, rewards):
    await _players(store, 1)
    async with store.db.tx() as conn:
        await conn.execute("UPDATE app_meta SET value = '2026-12' WHERE key = 'monthly_since'")
    start, _ = rewards.month_bounds("2026-11")
    await add_hands(store, 1, 40, 50, start + timedelta(days=2))
    assert await rewards.pay_due(datetime(2026, 12, 15, tzinfo=UTC)) == []
    assert await store.month_paid("2026-11") is None


async def test_empty_month_is_closed_without_winners(store, rewards):
    async with store.db.tx() as conn:
        await conn.execute("UPDATE app_meta SET value = '2026-11' WHERE key = 'monthly_since'")
    assert await rewards.pay_due(datetime(2026, 12, 2, tzinfo=UTC)) == ["2026-11"]
    assert (await store.month_paid("2026-11"))["winners"] == 0


async def test_top_screen_shows_month_prizes_and_own_place(app, store):  # noqa: F811
    await cmd(app, 1, "/start")
    key = app.rewards.month_key()
    start, _ = app.rewards.month_bounds(key)
    await add_hands(store, 1, 30, 20, max(start, datetime.now(UTC) - timedelta(minutes=1)))
    r = await press(app, 1, "m:top")
    assert "Топ месяца" in r.last_text and "Твоё место: <b>1</b>" in r.last_text and "+600" in r.last_text
    assert "Чемпион" in r.last_text and ("📊 За всё время", "m:topall") in r.last_buttons
    r = await press(app, 2, "m:top")
    assert "0 из 30" in r.last_text
    r = await press(app, 1, "m:topall")
    assert "За всё время" not in r.last_text and ("⬅️ Назад", "m:top") in r.last_buttons


async def test_champion_table_is_not_sold_and_shown_only_to_owner(app, store):  # noqa: F811
    await cmd(app, 1, "/start")
    async with store.db.tx() as conn:
        await conn.execute("UPDATE players SET gold = 5000 WHERE user_id = 1")
        await conn.execute("INSERT INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at)"
                           " VALUES (1, 'gold', 5000, 5000, 'test', 'x', '2026-12-01')")
    r = await press(app, 1, "s:cat:t")
    assert "t:champion" not in " ".join(d for _, d in r.last_buttons)
    r = await press(app, 1, "s:buy:t:champion")
    assert "не продаётся" in r.answers[0][0]
    assert "champion" not in json.loads((await store.get_player(1))["owned_table_skins"])
    async with store.db.tx() as conn:
        await store._grant_table_skin(conn, 1, "champion")
    r = await press(app, 1, "s:cat:t")
    assert "s:t:champion" in [d for _, d in r.last_buttons]


async def test_profile_shows_monthly_awards(app, store):  # noqa: F811
    await cmd(app, 1, "/start")
    async with store.db.tx() as conn:
        await conn.execute("INSERT INTO monthly_payouts (month, winners, paid_at) VALUES ('2026-11', 1, 'x')")
        await conn.execute("INSERT INTO monthly_awards (month, place, user_id, score, hands, chips, gold, item)"
                           " VALUES ('2026-11', 1, 1, 500, 40, 0, 0, 'champion')")
    r = await press(app, 1, "m:profile")
    assert "🥇×1" in r.last_text and "Чемпион месяца" in r.last_text
