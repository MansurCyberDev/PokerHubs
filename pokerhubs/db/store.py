"""All persistent operations. Every chip movement is atomic and idempotent.

Chip model
----------
* ``players.current_balance`` is the wallet.
* Sitting at a table moves the chosen buy-in from the wallet to
  ``seats.stack`` (ledger kind ``buyin``).
* While a hand is played the engine works on an in-memory copy of the seat
  stacks. Nothing is written to the seats until the hand completes, when
  ``complete_hand`` applies every player's ``delta`` in one transaction,
  guarded by ``hands.status`` so a result can never be applied twice.
* Leaving the table moves the seat stack back to the wallet (``cashout``),
  guarded by ``seats.status``. A crashed hand is simply voided: seat stacks
  still hold their pre-hand values, so cash-out returns exactly what each
  player had before the interrupted hand.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from .database import Database


class StoreError(Exception):
    pass


class InsufficientChips(StoreError):
    pass


class AlreadySeated(StoreError):
    pass


class TableExists(StoreError):
    pass


class NotFound(StoreError):
    pass


class AlreadyQueued(StoreError):
    pass


class QueueGone(StoreError):
    """The queue entry a seat was reserved for is no longer waiting (cancelled or expired)."""


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat(timespec="seconds")


def _utc(dt: datetime) -> str:
    """ISO text in UTC, comparable with the stored timestamps whatever the input zone."""
    return iso(dt.astimezone(UTC))


@dataclass
class SeatRow:
    id: int
    table_id: int
    user_id: int
    seat_no: int
    stack: int


class Store:
    def __init__(self, db: Database, starting_balance: int = 1000, daily_bonus: int = 500, win_gold: int = 5,
                 daily_gold: int = 20):
        self.db = db
        self.starting_balance = starting_balance
        self.daily_bonus = daily_bonus
        self.win_gold = win_gold
        self.daily_gold = daily_gold

    # ================================================================ wallet
    async def _wallet(self, conn: aiosqlite.Connection, user_id: int, delta: int, kind: str, ref: str,
                      currency: str = "chips") -> int:
        """Change a balance inside an open transaction and write a ledger row.

        Raises InsufficientChips if the balance would become negative and
        StoreError("duplicate") if the same (kind, ref) was already applied.
        """
        column = "current_balance" if currency == "chips" else "gold"
        cur = await conn.execute(
            f"UPDATE players SET {column} = {column} + ? WHERE user_id = ? AND {column} + ? >= 0",
            (delta, user_id, delta),
        )
        if cur.rowcount != 1:
            exists = await (await conn.execute("SELECT 1 FROM players WHERE user_id = ?", (user_id,))).fetchone()
            if not exists:
                raise NotFound(f"player {user_id}")
            raise InsufficientChips(f"user {user_id} cannot pay {-delta} {currency}")
        row = await (await conn.execute(f"SELECT {column} FROM players WHERE user_id = ?", (user_id,))).fetchone()
        assert row is not None
        balance = int(row[0])
        try:
            await conn.execute(
                "INSERT INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, currency, delta, balance, kind, ref, iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise StoreError("duplicate ledger operation") from exc
        return balance

    # =============================================================== players
    async def ensure_player(self, user_id: int, username: str | None, first_name: str | None) -> dict:
        row = await self.get_player(user_id)
        if row is None:
            async with self.db.tx() as conn:
                cur = await conn.execute(
                    "INSERT OR IGNORE INTO players (user_id, username, first_name, current_balance, gold, created_at)"
                    " VALUES (?, ?, ?, 0, 0, ?)",
                    (user_id, username or "", first_name or "", iso()),
                )
                if cur.rowcount == 1 and self.starting_balance:
                    await self._wallet(conn, user_id, self.starting_balance, "signup", str(user_id))
        elif (username or "") != (row["username"] or "") or (first_name or "") != (row["first_name"] or ""):
            async with self.db.tx() as conn:
                await conn.execute(
                    "UPDATE players SET username = ?, first_name = ? WHERE user_id = ?",
                    (username or "", first_name or row["first_name"] or "", user_id),
                )
        player = await self.get_player(user_id)
        assert player is not None
        return player

    async def get_player(self, user_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM players WHERE user_id = ?", (user_id,))

    async def get_language(self, user_id: int) -> str:
        lang = await self.db.scalar("SELECT language FROM players WHERE user_id = ?", (user_id,))
        return lang if lang in ("ru", "en") else "ru"

    async def set_language(self, user_id: int, lang: str) -> None:
        if lang not in ("ru", "en"):
            raise ValueError(lang)
        async with self.db.tx() as conn:
            await conn.execute("UPDATE players SET language = ? WHERE user_id = ?", (lang, user_id))

    async def find_player(self, query: str) -> list[dict]:
        q = query.strip().lstrip("@")
        if q.isascii() and q.isdigit() and len(q) <= 18:
            return await self.db.fetchall("SELECT * FROM players WHERE user_id = ?", (int(q),))
        like = f"%{q}%"
        return await self.db.fetchall(
            "SELECT * FROM players WHERE username LIKE ? COLLATE NOCASE OR first_name LIKE ? COLLATE NOCASE ORDER BY user_id LIMIT 20",
            (like, like),
        )

    async def list_players(self, offset: int = 0, limit: int = 20) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM players ORDER BY user_id LIMIT ? OFFSET ?", (limit, offset))

    async def count_players(self) -> int:
        return int(await self.db.scalar("SELECT COUNT(*) FROM players") or 0)

    async def all_user_ids(self) -> list[int]:
        return [r["user_id"] for r in await self.db.fetchall("SELECT user_id FROM players")]

    async def leaderboard(self, limit: int = 10) -> list[dict]:
        return await self.db.fetchall(
            "SELECT user_id, first_name, username, games_won, total_winnings FROM players ORDER BY total_winnings DESC, games_won DESC LIMIT ?",
            (limit,),
        )

    # ================================================================ bonus
    async def claim_daily_bonus(self, user_id: int, now: datetime | None = None) -> tuple[bool, int]:
        """Fixed free chips (and a little gold) once per 24 h. Returns (granted, amount_or_seconds_left)."""
        now = now or utcnow()
        cutoff = iso(now - timedelta(hours=24))
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "UPDATE players SET last_bonus = ? WHERE user_id = ? AND (last_bonus IS NULL OR last_bonus <= ?)",
                (iso(now), user_id, cutoff),
            )
            if cur.rowcount == 1:
                await self._wallet(conn, user_id, self.daily_bonus, "daily_bonus", iso(now))
                if self.daily_gold:
                    await self._wallet(conn, user_id, self.daily_gold, "daily_bonus", iso(now), currency="gold")
                return True, self.daily_bonus
            row = await (await conn.execute("SELECT last_bonus FROM players WHERE user_id = ?", (user_id,))).fetchone()
        if row is None:
            raise NotFound(f"player {user_id}")
        last = datetime.fromisoformat(row[0])
        left = int((last + timedelta(hours=24) - now).total_seconds())
        return False, max(1, left)

    def bonus_ready(self, player: dict, now: datetime | None = None) -> bool:
        """True if the daily bonus can be claimed now (used to highlight the menu button)."""
        last = player.get("last_bonus")
        if not last:
            return True
        try:
            return datetime.fromisoformat(last) + timedelta(hours=24) <= (now or utcnow())
        except ValueError:
            return True

    # ================================================================ shop
    async def credit_stars_gold(self, user_id: int, gold: int, charge_id: str) -> bool:
        """Credit gold bought with Telegram Stars. Idempotent per charge id; False if already credited."""
        try:
            async with self.db.tx() as conn:
                await self._wallet(conn, user_id, gold, "stars_gold", charge_id, currency="gold")
        except StoreError as exc:
            if "duplicate" in str(exc):
                return False
            raise
        return True

    async def buy_cosmetic(self, user_id: int, kind: str, item_id: str, price: int) -> str:
        """Buy a card/table skin with gold. Returns 'bought' | 'owned' | 'no_gold'."""
        owned_col, active_col = ("owned_skins", "card_skin") if kind == "card" else ("owned_table_skins", "table_skin")
        async with self.db.tx() as conn:
            row = await (await conn.execute(f"SELECT {owned_col} FROM players WHERE user_id = ?", (user_id,))).fetchone()
            if row is None:
                raise NotFound(f"player {user_id}")
            owned = json.loads(row[0] or '["classic"]')
            if item_id in owned:
                return "owned"
            try:
                if price:
                    await self._wallet(conn, user_id, -price, f"buy_{kind}_skin", item_id, currency="gold")
            except InsufficientChips:
                return "no_gold"
            owned.append(item_id)
            await conn.execute(
                f"UPDATE players SET {owned_col} = ?, {active_col} = ? WHERE user_id = ?",
                (json.dumps(owned), item_id, user_id),
            )
        return "bought"

    async def equip_cosmetic(self, user_id: int, kind: str, item_id: str) -> bool:
        owned_col, active_col = ("owned_skins", "card_skin") if kind == "card" else ("owned_table_skins", "table_skin")
        async with self.db.tx() as conn:
            row = await (await conn.execute(f"SELECT {owned_col} FROM players WHERE user_id = ?", (user_id,))).fetchone()
            if row is None or item_id not in json.loads(row[0] or '["classic"]'):
                return False
            await conn.execute(f"UPDATE players SET {active_col} = ? WHERE user_id = ?", (item_id, user_id))
        return True

    # ================================================================ tables
    async def create_table(self, chat_id: int, creator_id: int, small_blind: int, big_blind: int,
                           min_buyin: int, max_buyin: int, max_seats: int, language: str) -> int:
        try:
            async with self.db.tx() as conn:
                cur = await conn.execute(
                    "INSERT INTO poker_tables (chat_id, creator_id, status, small_blind, big_blind, min_buyin, max_buyin,"
                    " max_seats, language, created_at)"
                    " VALUES (?, ?, 'lobby', ?, ?, ?, ?, ?, ?, ?)",
                    (chat_id, creator_id, small_blind, big_blind, min_buyin, max_buyin, max_seats, language, iso()),
                )
                return int(cur.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            raise TableExists(str(chat_id)) from exc

    async def update_table_settings(self, table_id: int, small_blind: int, big_blind: int, min_buyin: int,
                                    max_buyin: int, max_seats: int) -> None:
        async with self.db.tx() as conn:
            await conn.execute(
                "UPDATE poker_tables SET small_blind = ?, big_blind = ?, min_buyin = ?, max_buyin = ?, max_seats = ?"
                " WHERE id = ? AND status = 'lobby'",
                (small_blind, big_blind, min_buyin, max_buyin, max_seats, table_id),
            )

    async def get_table(self, table_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM poker_tables WHERE id = ?", (table_id,))

    async def open_table_for_chat(self, chat_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM poker_tables WHERE chat_id = ? AND status != 'closed'", (chat_id,))

    async def open_tables(self) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM poker_tables WHERE status != 'closed' ORDER BY id")

    async def set_table_running(self, table_id: int) -> None:
        async with self.db.tx() as conn:
            await conn.execute("UPDATE poker_tables SET status = 'running' WHERE id = ? AND status = 'lobby'", (table_id,))

    async def active_seats(self, table_id: int) -> list[SeatRow]:
        rows = await self.db.fetchall(
            "SELECT id, table_id, user_id, seat_no, stack FROM seats WHERE table_id = ? AND status = 'active' ORDER BY seat_no",
            (table_id,),
        )
        return [SeatRow(**r) for r in rows]

    async def seat_of_user(self, user_id: int) -> SeatRow | None:
        r = await self.db.fetchone(
            "SELECT id, table_id, user_id, seat_no, stack FROM seats WHERE user_id = ? AND status = 'active'", (user_id,)
        )
        return SeatRow(**r) if r else None

    async def sit_down(self, table_id: int, user_id: int, buyin: int, queue_id: int | None = None) -> SeatRow:
        """Move ``buyin`` from the wallet to a new seat in one transaction.

        With ``queue_id`` the player's waiting public-queue entry is marked seated in
        the same transaction, so a seat is taken and charged at most once per wait and
        never while the wait was already cancelled.
        """
        if buyin <= 0:
            raise ValueError("buy-in must be positive")
        try:
            async with self.db.tx() as conn:
                if queue_id is not None:
                    q = await conn.execute(
                        "UPDATE public_queue SET status = 'seated', table_id = ?, updated_at = ?"
                        " WHERE id = ? AND user_id = ? AND status = 'waiting'",
                        (table_id, iso(), queue_id, user_id),
                    )
                    if q.rowcount != 1:
                        raise QueueGone(str(queue_id))
                table = await (await conn.execute(
                    "SELECT status, max_seats, min_buyin, max_buyin FROM poker_tables WHERE id = ?", (table_id,)
                )).fetchone()
                if table is None or table[0] == "closed":
                    raise NotFound(f"table {table_id}")
                if not table[2] <= buyin <= table[3]:
                    raise ValueError("buy-in outside table limits")
                taken = [r[0] for r in await (await conn.execute(
                    "SELECT seat_no FROM seats WHERE table_id = ? AND status = 'active'", (table_id,)
                )).fetchall()]
                if len(taken) >= table[1]:
                    raise StoreError("table is full")
                seat_no = next(i for i in range(table[1]) if i not in taken)
                cur = await conn.execute(
                    "INSERT INTO seats (table_id, user_id, seat_no, stack, buyin_total, status, joined_at) VALUES (?, ?, ?, ?, ?, 'active', ?)",
                    (table_id, user_id, seat_no, buyin, buyin, iso()),
                )
                seat_id = int(cur.lastrowid or 0)
                await self._wallet(conn, user_id, -buyin, "buyin", f"seat:{seat_id}")
        except sqlite3.IntegrityError as exc:
            raise AlreadySeated(str(user_id)) from exc
        return SeatRow(seat_id, table_id, user_id, seat_no, buyin)

    async def stand_up(self, seat_id: int) -> int:
        """Return the seat stack to the wallet. Idempotent: 0 on a repeat call."""
        async with self.db.tx() as conn:
            return await self._stand_up(conn, seat_id)

    async def _stand_up(self, conn: aiosqlite.Connection, seat_id: int) -> int:
        row = await (await conn.execute("SELECT user_id, stack FROM seats WHERE id = ? AND status = 'active'", (seat_id,))).fetchone()
        if row is None:
            return 0
        user_id, stack = row
        cur = await conn.execute(
            "UPDATE seats SET status = 'left', cashout = stack, stack = 0, left_at = ? WHERE id = ? AND status = 'active'",
            (iso(), seat_id),
        )
        if cur.rowcount != 1:
            return 0
        if stack:
            await self._wallet(conn, user_id, stack, "cashout", f"seat:{seat_id}")
        return int(stack)

    async def close_table(self, table_id: int, reason: str) -> dict[int, int]:
        """Void any running hand, cash everybody out, close. Returns user -> chips returned."""
        returned: dict[int, int] = {}
        async with self.db.tx() as conn:
            await conn.execute(
                "UPDATE hands SET status = 'voided', finished_at = ? WHERE table_id = ? AND status = 'in_progress'",
                (iso(), table_id),
            )
            seats = await (await conn.execute(
                "SELECT id, user_id FROM seats WHERE table_id = ? AND status = 'active'", (table_id,)
            )).fetchall()
            for seat_id, user_id in seats:
                returned[user_id] = await self._stand_up(conn, seat_id)
            await conn.execute(
                "UPDATE poker_tables SET status = 'closed', closed_at = ?, close_reason = ? WHERE id = ? AND status != 'closed'",
                (iso(), reason, table_id),
            )
        return returned

    async def create_public_table(self, lobby: str, stake: str, creator_id: int, small_blind: int, big_blind: int,
                                  min_buyin: int, max_buyin: int, max_seats: int) -> int:
        """A public table has no chat (chat_id 0): everything is delivered in private messages."""
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "INSERT INTO poker_tables (chat_id, creator_id, status, small_blind, big_blind, min_buyin, max_buyin,"
                " max_seats, language, created_at, kind, lobby, stake)"
                " VALUES (0, ?, 'lobby', ?, ?, ?, ?, ?, ?, ?, 'public', ?, ?)",
                (creator_id, small_blind, big_blind, min_buyin, max_buyin, max_seats, lobby, iso(), lobby, stake),
            )
            return int(cur.lastrowid or 0)

    async def recover_after_restart(self) -> list[dict]:
        """Close every table left open by a crash or restart, refunding stacks."""
        out = []
        for table in await self.open_tables():
            returned = await self.close_table(table["id"], "restart")
            out.append({"table": table, "returned": returned})
        return out

    # ========================================================= public queue
    async def enqueue(self, user_id: int, lobby: str, stake: str) -> int:
        """Start waiting for a public seat. One wait per player; never while seated (DB-enforced)."""
        now = iso()
        try:
            async with self.db.tx() as conn:
                seated = await (await conn.execute(
                    "SELECT 1 FROM seats WHERE user_id = ? AND status = 'active'", (user_id,))).fetchone()
                if seated:
                    raise AlreadySeated(str(user_id))
                cur = await conn.execute(
                    "INSERT INTO public_queue (user_id, lobby, stake, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'waiting', ?, ?)",
                    (user_id, lobby, stake, now, now),
                )
                return int(cur.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            if "active seat" in str(exc):
                raise AlreadySeated(str(user_id)) from exc
            raise AlreadyQueued(str(user_id)) from exc

    async def cancel_queue(self, user_id: int, status: str = "cancelled", reason: str = "") -> dict | None:
        """End a player's wait without touching any balance. Returns the entry or None if not waiting."""
        if status not in ("cancelled", "expired"):
            raise ValueError(status)
        async with self.db.tx() as conn:
            row = await (await conn.execute(
                "SELECT * FROM public_queue WHERE user_id = ? AND status = 'waiting'", (user_id,))).fetchone()
            if row is None:
                return None
            await conn.execute(
                "UPDATE public_queue SET status = ?, reason = ?, updated_at = ? WHERE id = ? AND status = 'waiting'",
                (status, reason[:100], iso(), row["id"]),
            )
        return dict(row)

    async def waiting_entry(self, user_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM public_queue WHERE user_id = ? AND status = 'waiting'", (user_id,))

    async def waiting_for(self, lobby: str, stake: str) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM public_queue WHERE status = 'waiting' AND lobby = ? AND stake = ? ORDER BY id", (lobby, stake)
        )

    async def queue_counts(self, lobby: str) -> dict[str, int]:
        rows = await self.db.fetchall(
            "SELECT stake, COUNT(*) AS n FROM public_queue WHERE status = 'waiting' AND lobby = ? GROUP BY stake", (lobby,)
        )
        return {r["stake"]: r["n"] for r in rows}

    async def stale_waits(self, older_than: datetime) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM public_queue WHERE status = 'waiting' AND created_at <= ? ORDER BY id", (iso(older_than),)
        )

    async def all_waiting(self) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM public_queue WHERE status = 'waiting' ORDER BY id")

    async def purge_old_public_records(self, now: datetime | None = None, queue_days: int = 30,
                                       report_days: int = 180) -> dict:
        """Retention: finished waits after ``queue_days``, reviewed reports after ``report_days``."""
        now = now or utcnow()
        async with self.db.tx() as conn:
            q = await conn.execute("DELETE FROM public_queue WHERE status != 'waiting' AND updated_at < ?",
                                   (iso(now - timedelta(days=queue_days)),))
            r = await conn.execute("DELETE FROM player_reports WHERE status != 'open' AND reviewed_at < ?",
                                   (iso(now - timedelta(days=report_days)),))
            await conn.execute("DELETE FROM matchmaking_restrictions WHERE until < ?", (iso(now),))
        return {"queue": q.rowcount, "reports": r.rowcount}

    # ============================================== consent and restrictions
    async def has_consent(self, user_id: int, version: str) -> bool:
        return await self.db.scalar(
            "SELECT 1 FROM public_consents WHERE user_id = ? AND version = ?", (user_id, version)) is not None

    async def give_consent(self, user_id: int, version: str) -> None:
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO public_consents (user_id, version, accepted_at) VALUES (?, ?, ?)",
                (user_id, version, iso()),
            )

    async def restriction_of(self, user_id: int, now: datetime | None = None) -> dict | None:
        """An active public-matchmaking restriction (separate from the full ban)."""
        return await self.db.fetchone(
            "SELECT * FROM matchmaking_restrictions WHERE user_id = ? AND until > ?", (user_id, iso(now)))

    async def restrict_matchmaking(self, admin_id: int, user_id: int, hours: int, reason: str) -> str:
        until = iso(utcnow() + timedelta(hours=hours))
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT INTO matchmaking_restrictions (user_id, until, reason, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET until = excluded.until,"
                " reason = excluded.reason, created_by = excluded.created_by, created_at = excluded.created_at",
                (user_id, until, reason[:200], admin_id, iso()),
            )
            await self._admin_log(conn, admin_id, "mm_restrict", str(user_id), f"{hours}h {reason}")
        return until

    async def lift_restriction(self, admin_id: int, user_id: int) -> bool:
        async with self.db.tx() as conn:
            cur = await conn.execute("DELETE FROM matchmaking_restrictions WHERE user_id = ?", (user_id,))
            await self._admin_log(conn, admin_id, "mm_unrestrict", str(user_id), "")
            return cur.rowcount == 1

    # ================================================================ reports
    async def report_targets(self, reporter_id: int, table_id: int) -> list[dict]:
        """Opponents the reporter shared this public table with (seat ids, never Telegram ids)."""
        return await self.db.fetchall(
            "SELECT MAX(s.id) AS seat_id, p.first_name FROM seats s JOIN players p ON p.user_id = s.user_id"
            " JOIN poker_tables t ON t.id = s.table_id"
            " WHERE s.table_id = ? AND t.kind = 'public' AND s.user_id != ?"
            " AND EXISTS (SELECT 1 FROM seats me WHERE me.table_id = s.table_id AND me.user_id = ?)"
            " GROUP BY s.user_id ORDER BY MIN(s.id)",
            (table_id, reporter_id, reporter_id),
        )

    async def create_report(self, reporter_id: int, seat_id: int, reason: str, hand_no: int | None,
                            daily_limit: int = 5) -> tuple[str, dict | None]:
        """File a report about the player of ``seat_id``.

        Returns ('ok' | 'duplicate' | 'limit' | 'invalid', report). Valid only for an
        opponent at a public table the reporter also sat at; one report per
        reporter, opponent and table; at most ``daily_limit`` reports a day.
        """
        if reason not in ("collusion", "stalling", "name", "other"):
            return "invalid", None
        now = utcnow()
        async with self.db.tx() as conn:
            target = await (await conn.execute(
                "SELECT s.user_id, s.table_id FROM seats s JOIN poker_tables t ON t.id = s.table_id"
                " WHERE s.id = ? AND t.kind = 'public'", (seat_id,))).fetchone()
            if target is None or target[0] == reporter_id:
                return "invalid", None
            reported_id, table_id = int(target[0]), int(target[1])
            shared = await (await conn.execute(
                "SELECT 1 FROM seats WHERE table_id = ? AND user_id = ?", (table_id, reporter_id))).fetchone()
            if shared is None:
                return "invalid", None
            dup = await (await conn.execute(
                "SELECT 1 FROM player_reports WHERE reporter_id = ? AND reported_id = ? AND table_id = ?",
                (reporter_id, reported_id, table_id))).fetchone()
            if dup:
                return "duplicate", None
            recent = await (await conn.execute(
                "SELECT COUNT(*) FROM player_reports WHERE reporter_id = ? AND created_at > ?",
                (reporter_id, iso(now - timedelta(hours=24))))).fetchone()
            if recent and recent[0] >= daily_limit:
                return "limit", None
            cur = await conn.execute(
                "INSERT INTO player_reports (reporter_id, reported_id, table_id, hand_no, reason, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'open', ?)",
                (reporter_id, reported_id, table_id, hand_no, reason, iso(now)),
            )
            report_id = int(cur.lastrowid or 0)
        return "ok", {"id": report_id, "reported_id": reported_id, "table_id": table_id, "reason": reason}

    async def open_reports(self, limit: int = 20) -> list[dict]:
        """Open reports for moderators, with how many distinct players reported the same person."""
        return await self.db.fetchall(
            "SELECT r.*, p.first_name AS reported_name,"
            " (SELECT COUNT(DISTINCT reporter_id) FROM player_reports x WHERE x.reported_id = r.reported_id"
            "  AND x.status = 'open') AS reporters"
            " FROM player_reports r JOIN players p ON p.user_id = r.reported_id"
            " WHERE r.status = 'open' ORDER BY r.id LIMIT ?",
            (limit,),
        )

    async def get_report(self, report_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM player_reports WHERE id = ?", (report_id,))

    async def resolve_report(self, report_id: int, admin_id: int, status: str) -> dict | None:
        if status not in ("dismissed", "actioned"):
            raise ValueError(status)
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "UPDATE player_reports SET status = ?, reviewed_at = ?, reviewed_by = ? WHERE id = ? AND status = 'open'",
                (status, iso(), admin_id, report_id),
            )
            if cur.rowcount != 1:
                return None
            await self._admin_log(conn, admin_id, f"report_{status}", str(report_id), "")
        return await self.get_report(report_id)

    # ================================================================= hands
    async def start_hand(self, hand_id: str, table_id: int, hand_no: int, participants: Sequence[dict]) -> None:
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT INTO hands (id, table_id, hand_no, status, started_at, summary) VALUES (?, ?, ?, 'in_progress', ?, ?)",
                (hand_id, table_id, hand_no, iso(), json.dumps({"participants": list(participants)})),
            )

    async def void_hand(self, hand_id: str) -> bool:
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "UPDATE hands SET status = 'voided', finished_at = ? WHERE id = ? AND status = 'in_progress'", (iso(), hand_id)
            )
            return cur.rowcount == 1

    async def complete_hand(self, hand_id: str, table_id: int, chat_id: int, seat_ids: dict[int, int],
                            results: Iterable[Any], summary: dict, button_user_id: int | None) -> bool:
        """Atomically apply a finished hand. Returns False if it was already applied.

        ``results`` are engine SeatResult objects; ``seat_ids`` maps user -> seat id.
        """
        results = list(results)
        if sum(r.payout - r.contributed for r in results) != 0:
            raise StoreError("hand result does not conserve chips")
        now = iso()
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "UPDATE hands SET status = 'complete', finished_at = ?, pot = ?, summary = ? WHERE id = ? AND status = 'in_progress'",
                (now, sum(r.contributed for r in results), json.dumps(summary, ensure_ascii=False), hand_id),
            )
            if cur.rowcount != 1:
                return False
            for r in results:
                delta = r.payout - r.contributed
                seat_id = seat_ids[r.user_id]
                upd = await conn.execute(
                    "UPDATE seats SET stack = stack + ? WHERE id = ? AND status = 'active' AND stack = ?",
                    (delta, seat_id, r.start_stack),
                )
                if upd.rowcount != 1:
                    raise StoreError(f"seat {seat_id} stack changed during the hand")
                won = delta > 0
                await conn.execute(
                    "UPDATE players SET games_played = games_played + 1, games_won = games_won + ?,"
                    " total_winnings = total_winnings + ?, biggest_win = MAX(biggest_win, ?) WHERE user_id = ?",
                    (1 if won else 0, max(0, delta), max(0, delta), r.user_id),
                )
                await conn.execute(
                    "INSERT INTO hand_history (chat_id, user_id, hand_data, result, amount, timestamp, hand_id, table_id,"
                    " seat_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        chat_id, r.user_id,
                        json.dumps({"hole": [c.code for c in r.hole], "board": summary.get("board", []),
                                    "hand": r.hand.name_key if r.hand else None, "contributed": r.contributed,
                                    "payout": r.payout}),
                        "win" if won else ("split" if delta == 0 and r.payout else "loss" if delta < 0 else "even"),
                        delta, now, hand_id, table_id, seat_id,
                    ),
                )
                if won and self.win_gold:
                    await self._wallet(conn, r.user_id, self.win_gold, "win_gold", hand_id, currency="gold")
            await conn.execute(
                "UPDATE poker_tables SET hands_played = hands_played + 1, button_user_id = ? WHERE id = ?",
                (button_user_id, table_id),
            )
        return True

    async def recent_hands(self, user_id: int, limit: int = 10) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM hand_history WHERE user_id = ? AND hand_id IS NOT NULL ORDER BY id DESC LIMIT ?", (user_id, limit)
        )

    async def table_results(self, table_id: int) -> list[dict]:
        return await self.db.fetchall(
            "SELECT s.user_id, p.first_name, s.buyin_total, COALESCE(s.cashout, s.stack) AS final"
            " FROM seats s JOIN players p ON p.user_id = s.user_id WHERE s.table_id = ? ORDER BY s.id",
            (table_id,),
        )

    # ============================================================= referrals
    async def register_referral(self, invitee_id: int, inviter_id: int, now: datetime | None = None,
                                new_window: timedelta = timedelta(hours=24)) -> str:
        """Link a player who arrived by ``t.me/<bot>?start=ref_<inviter>``.

        Returns 'ok' | 'self' | 'unknown' | 'already' | 'not_new'. Only a fresh
        account counts: created within ``new_window`` and never seated at a table.
        Nobody is paid here; see :meth:`settle_referrals`.
        """
        if invitee_id == inviter_id:
            return "self"
        now = now or utcnow()
        async with self.db.tx() as conn:
            inviter = await (await conn.execute(
                "SELECT 1 FROM players WHERE user_id = ? AND user_id NOT IN (SELECT user_id FROM banned_users)",
                (inviter_id,))).fetchone()
            if inviter is None:
                return "unknown"
            if await (await conn.execute("SELECT 1 FROM referrals WHERE invitee_id = ?", (invitee_id,))).fetchone():
                return "already"
            row = await (await conn.execute("SELECT created_at FROM players WHERE user_id = ?", (invitee_id,))).fetchone()
            if row is None or not row[0]:
                return "not_new"
            try:
                created = datetime.fromisoformat(row[0])
            except ValueError:
                return "not_new"
            played = await (await conn.execute("SELECT 1 FROM seats WHERE user_id = ? LIMIT 1", (invitee_id,))).fetchone()
            if played or now - created > new_window:
                return "not_new"
            await conn.execute(
                "INSERT INTO referrals (invitee_id, inviter_id, status, created_at) VALUES (?, ?, 'pending', ?)",
                (invitee_id, inviter_id, iso(now)),
            )
        return "ok"

    async def settle_referrals(self, user_ids: Iterable[int], hands_needed: int, invitee_reward: tuple[int, int],
                               inviter_reward: tuple[int, int], monthly_cap: int,
                               now: datetime | None = None) -> list[dict]:
        """Pay pending referrals whose invitee has now played ``hands_needed`` hands.

        Rewards are (chips, gold). The invitee is always paid; the inviter only
        while under ``monthly_cap`` rewarded friends this calendar month (UTC) and
        not banned. Idempotent: the status flip and unique ledger refs guard it.
        """
        now = now or utcnow()
        month_start = iso(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        paid: list[dict] = []
        ids = sorted(set(user_ids))
        if not ids:
            return paid
        marks = ",".join("?" * len(ids))
        pending = await self.db.fetchall(
            f"SELECT invitee_id, inviter_id FROM referrals WHERE status = 'pending' AND invitee_id IN ({marks})", ids)
        for ref in pending:
            invitee, inviter = int(ref["invitee_id"]), int(ref["inviter_id"])
            async with self.db.tx() as conn:
                count = await (await conn.execute(
                    "SELECT COUNT(*) FROM hand_history WHERE user_id = ? AND hand_id IS NOT NULL", (invitee,)
                )).fetchone()
                hands = int(count[0]) if count else 0
                if hands < hands_needed:
                    continue
                cur = await conn.execute(
                    "UPDATE referrals SET status = 'rewarded', rewarded_at = ? WHERE invitee_id = ? AND status = 'pending'",
                    (iso(now), invitee),
                )
                if cur.rowcount != 1:
                    continue
                chips, gold = invitee_reward
                if chips:
                    await self._wallet(conn, invitee, chips, "ref_welcome", str(invitee))
                if gold:
                    await self._wallet(conn, invitee, gold, "ref_welcome", str(invitee), currency="gold")
                row = await (await conn.execute(
                    "SELECT COUNT(*) FROM referrals WHERE inviter_id = ? AND inviter_paid = 1 AND rewarded_at >= ?",
                    (inviter, month_start))).fetchone()
                already = int(row[0]) if row else 0
                banned = await (await conn.execute("SELECT 1 FROM banned_users WHERE user_id = ?", (inviter,))).fetchone()
                inviter_paid = already < monthly_cap and not banned
                if inviter_paid:
                    await conn.execute("UPDATE referrals SET inviter_paid = 1 WHERE invitee_id = ?", (invitee,))
                    chips, gold = inviter_reward
                    if chips:
                        await self._wallet(conn, inviter, chips, "ref_reward", str(invitee))
                    if gold:
                        await self._wallet(conn, inviter, gold, "ref_reward", str(invitee), currency="gold")
            paid.append({"invitee_id": invitee, "inviter_id": inviter, "inviter_paid": inviter_paid})
        return paid

    async def referral_of(self, invitee_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM referrals WHERE invitee_id = ?", (invitee_id,))

    async def referral_stats(self, inviter_id: int) -> dict:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS invited, COALESCE(SUM(status = 'rewarded'), 0) AS rewarded,"
            " COALESCE(SUM(status = 'pending'), 0) AS pending, COALESCE(SUM(inviter_paid), 0) AS paid"
            " FROM referrals WHERE inviter_id = ?", (inviter_id,))
        return {k: int(row[k] or 0) for k in ("invited", "rewarded", "pending", "paid")} if row else \
            {"invited": 0, "rewarded": 0, "pending": 0, "paid": 0}

    async def hands_played(self, user_id: int) -> int:
        return int(await self.db.scalar(
            "SELECT COUNT(*) FROM hand_history WHERE user_id = ? AND hand_id IS NOT NULL", (user_id,)) or 0)

    # ========================================================= monthly top
    async def get_meta(self, key: str) -> str | None:
        return await self.db.scalar("SELECT value FROM app_meta WHERE key = ?", (key,))

    async def month_standings(self, start: datetime, end: datetime, min_hands: int, limit: int | None = None) -> list[dict]:
        """Players ranked by net chips won in completed hands in [start, end).

        Only players with at least ``min_hands`` hands and a positive result
        qualify; banned players never do. Ties: more hands, then earlier signup.
        """
        sql = (
            "SELECT h.user_id, SUM(h.amount) AS score, COUNT(*) AS hands, p.first_name, p.username"
            " FROM hand_history h JOIN players p ON p.user_id = h.user_id"
            " WHERE h.hand_id IS NOT NULL AND h.timestamp >= ? AND h.timestamp < ?"
            " AND h.user_id NOT IN (SELECT user_id FROM banned_users)"
            " GROUP BY h.user_id HAVING COUNT(*) >= ? AND SUM(h.amount) > 0"
            " ORDER BY score DESC, hands DESC, h.user_id"
        )
        params: list[Any] = [_utc(start), _utc(end), min_hands]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return await self.db.fetchall(sql, params)

    async def month_result_of(self, user_id: int, start: datetime, end: datetime) -> dict:
        row = await self.db.fetchone(
            "SELECT COALESCE(SUM(amount), 0) AS score, COUNT(*) AS hands FROM hand_history"
            " WHERE user_id = ? AND hand_id IS NOT NULL AND timestamp >= ? AND timestamp < ?",
            (user_id, _utc(start), _utc(end)))
        return {"score": int(row["score"]), "hands": int(row["hands"])} if row else {"score": 0, "hands": 0}

    async def month_players(self, start: datetime, end: datetime) -> list[int]:
        rows = await self.db.fetchall(
            "SELECT DISTINCT user_id FROM hand_history WHERE hand_id IS NOT NULL AND timestamp >= ? AND timestamp < ?",
            (_utc(start), _utc(end)))
        return [int(r["user_id"]) for r in rows]

    async def month_paid(self, month: str) -> dict | None:
        return await self.db.fetchone("SELECT * FROM monthly_payouts WHERE month = ?", (month,))

    async def pay_month(self, month: str, start: datetime, end: datetime, min_hands: int,
                        prizes: Sequence[dict]) -> list[dict] | None:
        """Pay the month's prizes once. Returns the awards, or None if already paid.

        ``prizes[i]`` is the prize for place i+1: {"chips", "gold", "item"}; item
        is an exclusive table skin id or None. Standings, the payout guard row,
        the awards and every wallet change are written in one transaction.
        """
        winners = await self.month_standings(start, end, min_hands, limit=len(prizes))
        awards: list[dict] = []
        try:
            async with self.db.tx() as conn:
                await conn.execute(
                    "INSERT INTO monthly_payouts (month, winners, paid_at) VALUES (?, ?, ?)", (month, len(winners), iso()))
                for place, (row, prize) in enumerate(zip(winners, prizes, strict=False), start=1):
                    uid = int(row["user_id"])
                    if prize["chips"]:
                        await self._wallet(conn, uid, prize["chips"], "monthly_prize", month)
                    if prize["gold"]:
                        await self._wallet(conn, uid, prize["gold"], "monthly_prize", month, currency="gold")
                    if prize.get("item"):
                        await self._grant_table_skin(conn, uid, prize["item"])
                    await conn.execute(
                        "INSERT INTO monthly_awards (month, place, user_id, score, hands, chips, gold, item)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (month, place, uid, row["score"], row["hands"], prize["chips"], prize["gold"], prize.get("item")),
                    )
                    awards.append({"place": place, "user_id": uid, "score": int(row["score"]), "hands": int(row["hands"]),
                                   "first_name": row["first_name"], "username": row["username"], **prize})
        except sqlite3.IntegrityError:
            return None
        return awards

    async def mark_month_announced(self, month: str) -> None:
        async with self.db.tx() as conn:
            await conn.execute("UPDATE monthly_payouts SET announced_at = ? WHERE month = ?", (iso(), month))

    async def month_awards(self, month: str) -> list[dict]:
        return await self.db.fetchall(
            "SELECT a.*, p.first_name, p.username FROM monthly_awards a JOIN players p ON p.user_id = a.user_id"
            " WHERE a.month = ? ORDER BY a.place", (month,))

    async def awards_of(self, user_id: int) -> dict[int, int]:
        """How many times the player finished 1st, 2nd, 3rd... (place -> count)."""
        rows = await self.db.fetchall(
            "SELECT place, COUNT(*) AS n FROM monthly_awards WHERE user_id = ? GROUP BY place", (user_id,))
        return {int(r["place"]): int(r["n"]) for r in rows}

    async def _grant_table_skin(self, conn: aiosqlite.Connection, user_id: int, item_id: str) -> None:
        """Give (and equip) a table skin that is not sold in the shop."""
        row = await (await conn.execute("SELECT owned_table_skins FROM players WHERE user_id = ?", (user_id,))).fetchone()
        owned = json.loads((row[0] if row else None) or '["classic"]')
        if item_id not in owned:
            owned.append(item_id)
        await conn.execute("UPDATE players SET owned_table_skins = ?, table_skin = ? WHERE user_id = ?",
                           (json.dumps(owned), item_id, user_id))

    # ============================================================ moderation
    async def is_banned(self, user_id: int) -> bool:
        return await self.db.scalar("SELECT 1 FROM banned_users WHERE user_id = ?", (user_id,)) is not None

    async def ban(self, user_id: int, reason: str, admin_id: int) -> bool:
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO banned_users (user_id, reason, banned_by, banned_at) VALUES (?, ?, ?, ?)",
                (user_id, reason, admin_id, iso()),
            )
            await self._admin_log(conn, admin_id, "ban", str(user_id), reason)
            return cur.rowcount == 1

    async def unban(self, user_id: int, admin_id: int) -> bool:
        async with self.db.tx() as conn:
            cur = await conn.execute("DELETE FROM banned_users WHERE user_id = ?", (user_id,))
            await self._admin_log(conn, admin_id, "unban", str(user_id), "")
            return cur.rowcount == 1

    async def admin_grant_chips(self, admin_id: int, user_id: int, amount: int, reason: str) -> int:
        """Audited manual correction of a wallet (support refunds). Never touches hands."""
        async with self.db.tx() as conn:
            # A unique ref per correction: two grants in the same second are two separate corrections.
            balance = await self._wallet(conn, user_id, amount, "admin_adjust", f"{iso()}:{admin_id}:{uuid.uuid4().hex}")
            await self._admin_log(conn, admin_id, "adjust_chips", str(user_id), f"{amount:+d} {reason}")
            return balance

    async def _admin_log(self, conn: aiosqlite.Connection, admin_id: int, action: str, target: str, details: str) -> None:
        await conn.execute(
            "INSERT INTO admin_log (admin_id, action, target, details, created_at) VALUES (?, ?, ?, ?, ?)",
            (admin_id, action, target, details[:500], iso()),
        )

    async def admin_log(self, admin_id: int, action: str, target: str = "", details: str = "") -> None:
        async with self.db.tx() as conn:
            await self._admin_log(conn, admin_id, action, target, details)

    async def recent_admin_log(self, limit: int = 20) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM admin_log ORDER BY id DESC LIMIT ?", (limit,))

    async def record_error(self, source: str, message: str) -> None:
        async with self.db.tx() as conn:
            await conn.execute(
                "INSERT INTO app_errors (created_at, source, message) VALUES (?, ?, ?)", (iso(), source[:100], message[:1000])
            )
            await conn.execute("DELETE FROM app_errors WHERE id <= (SELECT MAX(id) - 500 FROM app_errors)")

    async def recent_errors(self, limit: int = 10) -> list[dict]:
        return await self.db.fetchall("SELECT * FROM app_errors ORDER BY id DESC LIMIT ?", (limit,))

    async def stats(self) -> dict:
        q = self.db.scalar
        return {
            "players": await q("SELECT COUNT(*) FROM players"),
            "banned": await q("SELECT COUNT(*) FROM banned_users"),
            "open_tables": await q("SELECT COUNT(*) FROM poker_tables WHERE status != 'closed'"),
            "hands_total": await q("SELECT COUNT(*) FROM hands WHERE status = 'complete'"),
            "hands_24h": await q("SELECT COUNT(*) FROM hands WHERE status = 'complete' AND finished_at >= ?",
                                 (iso(utcnow() - timedelta(hours=24)),)),
            "wallet_chips": await q("SELECT COALESCE(SUM(current_balance), 0) FROM players"),
            "table_chips": await q("SELECT COALESCE(SUM(stack), 0) FROM seats WHERE status = 'active'"),
            "issues_pending": await q("SELECT COUNT(*) FROM issue_messages WHERE status = 'pending'"),
            "legacy_payments": await q("SELECT COUNT(*) FROM kaspi_payments"),
            "public_tables": await q("SELECT COUNT(*) FROM poker_tables WHERE status != 'closed' AND kind = 'public'"),
            "public_waiting": await q("SELECT COUNT(*) FROM public_queue WHERE status = 'waiting'"),
            "reports_open": await q("SELECT COUNT(*) FROM player_reports WHERE status = 'open'"),
            "referrals_pending": await q("SELECT COUNT(*) FROM referrals WHERE status = 'pending'"),
            "referrals_rewarded": await q("SELECT COUNT(*) FROM referrals WHERE status = 'rewarded'"),
        }

    async def legacy_payments_summary(self) -> dict:
        """Aggregates only: the archived Kaspi records hold personal data."""
        rows = await self.db.fetchall(
            "SELECT status, COUNT(*) AS n, COALESCE(SUM(amount_kzt), 0) AS kzt FROM kaspi_payments GROUP BY status"
        )
        return {r["status"]: {"count": r["n"], "kzt": r["kzt"]} for r in rows}

    # ================================================================ support
    async def create_issue(self, user_id: int, username: str, first_name: str, message: str) -> int:
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "INSERT INTO issue_messages (user_id, username, first_name, message, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
                (user_id, username, first_name, message[:2000], iso()),
            )
            return int(cur.lastrowid or 0)

    async def pending_issues(self, limit: int = 20) -> list[dict]:
        return await self.db.fetchall(
            "SELECT * FROM issue_messages WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,)
        )

    async def get_issue(self, issue_id: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM issue_messages WHERE id = ?", (issue_id,))

    async def reply_issue(self, issue_id: int, admin_id: int, reply: str) -> dict | None:
        async with self.db.tx() as conn:
            cur = await conn.execute(
                "UPDATE issue_messages SET status = 'replied', admin_reply = ?, replied_at = ?, replied_by = ? WHERE id = ? AND status = 'pending'",
                (reply[:2000], iso(), admin_id, issue_id),
            )
            if cur.rowcount != 1:
                return None
            await self._admin_log(conn, admin_id, "reply_issue", str(issue_id), "")
        return await self.get_issue(issue_id)

    # =============================================================== checks
    async def chip_audit(self) -> dict:
        """Consistency check used by tests and the admin panel.

        * every wallet equals the sum of its ledger entries (chips and gold);
        * no negative wallet or seat;
        * every active seat equals its buy-ins plus the net result of its
          completed hands (a seat never gains chips from outside a hand).
        """
        mismatched = await self.db.fetchall(
            "SELECT p.user_id, p.current_balance, p.gold,"
            " COALESCE((SELECT SUM(delta) FROM ledger l WHERE l.user_id = p.user_id AND l.currency = 'chips'), 0) AS chips_ledger,"
            " COALESCE((SELECT SUM(delta) FROM ledger l WHERE l.user_id = p.user_id AND l.currency = 'gold'), 0) AS gold_ledger"
            " FROM players p"
            " WHERE p.current_balance != chips_ledger OR p.gold != gold_ledger"
        )
        negative = await self.db.scalar("SELECT COUNT(*) FROM players WHERE current_balance < 0 OR gold < 0")
        neg_seats = await self.db.scalar("SELECT COUNT(*) FROM seats WHERE stack < 0")
        seat_mismatch = await self.db.scalar(
            "SELECT COUNT(*) FROM seats s WHERE s.status = 'active' AND s.stack != s.buyin_total +"
            " COALESCE((SELECT SUM(h.amount) FROM hand_history h WHERE h.seat_id = s.id), 0)"
        )
        return {"mismatched": mismatched, "negative_balances": negative, "negative_seats": neg_seats,
                "seat_mismatch": seat_mismatch,
                "ok": not mismatched and not negative and not neg_seats and not seat_mismatch}
