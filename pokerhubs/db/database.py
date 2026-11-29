"""SQLite access: one shared aiosqlite connection, WAL, explicit transactions."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Any

import aiosqlite

from .migrations import migrate

log = logging.getLogger(__name__)


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> Database:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path, isolation_level=None)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA foreign_keys = ON")
        await self._conn.execute("PRAGMA busy_timeout = 5000")
        if self.path != ":memory:":
            await self._conn.execute("PRAGMA journal_mode = WAL")
        await self._conn.execute("PRAGMA synchronous = NORMAL")
        async with self._write_lock:
            await migrate(self._conn)
        return self

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("database is not connected")
        return self._conn

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialised write transaction (BEGIN IMMEDIATE ... COMMIT/ROLLBACK)."""
        async with self._write_lock:
            conn = self.conn
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            else:
                await conn.execute("COMMIT")

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        async with self.conn.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        async with self.conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        async with self.conn.execute(sql, tuple(params)) as cur:
            row = await cur.fetchone()
        return row[0] if row else None


def backup_database(src: str | Path, dest: str | Path) -> Path:
    """Consistent online backup using SQLite's backup API (safe with WAL)."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # sqlite3's own context manager only commits; closing() really releases the files.
    with closing(sqlite3.connect(str(src))) as source, closing(sqlite3.connect(str(dest))) as target:
        source.backup(target)
        ok = target.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        raise RuntimeError(f"backup integrity check failed: {ok}")
    return dest


def restore_database(backup: str | Path, dest: str | Path) -> Path:
    """Restore ``backup`` over ``dest`` (the bot must be stopped)."""
    with closing(sqlite3.connect(str(backup))) as check:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0]
    if ok != "ok":
        raise RuntimeError(f"backup is corrupt: {ok}")
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".restore-tmp")
    if tmp.exists():
        tmp.unlink()
    with closing(sqlite3.connect(str(backup))) as source, closing(sqlite3.connect(str(tmp))) as target:
        source.backup(target)
    for suffix in ("-wal", "-shm"):
        side = Path(str(dest) + suffix)
        if side.exists():
            side.unlink()
    os.replace(tmp, dest)
    return dest
