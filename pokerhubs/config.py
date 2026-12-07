"""Runtime settings, read from environment variables only (see .env.example)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


def _int(env: Mapping[str, str], key: str, default: int, lo: int = 0, hi: int = 10**9) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer") from exc
    if not lo <= value <= hi:
        raise ConfigError(f"{key} must be between {lo} and {hi}")
    return value


@dataclass(frozen=True)
class Settings:
    token: str
    admin_ids: frozenset[int] = field(default_factory=frozenset)
    support_username: str = ""
    db_path: Path = Path("data/pokerhubs.db")
    backup_dir: Path = Path("backups")
    log_dir: Path | None = None
    log_level: str = "INFO"
    health_port: int = 8080
    starting_balance: int = 1000
    daily_bonus: int = 500
    daily_gold: int = 20
    # Sell cosmetic-only gold for Telegram Stars. Off unless the owner turns it on.
    stars_gold: bool = False
    default_small_blind: int = 10
    default_big_blind: int = 20
    turn_seconds: int = 45
    lobby_seconds: int = 300
    pause_between_hands: int = 6
    max_seats: int = 9
    render_images: bool = True
    # Public matchmaking tables in private messages (services/public.py).
    public_tables: bool = True
    public_seats: int = 6
    public_queue_seconds: int = 600
    # Referral links t.me/<bot>?start=ref_<id> and the monthly top (services/rewards.py).
    referrals: bool = True
    referral_hands: int = 10
    monthly_top: bool = True
    # Months of the monthly top start at local midnight in this UTC offset (Kazakhstan: +5).
    tz_offset_hours: int = 5

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        token = env.get("POKER_BOT_TOKEN", "").strip()
        if not token:
            raise ConfigError("POKER_BOT_TOKEN is required (see .env.example)")
        try:
            admins = frozenset(int(x) for x in env.get("POKER_ADMIN_IDS", "").replace(" ", "").split(",") if x)
        except ValueError as exc:
            raise ConfigError("POKER_ADMIN_IDS must be comma-separated numeric Telegram ids") from exc
        sb = _int(env, "POKER_SMALL_BLIND", 10, 1, 10**6)
        bb = _int(env, "POKER_BIG_BLIND", 20, sb, 10**6)
        log_dir = env.get("POKER_LOG_DIR", "").strip()
        return cls(
            token=token,
            admin_ids=admins,
            support_username=env.get("POKER_SUPPORT_USERNAME", "").strip().lstrip("@"),
            db_path=Path(env.get("POKER_DB_PATH", "data/pokerhubs.db")),
            backup_dir=Path(env.get("POKER_BACKUP_DIR", "backups")),
            log_dir=Path(log_dir) if log_dir else None,
            log_level=env.get("POKER_LOG_LEVEL", "INFO").upper(),
            health_port=_int(env, "POKER_HEALTH_PORT", 8080, 0, 65535),
            starting_balance=_int(env, "POKER_STARTING_STACK", 1000, 0),
            daily_bonus=_int(env, "POKER_DAILY_BONUS", 500, 0),
            daily_gold=_int(env, "POKER_DAILY_GOLD", 20, 0, 10**6),
            stars_gold=env.get("POKER_STARS_GOLD", "0").strip().lower() in ("1", "true", "yes"),
            default_small_blind=sb,
            default_big_blind=bb,
            turn_seconds=_int(env, "POKER_TURN_TIME", 45, 10, 600),
            lobby_seconds=_int(env, "POKER_REGISTRATION_TIME", 300, 30, 3600),
            pause_between_hands=_int(env, "POKER_HAND_PAUSE", 6, 0, 60),
            max_seats=_int(env, "POKER_MAX_PLAYERS", 9, 2, 9),
            render_images=env.get("POKER_RENDER_IMAGES", "1").strip() not in ("0", "false", "no"),
            public_tables=env.get("POKER_PUBLIC_TABLES", "1").strip().lower() not in ("0", "false", "no"),
            public_seats=_int(env, "POKER_PUBLIC_SEATS", 6, 2, 9),
            public_queue_seconds=_int(env, "POKER_PUBLIC_QUEUE_TIME", 600, 60, 86400),
            referrals=env.get("POKER_REFERRALS", "1").strip().lower() not in ("0", "false", "no"),
            referral_hands=_int(env, "POKER_REFERRAL_HANDS", 10, 1, 1000),
            monthly_top=env.get("POKER_MONTHLY_TOP", "1").strip().lower() not in ("0", "false", "no"),
            tz_offset_hours=_int(env, "POKER_TZ_OFFSET", 5, -12, 14),
        )

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids
