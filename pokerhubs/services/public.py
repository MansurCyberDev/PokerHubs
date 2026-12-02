"""Public matchmaking: language lobbies, a waiting queue and public tables played in DMs.

Model
-----
* A lobby is a **language** (``ru`` or ``en``): the language the table log is written in.
  It says nothing about a player's country; no country is collected or guessed.
* Inside a lobby there are fixed stake levels (``STAKES``). Buy-in for quick seat is
  ``BUYIN_BB`` big blinds, lowered to the player's balance but never below the table
  minimum (the usual 20–100 BB rule of every table).
* **Quick seat** puts the player at the fullest public table of that lobby and stake that
  has a free seat. If there is none, the player waits in the queue. As soon as
  ``MIN_PLAYERS`` compatible players wait, a new public table is opened and they are
  seated; a table is never created for fewer players. Free seats at a running public
  table are filled from the queue between hands.
* Chips move only when a seat is really taken (``Store.sit_down``, in the same
  transaction that marks the wait as seated). Waiting and cancelling never touch a
  balance.
* A player has at most one wait **or** one active seat (any table). The database
  enforces it (partial unique indexes + triggers); ``self.lock`` additionally
  serialises matchmaking decisions inside this single process.

All live table state stays in ``TableManager`` (single process, see ARCHITECTURE.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ..config import Settings
from ..db.store import AlreadyQueued, AlreadySeated, Store, utcnow
from ..i18n import t
from .notifier import Notifier
from .tables import MAX_BUYIN_BB, MIN_BUYIN_BB, TableManager, TableSession, UserError

log = logging.getLogger(__name__)

LOBBIES = ("ru", "en")
# code -> (small blind, big blind); a subset of the group-table presets.
STAKES: dict[str, tuple[int, int]] = {"micro": (5, 10), "low": (10, 20), "mid": (50, 100)}
BUYIN_BB = 50
MIN_PLAYERS = 2  # the engine needs two players for a hand
# Bump when the text of the 18+ / public-tables notice changes: everybody confirms again.
CONSENT_VERSION = "public-v1-2026-12"
REPORT_REASONS = ("collusion", "stalling", "name", "other")
REPORTS_PER_DAY = 5
SWEEP_SECONDS = 30


@dataclass
class StakeView:
    code: str
    small_blind: int
    big_blind: int
    min_buyin: int
    max_buyin: int
    buyin: int
    tables: int = 0
    seated: int = 0
    seats: int = 0
    waiting: int = 0
    table_ids: list[int] = field(default_factory=list)


def stake_limits(code: str) -> tuple[int, int, int, int]:
    sb, bb = STAKES[code]
    return sb, bb, bb * MIN_BUYIN_BB, bb * MAX_BUYIN_BB


def buyin_for(balance: int, code: str) -> int | None:
    """Quick-seat buy-in: 50 BB, or the whole balance if smaller; None below the table minimum."""
    _, bb, lo, _ = stake_limits(code)
    amount = min(balance, bb * BUYIN_BB)
    return amount if amount >= lo else None


class PublicTables:
    def __init__(self, manager: TableManager, store: Store, notifier: Notifier, settings: Settings):
        self.mgr = manager
        self.store = store
        self.notify = notifier
        self.settings = settings
        self.lock = asyncio.Lock()
        self._fill_tasks: dict[tuple[str, str], asyncio.Task] = {}  # at most one per lobby x stake
        self._sweeper: asyncio.Task | None = None
        manager.public = self

    # ============================================================ lifecycle
    def start(self) -> None:
        """Start the single background sweeper (queue timeouts and retention)."""
        if self._sweeper is None or self._sweeper.done():
            self._sweeper = asyncio.create_task(self._sweep_loop())

    async def stop(self) -> None:
        tasks = [x for x in [self._sweeper, *self._fill_tasks.values()] if x]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._sweeper = None
        self._fill_tasks.clear()

    async def recover(self) -> int:
        """On startup: waits from before a restart are ended (nobody is charged), players told."""
        n = 0
        for row in await self.store.all_waiting():
            if await self.store.cancel_queue(row["user_id"], "expired", "restart"):
                n += 1
                lang = await self.store.get_language(row["user_id"])
                await self.notify.send(row["user_id"], t(lang, "public.queue_reset"),
                                       [[(t(lang, "public.btn.lobby"), f"p:l:{row['lobby']}")]])
        return n

    async def _sweep_loop(self) -> None:
        last_purge = utcnow() - timedelta(days=1)
        while True:
            await asyncio.sleep(SWEEP_SECONDS)
            try:
                await self.expire_waits()
                if utcnow() - last_purge >= timedelta(hours=24):
                    purged = await self.store.purge_old_public_records()
                    last_purge = utcnow()
                    log.info("public retention purge: %s", purged)
            except asyncio.CancelledError:
                raise
            except Exception:  # the sweeper must survive a bad tick
                log.exception("public sweeper failed")

    async def expire_waits(self) -> int:
        """End waits older than the queue timeout. Returns how many ended."""
        cutoff = utcnow() - timedelta(seconds=self.settings.public_queue_seconds)
        n = 0
        for row in await self.store.stale_waits(cutoff):
            if await self.store.cancel_queue(row["user_id"], "expired", "timeout"):
                n += 1
                lang = await self.store.get_language(row["user_id"])
                await self.notify.send(row["user_id"], t(lang, "public.queue_expired"),
                                       [[(t(lang, "public.btn.again"), f"p:q:{row['lobby']}:{row['stake']}")],
                                        [(t(lang, "public.btn.lobby"), f"p:l:{row['lobby']}")]])
        if n:
            log.info("public queue: %d waits expired", n)
        return n

    # ================================================================ access
    async def check_access(self, user_id: int) -> None:
        """Server-side gate for every public action (the buttons are only a convenience)."""
        if not self.settings.public_tables:
            raise UserError("public.disabled")
        restriction = await self.store.restriction_of(user_id)
        if restriction:
            raise UserError("public.restricted", until=restriction["until"][:16].replace("T", " "))
        if not await self.store.has_consent(user_id, CONSENT_VERSION):
            raise UserError("public.need_consent")

    # ================================================================== view
    def _tables(self, lobby: str, stake: str | None = None, running_only: bool = True) -> list[TableSession]:
        return [s for s in self.mgr.sessions.values()
                if s.public and s.lobby == lobby and (stake is None or s.stake == stake)
                and s.status != "closed" and (s.status == "running" or not running_only)]

    async def lobby_view(self, lobby: str, balance: int) -> list[StakeView]:
        """What the lobby screen shows: real tables and real waiting players only."""
        waiting = await self.store.queue_counts(lobby)
        views = []
        for code in STAKES:
            sb, bb, lo, hi = stake_limits(code)
            v = StakeView(code, sb, bb, lo, hi, buyin_for(balance, code) or 0, waiting=waiting.get(code, 0))
            for s in self._tables(lobby, code):
                if s.seats:
                    v.tables += 1
                    v.seated += len(s.seats)
                    v.seats += s.max_seats
                    v.table_ids.append(s.table_id)
            views.append(v)
        return views

    # ============================================================ matchmaking
    async def quick_seat(self, user: dict, lobby: str, stake: str) -> tuple[str, int]:
        """Returns ('seated', table_id) or ('queued', number of players waiting)."""
        if lobby not in LOBBIES or stake not in STAKES:
            raise UserError("error.outdated")
        uid = user["user_id"]
        await self.check_access(uid)
        async with self.lock:
            if self.mgr.session_for_user(uid) or await self.store.seat_of_user(uid):
                raise UserError("public.already_seated")
            entry = await self.store.waiting_entry(uid)
            if entry:
                raise UserError("public.already_waiting")
            player = await self.store.get_player(uid)
            balance = player["current_balance"] if player else 0
            buyin = buyin_for(balance, stake)
            if buyin is None:
                raise UserError("public.not_enough", need=stake_limits(stake)[2], have=balance)
            # 1. A running table of this lobby and stake with a free seat (fullest first).
            for session in sorted(self._tables(lobby, stake), key=lambda s: -len(s.seats)):
                if len(session.seats) >= session.max_seats:
                    continue
                try:
                    await self.mgr.join(session.table_id, user, buyin)
                except UserError as exc:
                    if exc.key in ("table.full", "error.table_gone"):
                        continue
                    raise
                log.info("public: user seated at table %s (%s/%s)", session.table_id, lobby, stake)
                return "seated", session.table_id
            # 2. Otherwise wait; open a table once enough compatible players wait.
            try:
                await self.store.enqueue(uid, lobby, stake)
            except AlreadyQueued:
                raise UserError("public.already_waiting")
            except AlreadySeated:
                raise UserError("public.already_seated")
            log.info("public: user queued (%s/%s)", lobby, stake)
            await self._try_open_table(lobby, stake)
            opened = self.mgr.session_for_user(uid)
            if opened is not None:
                return "seated", opened.table_id
            return "queued", len(await self.store.waiting_for(lobby, stake))

    async def cancel(self, user_id: int) -> bool:
        """Stop waiting. Never changes a balance."""
        async with self.lock:
            return await self.store.cancel_queue(user_id, "cancelled", "user") is not None

    def seat_freed(self, session: TableSession) -> None:
        """Called by TableManager (under the table lock): fill free seats from the queue later."""
        key = (session.lobby, session.stake)
        task = self._fill_tasks.get(key)
        if task is not None and not task.done():
            return
        self._fill_tasks[key] = asyncio.create_task(self._fill(*key))

    async def _fill(self, lobby: str, stake: str) -> None:
        try:
            async with self.lock:
                for row in await self.store.waiting_for(lobby, stake):
                    tables = [s for s in self._tables(lobby, stake) if len(s.seats) < s.max_seats]
                    if not tables:
                        break
                    target = max(tables, key=lambda s: len(s.seats))
                    await self._seat_waiting(target, row)
                await self._try_open_table(lobby, stake)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("public: filling seats failed")

    async def _player_user(self, user_id: int) -> tuple[dict, int] | None:
        player = await self.store.get_player(user_id)
        if player is None:
            return None
        return ({"user_id": user_id, "username": player["username"] or "", "first_name": player["first_name"] or ""},
                player["current_balance"])

    async def _seat_waiting(self, session: TableSession, row: dict) -> bool:
        """Seat one waiting player; ends their wait with a message if that is impossible."""
        uid = row["user_id"]
        found = await self._player_user(uid)
        buyin = buyin_for(found[1], row["stake"]) if found else None
        if found is None or buyin is None:
            await self._drop(row, "no_chips", "public.dropped_no_chips")
            return False
        if await self.store.restriction_of(uid):
            await self._drop(row, "restricted", "public.dropped_restricted")
            return False
        try:
            await self.mgr.join(session.table_id, found[0], buyin, queue_id=row["id"])
        except UserError as exc:
            if exc.key == "table.open_dm_first":
                await self.store.cancel_queue(uid, "cancelled", "no_dm")  # cannot message them at all
            elif exc.key in ("table.full", "error.table_gone"):
                return False  # still waiting; another table may take them
            elif exc.key != "public.queue_gone":
                await self._drop(row, exc.key[:40], "public.dropped_other")
            return False
        log.info("public: waiting user seated at table %s", session.table_id)
        return True

    async def _drop(self, row: dict, reason: str, key: str) -> None:
        if await self.store.cancel_queue(row["user_id"], "cancelled", reason):
            lang = await self.store.get_language(row["user_id"])
            await self.notify.send(row["user_id"], t(lang, key), [[(t(lang, "public.btn.lobby"), f"p:l:{row['lobby']}")]])

    async def _try_open_table(self, lobby: str, stake: str) -> TableSession | None:
        """Open a new public table if at least MIN_PLAYERS compatible players wait (lock held)."""
        waiting = await self.store.waiting_for(lobby, stake)
        viable = []
        for row in waiting:
            found = await self._player_user(row["user_id"])
            if found and buyin_for(found[1], stake) is not None:
                viable.append(row)
            else:
                await self._drop(row, "no_chips", "public.dropped_no_chips")
        if len(viable) < MIN_PLAYERS:
            return None
        sb, bb, lo, hi = stake_limits(stake)
        seats = self.settings.public_seats
        table_id = await self.store.create_public_table(lobby, stake, viable[0]["user_id"], sb, bb, lo, hi, seats)
        session = TableSession(table_id, 0, viable[0]["user_id"], lobby, sb, bb, lo, hi, seats,
                               kind="public", lobby=lobby, stake=stake)
        self.mgr.sessions[table_id] = session
        for row in viable[:seats]:
            await self._seat_waiting(session, row)
        if len(session.seats) < MIN_PLAYERS:
            # Somebody became unreachable between the check and the seat: undo cleanly.
            survivors = [s.user_id for s in session.ordered_seats()]
            async with session.lock:
                await self.mgr._close(session, "not_enough", announce_key="public.closed_not_enough")
            for uid in survivors:
                with contextlib.suppress(AlreadyQueued, AlreadySeated):
                    await self.store.enqueue(uid, lobby, stake)
            return None
        async with session.lock:
            session.status = "running"
            await self.store.set_table_running(table_id)
            await self.mgr._announce(session, t(lobby, "public.table_opened", no=table_id, n=len(session.seats),
                                                sb=sb, bb=bb, turn=self.settings.turn_seconds))
            if session.next_hand_task is None:
                self.mgr._schedule_next_hand(session)
        log.info("public: opened table %s (%s/%s) with %d players", table_id, lobby, stake, len(session.seats))
        return session

    # ================================================================ reports
    async def report_targets(self, user_id: int, table_id: int) -> list[dict]:
        return await self.store.report_targets(user_id, table_id)

    async def report(self, user_id: int, seat_id: int, reason: str) -> dict:
        """File a report. Never changes the game, a balance or access by itself."""
        hand_no = None
        seat_row = await self.store.db.fetchone("SELECT table_id FROM seats WHERE id = ?", (seat_id,))
        if seat_row:
            session = self.mgr.sessions.get(seat_row["table_id"])
            hand_no = session.hand_no if session else None
        outcome, report = await self.store.create_report(user_id, seat_id, reason, hand_no, REPORTS_PER_DAY)
        if outcome == "duplicate":
            raise UserError("public.report_duplicate")
        if outcome == "limit":
            raise UserError("public.report_limit", n=REPORTS_PER_DAY)
        if outcome != "ok" or report is None:
            raise UserError("error.outdated")
        log.info("public: report #%s filed (%s)", report["id"], reason)
        return report

    def stats(self) -> dict[str, Any]:
        tables = [s for s in self.mgr.sessions.values() if s.public]
        return {"public_tables": len(tables), "public_seated": sum(len(s.seats) for s in tables)}
