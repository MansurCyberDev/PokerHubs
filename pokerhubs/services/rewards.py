"""Referral rewards and the monthly top with automatic prizes.

Referrals
---------
A player shares ``t.me/<bot>?start=ref_<user_id>``. A *fresh* account that
opens it (created in the last 24 h, never seated) is linked to the inviter.
Nothing is paid until the friend has played ``referral_hands`` hands; then the
friend gets the welcome reward and the inviter the referral reward, the latter
at most ``REFERRAL_MONTHLY_CAP`` times a month. Self-referrals, banned
inviters and old accounts are refused.

Monthly top
-----------
Score = net chips won in completed hands during the calendar month (local time
``tz_offset_hours``), at least ``MONTHLY_MIN_HANDS`` hands. On the 1st the
previous month is paid once (``monthly_payouts`` guard), the winners get a
DM and everyone who played that month gets the results.

All rewards are virtual chips and cosmetic gold / skins: nothing here has any
money value or can be exchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta, timezone

from ..config import Settings
from ..db.store import Store, utcnow
from ..i18n import t
from .notifier import Notifier
from .tables import esc

log = logging.getLogger(__name__)

# (chips, gold)
REFERRAL_INVITEE_REWARD = (1000, 50)
REFERRAL_INVITER_REWARD = (2000, 100)
REFERRAL_MONTHLY_CAP = 20
REFERRAL_NEW_WINDOW = timedelta(hours=24)

MONTHLY_MIN_HANDS = 30
CHAMPION_SKIN = "champion"
MONTHLY_PRIZES: list[dict] = [
    {"chips": 25000, "gold": 1000, "item": CHAMPION_SKIN},
    {"chips": 15000, "gold": 600, "item": None},
    {"chips": 10000, "gold": 400, "item": None},
    *({"chips": 5000, "gold": 150, "item": None} for _ in range(7)),
]

CHECK_SECONDS = 600
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def place_mark(place: int) -> str:
    return MEDALS.get(place, f"{place}.")


def player_name(row: dict) -> str:
    return esc(row.get("first_name") or row.get("username") or "?")


class Rewards:
    def __init__(self, store: Store, notifier: Notifier, settings: Settings, manager=None):
        self.store = store
        self.notify = notifier
        self.settings = settings
        self.tz = timezone(timedelta(hours=settings.tz_offset_hours))
        self._task: asyncio.Task | None = None
        if manager is not None:
            manager.rewards = self

    # ================================================================ months
    def month_key(self, when: datetime | None = None) -> str:
        return (when or utcnow()).astimezone(self.tz).strftime("%Y-%m")

    def month_bounds(self, key: str) -> tuple[datetime, datetime]:
        year, month = (int(x) for x in key.split("-"))
        start = datetime(year, month, 1, tzinfo=self.tz)
        end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=self.tz)
        return start, end

    @staticmethod
    def previous_month(key: str) -> str:
        year, month = (int(x) for x in key.split("-"))
        return f"{year - 1}-12" if month == 1 else f"{year}-{month - 1:02d}"

    def month_label(self, key: str) -> str:
        year, month = key.split("-")
        return f"{month}.{year}"

    async def standings(self, key: str, limit: int | None = 10) -> list[dict]:
        start, end = self.month_bounds(key)
        return await self.store.month_standings(start, end, MONTHLY_MIN_HANDS, limit=limit)

    # ============================================================ referrals
    async def register(self, invitee_id: int, inviter_id: int, invitee_name: str) -> str:
        """Link a new player to the inviter and tell the inviter. Returns the store outcome."""
        if not self.settings.referrals:
            return "off"
        outcome = await self.store.register_referral(invitee_id, inviter_id, new_window=REFERRAL_NEW_WINDOW)
        if outcome == "ok":
            lang = await self.store.get_language(inviter_id)
            await self.notify.send(inviter_id, t(lang, "ref.friend_joined", name=esc(invitee_name),
                                                 hands=self.settings.referral_hands))
        return outcome

    async def after_hand(self, user_ids: list[int]) -> list[dict]:
        """Called after every completed hand: pay referrals that just qualified."""
        if not self.settings.referrals:
            return []
        paid = await self.store.settle_referrals(
            user_ids, self.settings.referral_hands, REFERRAL_INVITEE_REWARD, REFERRAL_INVITER_REWARD,
            REFERRAL_MONTHLY_CAP)
        for ref in paid:
            invitee, inviter = ref["invitee_id"], ref["inviter_id"]
            lang = await self.store.get_language(invitee)
            chips, gold = REFERRAL_INVITEE_REWARD
            await self.notify.send(invitee, t(lang, "ref.invitee_paid", chips=chips, gold=gold))
            lang = await self.store.get_language(inviter)
            friend = await self.store.get_player(invitee) or {}
            if ref["inviter_paid"]:
                chips, gold = REFERRAL_INVITER_REWARD
                await self.notify.send(inviter, t(lang, "ref.inviter_paid", name=player_name(friend), chips=chips, gold=gold))
            else:
                await self.notify.send(inviter, t(lang, "ref.inviter_capped", name=player_name(friend),
                                                  cap=REFERRAL_MONTHLY_CAP))
        return paid

    # =========================================================== monthly top
    def start(self) -> None:
        if self.settings.monthly_top and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.pay_due()
            except asyncio.CancelledError:
                raise
            except Exception:  # the loop must survive a bad tick
                log.exception("monthly payout failed")
            await asyncio.sleep(CHECK_SECONDS)

    async def pay_due(self, now: datetime | None = None) -> list[str]:
        """Pay every finished month since the feature started that was not paid yet."""
        since = await self.store.get_meta("monthly_since")
        if not since:
            return []
        current = self.month_key(now)
        due: list[str] = []
        key = self.previous_month(current)
        while key >= since:
            due.append(key)
            key = self.previous_month(key)
        done = []
        for key in sorted(due):
            row = await self.store.month_paid(key)
            if row is None:
                start, end = self.month_bounds(key)
                awards = await self.store.pay_month(key, start, end, MONTHLY_MIN_HANDS, MONTHLY_PRIZES)
                if awards is not None:
                    log.info("monthly top %s paid to %d player(s)", key, len(awards))
                    done.append(key)
                row = await self.store.month_paid(key)
            if row is not None and not row["announced_at"]:
                await self.announce(key)
        return done

    def prize_text(self, lang: str, prize: dict) -> str:
        text = t(lang, "top.prize", chips=prize["chips"], gold=prize["gold"])
        if prize.get("item"):
            text += " " + t(lang, "top.prize_item")
        return text

    async def announce(self, key: str) -> None:
        """Winners get a personal DM; everyone who played that month gets the top 3."""
        awards = await self.store.month_awards(key)
        start, end = self.month_bounds(key)
        by_user = {int(a["user_id"]): a for a in awards}
        label = self.month_label(key)
        for uid in await self.store.month_players(start, end):
            lang = await self.store.get_language(uid)
            lines = [t(lang, "top.results_title", month=label)]
            for a in awards[:3]:
                lines.append(t(lang, "top.line_month", mark=place_mark(a["place"]), name=player_name(a),
                               score=a["score"], hands=a["hands"]))
            if not awards:
                lines.append(t(lang, "top.results_nobody"))
            mine = by_user.get(uid)
            if mine:
                lines += ["", t(lang, "top.you_won", place=mine["place"],
                                prize=self.prize_text(lang, mine))]
                if mine["item"]:
                    lines.append(t(lang, "top.champion_skin"))
            lines += ["", t(lang, "top.new_month")]
            await self.notify.send(uid, "\n".join(lines), [[(t(lang, "menu.top"), "m:top")]])
        await self.store.mark_month_announced(key)
