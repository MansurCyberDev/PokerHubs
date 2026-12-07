"""Framework-neutral request context used by every handler.

The Telegram glue (``bot/telegram.py``) builds a :class:`Ctx` from an update;
tests build one with :class:`RecordingResponder`. Handlers never touch
python-telegram-bot objects directly, which keeps them unit-testable.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Protocol

from ..config import Settings
from ..db.store import Store
from ..i18n import t
from ..services.notifier import Buttons, Notifier
from ..services.rewards import Rewards
from ..services.tables import TableManager

_UINT = re.compile(r"[0-9]{1,15}")


def as_uint(text: str) -> int | None:
    """Parse a plain non-negative integer from a button or typed text.

    ``str.isdigit`` also accepts characters such as "²" that ``int()`` rejects,
    and Python refuses to convert strings over 4300 digits: both used to crash
    handlers. Only ASCII digits, at most 15 of them, are accepted here.
    """
    return int(text) if _UINT.fullmatch(text) else None


class Responder(Protocol):
    async def reply(self, text: str, buttons: Buttons | None = None) -> int | None: ...

    async def edit(self, text: str, buttons: Buttons | None = None) -> None: ...

    async def show_photo(self, image: bytes, caption: str = "", buttons: Buttons | None = None) -> int | None: ...

    async def answer(self, text: str = "", alert: bool = False) -> None: ...

    async def invoice(self, title: str, description: str, payload: str, stars: int) -> None: ...


@dataclass
class Ctx:
    user_id: int
    username: str
    first_name: str
    chat_id: int
    chat_type: str  # "private" | "group" | "supergroup" | "channel"
    chat_title: str
    lang: str
    is_admin: bool
    responder: Responder
    is_callback: bool = False

    @property
    def private(self) -> bool:
        return self.chat_type == "private"

    @property
    def user(self) -> dict:
        return {"user_id": self.user_id, "username": self.username, "first_name": self.first_name,
                "chat_title": self.chat_title}

    def t(self, key: str, **params: object) -> str:
        return t(self.lang, key, **params)

    async def reply(self, text: str, buttons: Buttons | None = None) -> int | None:
        return await self.responder.reply(text, buttons)

    async def show(self, text: str, buttons: Buttons | None = None) -> None:
        """Edit the menu message in place for callbacks, send a new one for commands."""
        if self.is_callback:
            await self.responder.edit(text, buttons)
        else:
            await self.responder.reply(text, buttons)

    async def show_photo(self, image: bytes, caption: str = "", buttons: Buttons | None = None) -> int | None:
        """Send a designed image menu; callback responders replace the previous menu message."""
        return await self.responder.show_photo(image, caption, buttons)

    async def answer(self, text: str = "", alert: bool = False) -> None:
        await self.responder.answer(text, alert)

    async def invoice(self, title: str, description: str, payload: str, stars: int) -> None:
        """Send a Telegram Stars invoice (currency XTR) to this chat."""
        await self.responder.invoice(title, description, payload, stars)


class RateLimiter:
    """Sliding-window limiter per user (in memory; resets on restart by design)."""

    def __init__(self, limit: int = 12, window: float = 10.0, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = self.clock()
        hits = self._hits[user_id]
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


@dataclass
class App:
    settings: Settings
    store: Store
    tables: TableManager
    notifier: Notifier
    bot_username: str = ""
    # user_id -> what the next private text message means ("issue", "reply:<id>", ...)
    pending_input: dict[int, str] = field(default_factory=dict)
    # admin_id -> broadcast text waiting for confirmation
    pending_broadcast: dict[int, str] = field(default_factory=dict)
    limiter: RateLimiter = field(default_factory=RateLimiter)
    # services/rewards.py: referrals and the monthly top (None = both off)
    rewards: Rewards | None = None


class RecordingResponder:
    """Test double that records what a handler showed."""

    def __init__(self) -> None:
        self.replies: list[tuple[str, Buttons | None]] = []
        self.edits: list[tuple[str, Buttons | None]] = []
        self.answers: list[tuple[str, bool]] = []
        self.photos: list[dict] = []
        self.shown: list[tuple[str, Buttons | None]] = []  # replies and edits in order
        self.invoices: list[dict] = []

    async def reply(self, text: str, buttons: Buttons | None = None) -> int | None:
        self.replies.append((text, buttons))
        self.shown.append((text, buttons))
        return len(self.replies)

    async def edit(self, text: str, buttons: Buttons | None = None) -> None:
        self.edits.append((text, buttons))
        self.shown.append((text, buttons))

    async def show_photo(self, image: bytes, caption: str = "", buttons: Buttons | None = None) -> int | None:
        self.photos.append({"bytes": len(image), "caption": caption, "buttons": buttons})
        self.replies.append((caption, buttons))
        self.shown.append((caption, buttons))
        return len(self.replies)

    async def answer(self, text: str = "", alert: bool = False) -> None:
        if self.answers:  # Telegram accepts only the first answer to a callback
            return
        self.answers.append((text, alert))

    async def invoice(self, title: str, description: str, payload: str, stars: int) -> None:
        self.invoices.append({"title": title, "description": description, "payload": payload, "stars": stars})

    @property
    def last_text(self) -> str:
        return self.shown[-1][0] if self.shown else ""

    @property
    def last_buttons(self) -> list[tuple[str, str]]:
        rows = self.shown[-1][1] if self.shown else None
        return [(b[0], b[1]) for row in rows or [] for b in row]

    def style_of(self, data: str) -> str:
        """Style of the button with this callback data on the last screen ('' if plain)."""
        rows = self.shown[-1][1] if self.shown else None
        for row in rows or []:
            for b in row:
                if b[1] == data:
                    return b[2] if len(b) > 2 else ""
        return ""

    @property
    def all_text(self) -> str:
        return "\n".join([x[0] for x in self.shown] + [a[0] for a in self.answers])
