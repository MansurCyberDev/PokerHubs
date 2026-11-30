"""Operations CLI.

    python -m pokerhubs.tools backup  [--db PATH] [--dir DIR] [--keep N]
    python -m pokerhubs.tools restore BACKUP [--db PATH]      # bot must be stopped
    python -m pokerhubs.tools audit   [--db PATH]             # exit 1 if chips do not reconcile
    python -m pokerhubs.tools migrate [--db PATH]

Paths default to POKER_DB_PATH / POKER_BACKUP_DIR (no bot token needed).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from .db.database import Database, backup_database, restore_database
from .db.store import Store


def _db_path(arg: str | None) -> Path:
    return Path(arg or os.environ.get("POKER_DB_PATH", "data/pokerhubs.db"))


def cmd_backup(db: Path, directory: Path, keep: int) -> Path:
    if not db.exists():
        raise SystemExit(f"database not found: {db}")
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    dest = backup_database(db, directory / f"pokerhubs-{stamp}.db")
    backups = sorted(directory.glob("pokerhubs-*.db"))
    for old in backups[:-keep] if keep > 0 else []:
        old.unlink()
    return dest


async def _audit(db_path: Path) -> dict:
    db = await Database(db_path).connect()
    try:
        audit = await Store(db).chip_audit()
    finally:
        await db.close()
    return audit


async def _migrate(db_path: Path) -> int:
    db = await Database(db_path).connect()
    try:
        return int(await db.scalar("PRAGMA user_version") or 0)
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pokerhubs.tools")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--db")
    b.add_argument("--dir", default=os.environ.get("POKER_BACKUP_DIR", "backups"))
    b.add_argument("--keep", type=int, default=int(os.environ.get("POKER_BACKUP_KEEP", "30")))
    r = sub.add_parser("restore")
    r.add_argument("backup")
    r.add_argument("--db")
    a = sub.add_parser("audit")
    a.add_argument("--db")
    m = sub.add_parser("migrate")
    m.add_argument("--db")
    args = parser.parse_args(argv)

    if args.cmd == "backup":
        print(cmd_backup(_db_path(args.db), Path(args.dir), args.keep))
        return 0
    if args.cmd == "restore":
        print(restore_database(Path(args.backup), _db_path(args.db)))
        return 0
    if args.cmd == "audit":
        audit = asyncio.run(_audit(_db_path(args.db)))
        summary = {k: v for k, v in audit.items() if k != "mismatched"}
        summary["mismatched_players"] = [row["user_id"] for row in audit["mismatched"]]
        print(json.dumps(summary, indent=2))
        return 0 if audit["ok"] else 1
    if args.cmd == "migrate":
        print(f"schema version {asyncio.run(_migrate(_db_path(args.db)))}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
