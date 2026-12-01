"""Messaging port used by the game service (Telegram adapter lives in bot/)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

# (label, callback_data) or (label, "url:https://..."), optionally with a third item:
# a Bot API button style ("primary" | "success" | "danger") that colours the button
# in current Telegram clients. Older clients ignore it and show a normal button.
Button = tuple[str, str] | tuple[str, str, str]
Buttons = Sequence[Sequence[Button]]


class Notifier(Protocol):
    async def send(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int | None:
        """Send an HTML message; returns message id, or None if the chat is unreachable."""

    async def edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> bool: ...

    async def send_photo(self, chat_id: int, image: bytes, caption: str = "",
                         buttons: Buttons | None = None) -> int | None: ...

    async def delete(self, chat_id: int, message_id: int) -> None: ...


class RecordingNotifier:
    """In-memory notifier for tests and dry runs."""

    def __init__(self, unreachable: set | None = None):
        self.messages: list[dict] = []
        self.unreachable = unreachable or set()
        self._next_id = 1

    def _id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def send(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int | None:
        if chat_id in self.unreachable:
            return None
        mid = self._id()
        self.messages.append({"op": "send", "chat_id": chat_id, "id": mid, "text": text, "buttons": buttons})
        return mid

    async def edit(self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None) -> bool:
        self.messages.append({"op": "edit", "chat_id": chat_id, "id": message_id, "text": text, "buttons": buttons})
        return True

    async def send_photo(self, chat_id: int, image: bytes, caption: str = "",
                         buttons: Buttons | None = None) -> int | None:
        if chat_id in self.unreachable:
            return None
        mid = self._id()
        self.messages.append({"op": "photo", "chat_id": chat_id, "id": mid, "text": caption, "buttons": buttons,
                              "bytes": len(image)})
        return mid

    async def delete(self, chat_id: int, message_id: int) -> None:
        self.messages.append({"op": "delete", "chat_id": chat_id, "id": message_id})

    # helpers for assertions
    def to(self, chat_id: int) -> list[dict]:
        return [m for m in self.messages if m["chat_id"] == chat_id]

    def last_buttons(self, chat_id: int) -> Buttons | None:
        for m in reversed(self.messages):
            if m["chat_id"] == chat_id and m.get("buttons") and m["op"] in ("send", "photo", "edit"):
                return m["buttons"]
        return None

    def texts(self, chat_id: int) -> list[str]:
        return [m.get("text", "") for m in self.to(chat_id) if m["op"] != "delete"]
