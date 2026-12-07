"""Versioned schema migrations (PRAGMA user_version).

Version 1 is the legacy schema of the original bot, created idempotently so
that both fresh databases and the existing production ``poker_stats.db``
converge on the same starting point. Later versions never drop user data.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import aiosqlite

log = logging.getLogger(__name__)

Migration = Callable[[aiosqlite.Connection], Awaitable[None]]


async def _script(conn: aiosqlite.Connection, sql: str) -> None:
    """Run statements one by one (executescript would COMMIT our transaction)."""
    for stmt in sql.split(";"):
        if stmt.strip():
            await conn.execute(stmt)


async def _columns(conn: aiosqlite.Connection, table: str) -> set[str]:
    async with conn.execute(f"PRAGMA table_info({table})") as cur:
        return {row[1] for row in await cur.fetchall()}


async def _v1_legacy(conn: aiosqlite.Connection) -> None:
    await _script(conn,
        """
        CREATE TABLE IF NOT EXISTS players (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            games_played INTEGER DEFAULT 0,
            games_won INTEGER DEFAULT 0,
            total_winnings INTEGER DEFAULT 0,
            biggest_win INTEGER DEFAULT 0,
            current_balance INTEGER DEFAULT 1000,
            gold INTEGER DEFAULT 0,
            card_skin TEXT DEFAULT 'classic',
            owned_skins TEXT DEFAULT '["classic"]',
            table_skin TEXT DEFAULT 'classic',
            owned_table_skins TEXT DEFAULT '["classic"]',
            language TEXT DEFAULT 'ru',
            last_bonus TEXT
        );
        CREATE TABLE IF NOT EXISTS hand_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER, user_id INTEGER, hand_data TEXT, result TEXT,
            amount INTEGER, timestamp TEXT
        );
        CREATE TABLE IF NOT EXISTS kaspi_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, username TEXT, first_name TEXT, item_type TEXT, item_id TEXT,
            amount_kzt INTEGER, amount_item INTEGER, status TEXT DEFAULT 'pending',
            receipt_photo_id TEXT, admin_comment TEXT, created_at TEXT, processed_at TEXT,
            processed_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS issue_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, username TEXT, first_name TEXT, message TEXT,
            status TEXT DEFAULT 'pending', admin_reply TEXT, created_at TEXT,
            replied_at TEXT, replied_by INTEGER
        );
        CREATE TABLE IF NOT EXISTS banned_users (
            user_id INTEGER PRIMARY KEY, reason TEXT, banned_by INTEGER,
            banned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ad_cooldowns (
            user_id INTEGER PRIMARY KEY, last_watched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cols = await _columns(conn, "players")
    for col, definition in [
        ("gold", "INTEGER DEFAULT 0"),
        ("card_skin", "TEXT DEFAULT 'classic'"),
        ("owned_skins", "TEXT DEFAULT '[\"classic\"]'"),
        ("language", "TEXT DEFAULT 'ru'"),
        ("table_skin", "TEXT DEFAULT 'classic'"),
        ("owned_table_skins", "TEXT DEFAULT '[\"classic\"]'"),
        ("last_bonus", "TEXT"),
    ]:
        if col not in cols:
            await conn.execute(f"ALTER TABLE players ADD COLUMN {col} {definition}")


async def _v2_beta(conn: aiosqlite.Connection) -> None:
    # Rebuild players with integrity constraints and without luck_multiplier.
    await _script(conn,
        """
        CREATE TABLE players_v2 (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            games_played INTEGER NOT NULL DEFAULT 0 CHECK (games_played >= 0),
            games_won INTEGER NOT NULL DEFAULT 0 CHECK (games_won >= 0),
            total_winnings INTEGER NOT NULL DEFAULT 0,
            biggest_win INTEGER NOT NULL DEFAULT 0,
            current_balance INTEGER NOT NULL DEFAULT 1000 CHECK (current_balance >= 0),
            gold INTEGER NOT NULL DEFAULT 0 CHECK (gold >= 0),
            card_skin TEXT NOT NULL DEFAULT 'classic',
            owned_skins TEXT NOT NULL DEFAULT '["classic"]',
            table_skin TEXT NOT NULL DEFAULT 'classic',
            owned_table_skins TEXT NOT NULL DEFAULT '["classic"]',
            language TEXT NOT NULL DEFAULT 'ru' CHECK (language IN ('ru', 'en')),
            last_bonus TEXT,
            created_at TEXT
        );
        INSERT INTO players_v2 (user_id, username, first_name, games_played, games_won, total_winnings,
            biggest_win, current_balance, gold, card_skin, owned_skins, table_skin, owned_table_skins,
            language, last_bonus)
        SELECT user_id, username, first_name,
            MAX(0, COALESCE(games_played, 0)), MAX(0, COALESCE(games_won, 0)), COALESCE(total_winnings, 0),
            COALESCE(biggest_win, 0), MAX(0, COALESCE(current_balance, 0)), MAX(0, COALESCE(gold, 0)),
            COALESCE(card_skin, 'classic'), COALESCE(owned_skins, '["classic"]'),
            COALESCE(table_skin, 'classic'), COALESCE(owned_table_skins, '["classic"]'),
            CASE WHEN language = 'en' THEN 'en' ELSE 'ru' END, last_bonus
        FROM players;
        DROP TABLE players;
        ALTER TABLE players_v2 RENAME TO players;
        CREATE INDEX IF NOT EXISTS ix_players_username ON players (username COLLATE NOCASE);
        """
    )
    hh = await _columns(conn, "hand_history")
    for col, definition in [("hand_id", "TEXT"), ("table_id", "INTEGER")]:
        if col not in hh:
            await conn.execute(f"ALTER TABLE hand_history ADD COLUMN {col} {definition}")
    await _script(conn,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_hand_history_hand_user ON hand_history (hand_id, user_id)
            WHERE hand_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_hand_history_user ON hand_history (user_id, timestamp);
        CREATE INDEX IF NOT EXISTS ix_kaspi_status ON kaspi_payments (status);
        CREATE INDEX IF NOT EXISTS ix_issue_status ON issue_messages (status, created_at);

        CREATE TABLE IF NOT EXISTS poker_tables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            creator_id INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('lobby', 'running', 'closed')),
            small_blind INTEGER NOT NULL CHECK (small_blind > 0),
            big_blind INTEGER NOT NULL CHECK (big_blind >= small_blind),
            min_buyin INTEGER NOT NULL CHECK (min_buyin > 0),
            max_buyin INTEGER NOT NULL CHECK (max_buyin >= min_buyin),
            max_seats INTEGER NOT NULL CHECK (max_seats BETWEEN 2 AND 9),
            language TEXT NOT NULL DEFAULT 'ru',
            button_user_id INTEGER,
            hands_played INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            closed_at TEXT,
            close_reason TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_tables_open_chat ON poker_tables (chat_id) WHERE status != 'closed';

        CREATE TABLE IF NOT EXISTS seats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_id INTEGER NOT NULL REFERENCES poker_tables (id),
            user_id INTEGER NOT NULL REFERENCES players (user_id),
            seat_no INTEGER NOT NULL,
            stack INTEGER NOT NULL CHECK (stack >= 0),
            buyin_total INTEGER NOT NULL CHECK (buyin_total >= 0),
            status TEXT NOT NULL CHECK (status IN ('active', 'left')),
            cashout INTEGER,
            joined_at TEXT NOT NULL,
            left_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_seats_one_table_per_user ON seats (user_id) WHERE status = 'active';
        CREATE INDEX IF NOT EXISTS ix_seats_table ON seats (table_id, status);

        CREATE TABLE IF NOT EXISTS hands (
            id TEXT PRIMARY KEY,
            table_id INTEGER NOT NULL REFERENCES poker_tables (id),
            hand_no INTEGER NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('in_progress', 'complete', 'voided')),
            started_at TEXT NOT NULL,
            finished_at TEXT,
            pot INTEGER,
            summary TEXT,
            UNIQUE (table_id, hand_no)
        );
        CREATE INDEX IF NOT EXISTS ix_hands_status ON hands (status);

        CREATE TABLE IF NOT EXISTS ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            currency TEXT NOT NULL CHECK (currency IN ('chips', 'gold')),
            delta INTEGER NOT NULL,
            balance_after INTEGER NOT NULL CHECK (balance_after >= 0),
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (kind, ref, user_id, currency)
        );
        CREATE INDEX IF NOT EXISTS ix_ledger_user ON ledger (user_id, created_at);

        CREATE TABLE IF NOT EXISTS admin_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            target TEXT,
            details TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS app_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            source TEXT NOT NULL,
            message TEXT NOT NULL
        );
        DROP TABLE IF EXISTS ad_cooldowns;
        """
    )


async def _v3_opening_balances(conn: aiosqlite.Connection) -> None:
    """Record every existing balance as an opening ledger entry.

    From here on ``balance == SUM(ledger.delta)`` holds for every player and
    currency, which is what the chip audit checks.
    """
    now = datetime.now(UTC).isoformat()
    for currency, column in (("chips", "current_balance"), ("gold", "gold")):
        await conn.execute(
            f"INSERT OR IGNORE INTO ledger (user_id, currency, delta, balance_after, kind, ref, created_at)"
            f" SELECT p.user_id, ?, p.{column} - COALESCE((SELECT SUM(delta) FROM ledger l"
            f"   WHERE l.user_id = p.user_id AND l.currency = ?), 0), p.{column}, 'opening', 'v3', ?"
            f" FROM players p",
            (currency, currency, now),
        )


async def _v4_hand_history_seat(conn: aiosqlite.Connection) -> None:
    """Link each hand result to the seat it was played from.

    The chip audit used to match hands to a seat by time (second resolution),
    which miscounted when a player left and sat down again at the same table
    within the same second.
    """
    if "seat_id" not in await _columns(conn, "hand_history"):
        await conn.execute("ALTER TABLE hand_history ADD COLUMN seat_id INTEGER")
    await conn.execute("CREATE INDEX IF NOT EXISTS ix_hand_history_seat ON hand_history (seat_id)")


async def _v5_public_tables(conn: aiosqlite.Connection) -> None:
    """Public matchmaking tables played in private messages.

    Additive only: existing rows keep their meaning (every existing table is a
    ``group`` table). Rollback: the new tables and columns are ignored by v4
    code, so restoring the pre-migration backup or simply running the previous
    release on this file works; nothing existing is rewritten or dropped except
    one index, which is recreated with the same rule for group tables.
    """
    cols = await _columns(conn, "poker_tables")
    for col, definition in [
        ("kind", "TEXT NOT NULL DEFAULT 'group' CHECK (kind IN ('group', 'public'))"),
        ("lobby", "TEXT"),   # public: interface language of the lobby ('ru' | 'en')
        ("stake", "TEXT"),   # public: stake level code, see services/public.py
    ]:
        if col not in cols:
            await conn.execute(f"ALTER TABLE poker_tables ADD COLUMN {col} {definition}")
    await _script(conn,
        """
        DROP INDEX IF EXISTS ux_tables_open_chat;
        CREATE UNIQUE INDEX IF NOT EXISTS ux_tables_open_chat ON poker_tables (chat_id)
            WHERE status != 'closed' AND kind = 'group';
        CREATE INDEX IF NOT EXISTS ix_tables_public_open ON poker_tables (kind, lobby, stake, status);

        CREATE TABLE IF NOT EXISTS public_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES players (user_id),
            lobby TEXT NOT NULL CHECK (lobby IN ('ru', 'en')),
            stake TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('waiting', 'seated', 'cancelled', 'expired')),
            table_id INTEGER REFERENCES poker_tables (id),
            reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_queue_one_wait_per_user ON public_queue (user_id) WHERE status = 'waiting';
        CREATE INDEX IF NOT EXISTS ix_queue_waiting ON public_queue (status, lobby, stake, id);
        CREATE INDEX IF NOT EXISTS ix_queue_updated ON public_queue (updated_at);

        CREATE TABLE IF NOT EXISTS public_consents (
            user_id INTEGER NOT NULL REFERENCES players (user_id),
            version TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            PRIMARY KEY (user_id, version)
        );

        CREATE TABLE IF NOT EXISTS player_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reporter_id INTEGER NOT NULL REFERENCES players (user_id),
            reported_id INTEGER NOT NULL REFERENCES players (user_id),
            table_id INTEGER NOT NULL REFERENCES poker_tables (id),
            hand_no INTEGER,
            reason TEXT NOT NULL CHECK (reason IN ('collusion', 'stalling', 'name', 'other')),
            status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed', 'actioned')),
            created_at TEXT NOT NULL,
            reviewed_at TEXT,
            reviewed_by INTEGER,
            CHECK (reporter_id != reported_id),
            UNIQUE (reporter_id, reported_id, table_id)
        );
        CREATE INDEX IF NOT EXISTS ix_reports_status ON player_reports (status, created_at);
        CREATE INDEX IF NOT EXISTS ix_reports_reporter ON player_reports (reporter_id, created_at);

        CREATE TABLE IF NOT EXISTS matchmaking_restrictions (
            user_id INTEGER PRIMARY KEY REFERENCES players (user_id),
            until TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_by INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    # Trigger bodies contain ';', so they cannot go through _script. These make the
    # "one public wait OR one active seat per player" rule hold in the database itself.
    await conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_queue_not_while_seated BEFORE INSERT ON public_queue"
        " WHEN NEW.status = 'waiting'"
        " AND EXISTS (SELECT 1 FROM seats WHERE user_id = NEW.user_id AND status = 'active')"
        " BEGIN SELECT RAISE(ABORT, 'player already has an active seat'); END"
    )
    await conn.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_seat_not_while_queued BEFORE INSERT ON seats"
        " WHEN EXISTS (SELECT 1 FROM public_queue WHERE user_id = NEW.user_id AND status = 'waiting')"
        " BEGIN SELECT RAISE(ABORT, 'player is waiting in the public queue'); END"
    )


async def _v6_referrals_and_monthly_top(conn: aiosqlite.Connection) -> None:
    """Referral links and the monthly leaderboard with automatic prizes.

    Additive only: v5 code ignores the new tables, so the previous release still
    runs on this file. ``app_meta.monthly_since`` is the first month that pays
    prizes (the month of this migration), so older months are never paid
    retroactively.
    """
    await _script(conn,
        """
        CREATE TABLE IF NOT EXISTS referrals (
            invitee_id INTEGER PRIMARY KEY REFERENCES players (user_id),
            inviter_id INTEGER NOT NULL REFERENCES players (user_id),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'rewarded')),
            inviter_paid INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            rewarded_at TEXT,
            CHECK (invitee_id != inviter_id)
        );
        CREATE INDEX IF NOT EXISTS ix_referrals_inviter ON referrals (inviter_id, status, rewarded_at);

        CREATE TABLE IF NOT EXISTS monthly_payouts (
            month TEXT PRIMARY KEY,
            winners INTEGER NOT NULL,
            paid_at TEXT NOT NULL,
            announced_at TEXT
        );
        CREATE TABLE IF NOT EXISTS monthly_awards (
            month TEXT NOT NULL REFERENCES monthly_payouts (month),
            place INTEGER NOT NULL CHECK (place >= 1),
            user_id INTEGER NOT NULL REFERENCES players (user_id),
            score INTEGER NOT NULL,
            hands INTEGER NOT NULL,
            chips INTEGER NOT NULL,
            gold INTEGER NOT NULL,
            item TEXT,
            PRIMARY KEY (month, place),
            UNIQUE (month, user_id)
        );
        CREATE INDEX IF NOT EXISTS ix_awards_user ON monthly_awards (user_id);
        CREATE INDEX IF NOT EXISTS ix_hand_history_time ON hand_history (timestamp);

        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    await conn.execute("INSERT OR IGNORE INTO app_meta (key, value) VALUES ('monthly_since', ?)",
                       (datetime.now(UTC).strftime("%Y-%m"),))


MIGRATIONS: list[Migration] = [_v1_legacy, _v2_beta, _v3_opening_balances, _v4_hand_history_seat, _v5_public_tables,
                               _v6_referrals_and_monthly_top]
LATEST_VERSION = len(MIGRATIONS)


async def migrate(conn: aiosqlite.Connection) -> int:
    async with conn.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    version = int(row[0]) if row else 0
    if version > LATEST_VERSION:
        raise RuntimeError(f"database schema v{version} is newer than this code (v{LATEST_VERSION})")
    for target in range(version + 1, LATEST_VERSION + 1):
        log.info("applying database migration v%d", target)
        await conn.execute("PRAGMA foreign_keys = OFF")
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await MIGRATIONS[target - 1](conn)
            await conn.execute(f"PRAGMA user_version = {target}")
        except BaseException:
            await conn.execute("ROLLBACK")
            raise
        await conn.execute("COMMIT")
        await conn.execute("PRAGMA foreign_keys = ON")
    return LATEST_VERSION
