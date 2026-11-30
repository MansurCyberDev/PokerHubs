"""Entry point: ``python -m pokerhubs``."""

from __future__ import annotations

import logging
import logging.handlers
import sys

from telegram import Update

from .config import ConfigError, Settings


def setup_logging(settings: Settings) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(settings.log_level)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    root.handlers[:] = [stream]
    if settings.log_dir:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        file = logging.handlers.RotatingFileHandler(settings.log_dir / "pokerhubs.log", maxBytes=5_000_000,
                                                    backupCount=5, encoding="utf-8")
        file.setFormatter(fmt)
        root.addHandler(file)
    # httpx logs every request URL, which contains the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> int:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings)
    from .bot.telegram import build_application

    application = build_application(settings)
    logging.getLogger("pokerhubs").info("starting (admins configured: %d)", len(settings.admin_ids))
    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
