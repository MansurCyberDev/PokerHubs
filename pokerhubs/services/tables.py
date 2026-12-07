"""Persistent poker tables: lobby, seating with buy-in, a loop of hands,
timers, leaving/rejoining, and safe shutdown.

One ``TableSession`` exists per open table. All mutations of a session happen
under its ``asyncio.Lock`` so button presses, timers and commands can never
interleave. Every action button carries (table, hand number, action sequence);
a press that does not match the current state is answered as "outdated".
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..config import Settings
from ..core.cards import format_cards
from ..core.engine import Action, HandEngine, IllegalAction, Street
from ..db.store import AlreadySeated, InsufficientChips, QueueGone, Store, StoreError
from ..i18n import t
from ..skins import DEFAULT_CARD_SKIN, DEFAULT_TABLE_SKIN
from .notifier import Buttons, Notifier

log = logging.getLogger(__name__)

BLIND_PRESETS = [(5, 10), (10, 20), (25, 50), (50, 100), (100, 200)]
MIN_BUYIN_BB = 20
MAX_BUYIN_BB = 100
# A player whose turn times out this many times in a row is treated as away:
# folded and stood up after the hand, with the stack returned to the wallet.
AFK_TIMEOUTS = 2


class UserError(Exception):
    """An expected refusal shown to the user (localisation key + params)."""

    def __init__(self, key: str, **params: Any):
        super().__init__(key)
        self.key = key
        self.params = params


def esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


@dataclass
class SeatInfo:
    seat_id: int
    seat_no: int
    user_id: int
    name: str
    stack: int
    lang: str = "ru"
    card_skin: str = DEFAULT_CARD_SKIN
    table_skin: str = DEFAULT_TABLE_SKIN
    leaving: bool = False
    prompt_msg: int | None = None
    timeouts: int = 0  # consecutive turns that ran out of time
    away: bool = False  # stood up for being away (AFK_TIMEOUTS timeouts in a row)
    # Public tables: each player has a personal copy of the table log in their DM.
    log_msg: int | None = None
    log_text: str = ""


@dataclass
class TableSession:
    table_id: int
    chat_id: int
    creator_id: int
    lang: str
    small_blind: int
    big_blind: int
    min_buyin: int
    max_buyin: int
    max_seats: int
    status: str = "lobby"  # lobby | running | closed
    seats: dict[int, SeatInfo] = field(default_factory=dict)
    engine: HandEngine | None = None
    hand_id: str | None = None
    hand_no: int = 0
    seq: int = 0
    button_user: int | None = None
    button_seat_no: int = -1  # remembered so the button moves on correctly after its player leaves
    lobby_msg: int | None = None
    log_msg: int | None = None
    log_lines: list[str] = field(default_factory=list)
    confirming: bool = False
    last_street: Street = Street.PREFLOP
    custom_amount_user: int | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer: asyncio.Task | None = None
    next_hand_task: asyncio.Task | None = None
    idle_task: asyncio.Task | None = None
    # "group": played in a group chat. "public": matchmaking table, played only in DMs.
    kind: str = "group"
    lobby: str = ""
    stake: str = ""

    @property
    def public(self) -> bool:
        return self.kind == "public"

    @property
    def eng(self) -> HandEngine:
        """The running hand's engine; only valid while a hand exists."""
        if self.engine is None:
            raise RuntimeError("no hand in progress")
        return self.engine

    @property
    def in_hand(self) -> bool:
        return self.engine is not None and not self.engine.finished

    def ordered_seats(self) -> list[SeatInfo]:
        return sorted(self.seats.values(), key=lambda s: s.seat_no)


class TableManager:
    def __init__(self, store: Store, notifier: Notifier, settings: Settings, bot_username: str = "",
                 render: Callable[..., Awaitable[bytes | None]] | None = None):
        self.store = store
        self.notify = notifier
        self.settings = settings
        self.bot_username = bot_username
        self.render = render  # async (kind, **kwargs) -> bytes | None
        self.sessions: dict[int, TableSession] = {}
        self.by_chat: dict[int, int] = {}
        self.by_user: dict[int, int] = {}
        # Matchmaking service (services/public.py); told when a public seat frees up.
        self.public: Any = None
        self.rewards: Any = None  # services/rewards.py, set by Rewards when enabled

    # ================================================================ lookup
    def session_for_chat(self, chat_id: int) -> TableSession | None:
        tid = self.by_chat.get(chat_id)
        return self.sessions.get(tid) if tid else None

    def session_for_user(self, user_id: int) -> TableSession | None:
        tid = self.by_user.get(user_id)
        return self.sessions.get(tid) if tid else None

    # ============================================================ lifecycle
    async def recover(self) -> list[dict]:
        """Called on startup: close tables interrupted by a restart and refund."""
        recovered = await self.store.recover_after_restart()
        for item in recovered:
            table = item["table"]
            lang = table["language"]
            if table.get("kind", "group") == "group":
                await self.notify.send(table["chat_id"], t(lang, "table.recovered"))
            for user_id, chips in item["returned"].items():
                ulang = await self.store.get_language(user_id)
                await self.notify.send(user_id, t(ulang, "table.recovered_dm", chips=chips))
        return recovered

    async def shutdown(self) -> None:
        """Graceful stop: void running hands and return every stack."""
        for session in list(self.sessions.values()):
            async with session.lock:
                await self._close(session, "shutdown", announce_key="table.closed_shutdown")

    async def create_table(self, chat_id: int, creator: dict, lang: str) -> TableSession:
        existing = await self.store.open_table_for_chat(chat_id)
        if existing:
            raise UserError("table.already_open")
        sb, bb = self.settings.default_small_blind, self.settings.default_big_blind
        table_id = await self.store.create_table(chat_id, creator["user_id"], sb, bb, bb * MIN_BUYIN_BB,
                                                 bb * MAX_BUYIN_BB, self.settings.max_seats, lang)
        session = TableSession(table_id, chat_id, creator["user_id"], lang, sb, bb, bb * MIN_BUYIN_BB,
                               bb * MAX_BUYIN_BB, self.settings.max_seats)
        self.sessions[table_id] = session
        self.by_chat[chat_id] = table_id
        session.lobby_msg = await self.notify.send(chat_id, self._lobby_text(session), self._lobby_buttons(session))
        self._arm_idle(session)
        return session

    def _arm_idle(self, session: TableSession) -> None:
        """Close a lobby/paused table that nobody starts within the lobby timeout."""
        if session.idle_task:
            session.idle_task.cancel()
        if self.settings.lobby_seconds <= 0:
            return

        async def idle() -> None:
            await asyncio.sleep(self.settings.lobby_seconds)
            async with session.lock:
                if session.status != "closed" and not session.in_hand and (
                    session.status == "lobby" or len(self._eligible(session)) < 2
                ):
                    await self._close(session, "idle", announce_key="table.closed_idle")

        session.idle_task = asyncio.create_task(idle())

    # ============================================================== seating
    async def join(self, table_id: int, user: dict, buyin: int, queue_id: int | None = None) -> SeatInfo:
        session = self.sessions.get(table_id)
        if session is None or session.status == "closed":
            raise UserError("error.table_gone")
        async with session.lock:
            if user["user_id"] in session.seats:
                raise UserError("table.already_seated")
            if len(session.seats) >= session.max_seats:
                raise UserError("table.full")
            if not session.min_buyin <= buyin <= session.max_buyin:
                raise UserError("table.bad_buyin", min=session.min_buyin, max=session.max_buyin)
            player = await self.store.get_player(user["user_id"])
            if player is None or player["current_balance"] < buyin:
                raise UserError("table.not_enough_chips", need=buyin, have=player["current_balance"] if player else 0)
            lang = player["language"]
            # Cards are dealt in private messages: make sure the bot can reach the player first.
            if session.public:
                probe = await self.notify.send(user["user_id"], t(lang, "public.joining_dm", no=session.table_id))
            else:
                probe = await self.notify.send(user["user_id"], t(lang, "table.joining_dm",
                                                                  chat=esc(user.get("chat_title", ""))))
            if probe is None:
                raise UserError("table.open_dm_first")
            if queue_id is None and await self.store.waiting_entry(user["user_id"]):
                await self.notify.delete(user["user_id"], probe)
                raise UserError("public.in_queue")
            try:
                row = await self.store.sit_down(table_id, user["user_id"], buyin, queue_id=queue_id)
            except QueueGone:
                await self.notify.delete(user["user_id"], probe)
                raise UserError("public.queue_gone")
            except AlreadySeated:
                raise UserError("table.seated_elsewhere")
            except InsufficientChips:
                raise UserError("table.not_enough_chips", need=buyin, have=player["current_balance"])
            name = (user.get("first_name") or "Player")[:24] if session.public else (user.get("first_name") or "Player")
            seat = SeatInfo(row.id, row.seat_no, user["user_id"], name, buyin, lang,
                            player["card_skin"], player["table_skin"])
            session.seats[seat.user_id] = seat
            self.by_user[seat.user_id] = table_id
            await self.notify.edit(user["user_id"], probe, t(lang, "table.joined_dm", buyin=buyin,
                                                             sb=session.small_blind, bb=session.big_blind,
                                                             turn=self.settings.turn_seconds))
            if session.public and session.status == "running":
                await self._announce(session, t(session.lang, "public.sat_down", name=esc(seat.name),
                                                n=len(session.seats), max=session.max_seats), exclude=seat.user_id)
            await self._refresh_lobby(session)
            if session.status == "running" and not session.in_hand and session.next_hand_task is None:
                self._schedule_next_hand(session)
            return seat

    async def leave(self, user_id: int) -> str:
        """Stand up. Mid-hand the player folds and is cashed out when the hand ends."""
        session = self.session_for_user(user_id)
        if session is None:
            raise UserError("table.not_seated")
        async with session.lock:
            seat = session.seats.get(user_id)
            if seat is None:
                raise UserError("table.not_seated")
            if session.in_hand and any(s.user_id == user_id for s in session.eng.seats):
                eng_seat = session.eng.seats[session.eng.seat_of(user_id)]
                seat.leaving = True
                if not eng_seat.folded and not eng_seat.all_in:
                    was_current = session.eng.current == session.eng.seat_of(user_id)
                    session.eng.force_fold(user_id)
                    await self._after_action(session, user_id, Action.FOLD, 0, auto=False, forced=not was_current)
                return "after_hand"
            await self._stand_up(session, seat, "table.left")
            await self._refresh_lobby(session)
            if session.status == "running" and len(self._eligible(session)) < 2:
                self._arm_idle(session)
            return "now"

    async def _stand_up(self, session: TableSession, seat: SeatInfo, key: str) -> int:
        chips = await self.store.stand_up(seat.seat_id)
        session.seats.pop(seat.user_id, None)
        self.by_user.pop(seat.user_id, None)
        await self._clear_prompt(session, seat)
        await self.notify.send(seat.user_id, t(seat.lang, "table.cashed_out", chips=chips))
        await self._announce(session, t(session.lang, key, name=esc(seat.name), chips=chips))
        if session.public and self.public is not None:
            self.public.seat_freed(session)
        return chips

    async def _announce(self, session: TableSession, text: str, buttons: Buttons | None = None,
                        exclude: int | None = None) -> None:
        """Public information about the table: to the group chat, or to every seated player's DM.

        Only shared facts go through here (actions, board, pot, results): hole cards are
        sent one by one to their owner and never through this method.
        """
        if not session.public:
            await self.notify.send(session.chat_id, text, buttons)
            return
        for seat in session.ordered_seats():
            if seat.user_id != exclude:
                await self.notify.send(seat.user_id, text, buttons)

    # ============================================================= settings
    async def change_setting(self, table_id: int, user_id: int, what: str) -> None:
        session = self._session_or_error(table_id, group_only=True)
        async with session.lock:
            if user_id != session.creator_id:
                raise UserError("table.creator_only")
            if session.status != "lobby":
                raise UserError("table.settings_locked")
            if what == "blinds":
                idx = next((i for i, p in enumerate(BLIND_PRESETS) if p == (session.small_blind, session.big_blind)), -1)
                session.small_blind, session.big_blind = BLIND_PRESETS[(idx + 1) % len(BLIND_PRESETS)]
                session.min_buyin, session.max_buyin = session.big_blind * MIN_BUYIN_BB, session.big_blind * MAX_BUYIN_BB
                for seat in list(session.seats.values()):  # stacks must fit the new buy-in range
                    if not session.min_buyin <= seat.stack <= session.max_buyin:
                        await self._stand_up(session, seat, "table.unseated_settings")
            elif what == "seats":
                options = list(range(max(2, len(session.seats)), 10))
                session.max_seats = options[(options.index(session.max_seats) + 1) % len(options)] if session.max_seats in options else options[0]
            else:
                raise UserError("error.unknown")
            await self.store.update_table_settings(table_id, session.small_blind, session.big_blind, session.min_buyin,
                                                   session.max_buyin, session.max_seats)
            session.confirming = False
            await self._refresh_lobby(session)

    # ================================================================ start
    async def request_start(self, table_id: int, user_id: int) -> None:
        session = self._session_or_error(table_id, group_only=True)
        async with session.lock:
            if user_id != session.creator_id:
                raise UserError("table.creator_only")
            if session.status != "lobby":
                raise UserError("table.already_started")
            if len(session.seats) < 2:
                raise UserError("table.need_two")
            session.confirming = True
            await self._refresh_lobby(session)

    async def confirm_start(self, table_id: int, user_id: int) -> None:
        session = self._session_or_error(table_id, group_only=True)
        async with session.lock:
            if user_id != session.creator_id:
                raise UserError("table.creator_only")
            if session.status != "lobby" or not session.confirming:
                raise UserError("error.outdated")
            if len(session.seats) < 2:
                raise UserError("table.need_two")
            session.status = "running"
            session.confirming = False
            await self.store.set_table_running(table_id)
            if session.idle_task:
                session.idle_task.cancel()
                session.idle_task = None
            await self._refresh_lobby(session)
            await self._start_hand(session)

    async def cancel_start(self, table_id: int, user_id: int) -> None:
        session = self._session_or_error(table_id, group_only=True)
        async with session.lock:
            if user_id != session.creator_id:
                raise UserError("table.creator_only")
            session.confirming = False
            await self._refresh_lobby(session)

    async def end_table(self, table_id: int, user_id: int, is_admin: bool = False) -> None:
        session = self._session_or_error(table_id, group_only=not is_admin)
        async with session.lock:
            if user_id != session.creator_id and not is_admin:
                raise UserError("table.creator_only")
            key = "table.closed_admin" if is_admin and user_id != session.creator_id else "table.closed_creator"
            await self._close(session, "admin" if is_admin else "creator", announce_key=key)

    def _session_or_error(self, table_id: int, group_only: bool = False) -> TableSession:
        session = self.sessions.get(table_id)
        if session is None or session.status == "closed":
            raise UserError("error.table_gone")
        if group_only and session.public:
            raise UserError("public.no_creator")  # a public table has no owner: nobody can reconfigure or end it
        return session

    async def _close(self, session: TableSession, reason: str, announce_key: str) -> None:
        if session.status == "closed":
            return
        for task in (session.timer, session.next_hand_task, session.idle_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        session.timer = session.next_hand_task = session.idle_task = None
        voided = session.in_hand
        returned = await self.store.close_table(session.table_id, reason)
        results = await self.store.table_results(session.table_id)
        session.status = "closed"
        session.engine = None
        seated = session.ordered_seats()
        for seat in seated:
            self.by_user.pop(seat.user_id, None)
            await self._clear_prompt(session, seat)
            chips = returned.get(seat.user_id, 0)
            await self.notify.send(seat.user_id, t(seat.lang, "table.closed_dm", chips=chips))
        session.seats.clear()
        self.sessions.pop(session.table_id, None)
        self.by_chat.pop(session.chat_id, None)
        lines = [t(session.lang, announce_key)]
        if voided:
            lines.append(t(session.lang, "table.hand_voided"))
        if results:
            lines.append(t(session.lang, "table.results_title"))
            for r in results:
                diff = (r["final"] or 0) - r["buyin_total"]
                lines.append(t(session.lang, "table.results_line", name=esc(r["first_name"] or r["user_id"]),
                               buyin=r["buyin_total"], final=r["final"] or 0, diff=f"{diff:+d}"))
        if session.public:
            log.info("public table %s closed (%s), %d players refunded", session.table_id, reason, len(seated))
            for seat in seated:
                await self.notify.send(seat.user_id, "\n".join(lines))
            return
        if session.lobby_msg:
            await self.notify.edit(session.chat_id, session.lobby_msg, t(session.lang, "table.lobby_closed"))
        await self.notify.send(session.chat_id, "\n".join(lines))

    # ================================================================ hands
    def _eligible(self, session: TableSession) -> list[SeatInfo]:
        return [s for s in session.ordered_seats() if s.stack > 0 and not s.leaving]

    def _schedule_next_hand(self, session: TableSession) -> None:
        async def later() -> None:
            await asyncio.sleep(self.settings.pause_between_hands)
            async with session.lock:
                if session.status == "running" and not session.in_hand:
                    await self._start_hand(session)
                if session.next_hand_task is asyncio.current_task():
                    session.next_hand_task = None

        session.next_hand_task = asyncio.create_task(later())

    async def _start_hand(self, session: TableSession) -> None:
        players = self._eligible(session)
        if len(players) < 2:
            await self._announce(session, t(session.lang, "public.waiting_players" if session.public
                                            else "table.waiting_players"))
            self._arm_idle(session)
            if session.public and self.public is not None:
                self.public.seat_freed(session)
            return
        if session.idle_task:
            session.idle_task.cancel()
            session.idle_task = None
        ids = [p.user_id for p in players]
        if session.button_user in ids or session.button_user is None:
            if session.button_user is None:
                button = secrets.randbelow(len(players))
            else:
                button = (ids.index(session.button_user) + 1) % len(players)
        else:  # previous button left: next seat clockwise after their seat number
            prev_no = session.seats[session.button_user].seat_no if session.button_user in session.seats \
                else session.button_seat_no
            button = next((i for i, p in enumerate(players) if p.seat_no > prev_no), 0)
        session.button_user = ids[button]
        session.button_seat_no = players[button].seat_no
        session.engine = HandEngine([(p.user_id, p.name, p.stack) for p in players], button,
                                    session.small_blind, session.big_blind)
        session.hand_no += 1
        session.seq = 0
        session.hand_id = uuid.uuid4().hex
        session.log_lines = []
        session.last_street = Street.PREFLOP
        await self.store.start_hand(session.hand_id, session.table_id, session.hand_no,
                                    [{"user_id": p.user_id, "seat_id": p.seat_id, "stack": p.stack} for p in players])
        eng = session.eng
        sb_name, bb_name = eng.seats[eng.sb_index].name, eng.seats[eng.bb_index].name
        session.log_lines.append(t(session.lang, "hand.started", no=session.hand_no, button=esc(players[button].name),
                                   sb=esc(sb_name), bb=esc(bb_name), small=session.small_blind, big=session.big_blind))
        await self._send_group_table(session, t(session.lang, "hand.caption_start", no=session.hand_no))
        if session.public:
            await self._update_log(session)
        else:
            session.log_msg = await self.notify.send(session.chat_id, "\n".join(session.log_lines))
        for p in players:
            await self._send_hole_cards(session, p)
        await self._prompt(session)

    async def _send_hole_cards(self, session: TableSession, seat: SeatInfo) -> None:
        eng = session.eng
        hole = eng.seats[eng.seat_of(seat.user_id)].hole
        caption = t(seat.lang, "hand.your_cards", no=session.hand_no, cards=format_cards(hole), stack=seat.stack)
        image = await self._render("hand", cards=hole, card_skin=seat.card_skin, table_skin=seat.table_skin)
        sent = await self.notify.send_photo(seat.user_id, image, caption) if image else None
        if sent is None:
            await self.notify.send(seat.user_id, caption)

    async def _render(self, kind: str, **kwargs: Any) -> bytes | None:
        if self.render is None or not self.settings.render_images:
            return None
        try:
            return await self.render(kind, **kwargs)
        except Exception:  # rendering must never break the game
            log.exception("render failed")
            return None

    async def _send_group_table(self, session: TableSession, caption: str, reveal: set | None = None) -> None:
        eng = session.eng
        if session.public:
            # Text only: one picture per street for every player would hit Telegram's flood limits.
            board = format_cards(eng.board) if eng.board else "—"
            seats_line = " · ".join(
                f"{'🔘' if i == eng.button else ''}{esc(s.name)} {s.stack}{' ✖' if s.folded else ''}"
                for i, s in enumerate(eng.seats))
            text = f"{caption}\n{t(session.lang, 'hand.board_line', board=board, pot=eng.pot)}\n{seats_line}"
            await self._announce(session, text)
            for seat in session.seats.values():
                seat.log_msg, seat.log_text = None, ""  # a fresh log message below this one
            return
        seats = []
        for i, s in enumerate(eng.seats):
            shown = s.hole if reveal and s.user_id in reveal else None
            seats.append({"name": s.name, "stack": s.stack, "cards": shown, "folded": s.folded,
                          "active": i == eng.current, "dealer": i == eng.button})
        creator_seat = session.seats.get(session.creator_id)
        image = await self._render("table", seats=seats, board=list(eng.board),
                                   card_skin=DEFAULT_CARD_SKIN,
                                   table_skin=creator_seat.table_skin if creator_seat else DEFAULT_TABLE_SKIN)
        board = format_cards(eng.board) if eng.board else "—"
        full = f"{caption}\n{t(session.lang, 'hand.board_line', board=board, pot=eng.pot)}"
        if image is None or await self.notify.send_photo(session.chat_id, image, full) is None:
            await self.notify.send(session.chat_id, full)

    # ---------------------------------------------------------- turn prompt
    def _action_buttons(self, session: TableSession, seat: SeatInfo) -> Buttons:
        eng = session.eng
        i = eng.seat_of(seat.user_id)
        legal = eng.legal(i)
        base = f"g:{session.table_id}:{session.hand_no}:{session.seq}"
        lang = seat.lang
        row1 = []
        if Action.FOLD in legal.actions:
            row1.append((t(lang, "btn.fold"), f"{base}:f"))
        if Action.CHECK in legal.actions:
            row1.append((t(lang, "btn.check"), f"{base}:k"))
        if Action.CALL in legal.actions:
            row1.append((t(lang, "btn.call", amount=legal.to_call), f"{base}:c"))
        rows: list[list[tuple]] = [row1]
        if legal.max_raise_to:
            verb = "btn.bet" if Action.BET in legal.actions else "btn.raise"
            pot_after_call = eng.pot + legal.to_call
            targets = sorted({legal.min_raise_to,
                              max(legal.min_raise_to, min(legal.max_raise_to, eng.current_bet + pot_after_call // 2)),
                              max(legal.min_raise_to, min(legal.max_raise_to, eng.current_bet + pot_after_call))})
            targets = [x for x in targets if x < legal.max_raise_to][:3]
            if targets:
                rows.append([(t(lang, verb, amount=x), f"{base}:r:{x}") for x in targets])
            rows.append([(t(lang, "btn.custom"), f"{base}:x"), (t(lang, "btn.all_in", amount=legal.max_raise_to), f"{base}:a")])
        elif Action.ALL_IN in legal.actions:
            rows.append([(t(lang, "btn.all_in", amount=eng.seats[i].total_on_street), f"{base}:a")])
        return rows

    def _turn_text(self, session: TableSession, seat: SeatInfo) -> str:
        eng = session.eng
        i = eng.seat_of(seat.user_id)
        s = eng.seats[i]
        legal = eng.legal(i)
        lines = [
            t(seat.lang, "turn.title", no=session.hand_no, street=t(seat.lang, f"street.{eng.street.value}")),
            t(seat.lang, "turn.cards", cards=format_cards(s.hole), board=format_cards(eng.board) if eng.board else "—"),
            t(seat.lang, "turn.pot", pot=eng.pot, stack=s.stack, bet=s.bet),
        ]
        if legal.to_call:
            lines.append(t(seat.lang, "turn.to_call", amount=legal.to_call))
        lines.append(t(seat.lang, "turn.timer", seconds=self.settings.turn_seconds))
        return "\n".join(lines)

    async def _prompt(self, session: TableSession) -> None:
        eng = session.eng
        if eng is None:
            return
        if eng.finished:
            await self._finish_hand(session)
            return
        actor = eng.seats[eng.turn]
        seat = session.seats.get(actor.user_id)
        if seat is None:  # should not happen: seat left without folding
            eng.force_fold(actor.user_id)
            await self._prompt(session)
            return
        await self._clear_prompt(session, seat)
        seat.prompt_msg = await self.notify.send(seat.user_id, self._turn_text(session, seat), self._action_buttons(session, seat))
        await self._update_log(session, t(session.lang, "turn.waiting", name=esc(seat.name), seconds=self.settings.turn_seconds))
        if seat.prompt_msg is None:
            if session.public:
                # Unreachable in DM (blocked the bot): fold now and stand up after the hand
                # instead of making everybody wait for the turn timer twice.
                log.info("public table %s: seat %s unreachable, folding", session.table_id, seat.seat_id)
                seat.leaving = seat.away = True
                session.eng.force_fold(seat.user_id)
                await self._after_action(session, seat.user_id, Action.FOLD, 0, auto=True, forced=True)
                return
            await self.notify.send(session.chat_id, t(session.lang, "turn.no_dm", name=esc(seat.name), bot=self.bot_username))
        self._arm_timer(session)

    def _arm_timer(self, session: TableSession) -> None:
        if session.timer:
            session.timer.cancel()
        hand_no, seq = session.hand_no, session.seq

        async def expire() -> None:
            await asyncio.sleep(self.settings.turn_seconds)
            async with session.lock:
                if session.timer is asyncio.current_task():
                    session.timer = None
                await self._turn_timed_out(session, hand_no, seq)

        session.timer = asyncio.create_task(expire())

    async def _turn_timed_out(self, session: TableSession, hand_no: int, seq: int) -> None:
        """The player to act ran out of time (called under the session lock)."""
        if session.status != "running" or session.hand_no != hand_no or session.seq != seq or not session.in_hand:
            return
        uid = session.eng.seats[session.eng.turn].user_id
        seat = session.seats.get(uid)
        if seat is not None:
            seat.timeouts += 1
        if seat is not None and seat.timeouts >= AFK_TIMEOUTS:
            # Away from the table: fold now (even if a check was free) and stand up after the hand.
            seat.leaving = seat.away = True
            session.eng.force_fold(uid)
            action = Action.FOLD
        else:
            action = session.eng.timeout()
        await self._after_action(session, uid, action, 0, auto=True)

    async def _clear_prompt(self, session: TableSession, seat: SeatInfo, note: str | None = None) -> None:
        if seat.prompt_msg:
            if note:
                await self.notify.edit(seat.user_id, seat.prompt_msg, note)
            else:
                await self.notify.delete(seat.user_id, seat.prompt_msg)
            seat.prompt_msg = None

    async def _update_log(self, session: TableSession, footer: str = "") -> None:
        text = "\n".join(session.log_lines[-25:] + ([footer] if footer else []))
        if session.public:
            for seat in session.ordered_seats():
                if seat.log_text == text:
                    continue  # nothing new for this player: skip the call (Telegram flood limits)
                buttons = [[(t(seat.lang, "public.btn.report"), f"p:rep:{session.table_id}"),
                            (t(seat.lang, "public.btn.leave"), "p:leave")]]
                if not (seat.log_msg and await self.notify.edit(seat.user_id, seat.log_msg, text, buttons)):
                    seat.log_msg = await self.notify.send(seat.user_id, text, buttons)
                seat.log_text = text
            return
        if session.log_msg:
            await self.notify.edit(session.chat_id, session.log_msg, text)
        else:
            session.log_msg = await self.notify.send(session.chat_id, text)

    # ------------------------------------------------------------ actions
    async def act(self, user_id: int, table_id: int, hand_no: int, seq: int, code: str, amount: int = 0) -> str | None:
        """Handle an action button. Returns an info key for the callback answer."""
        session = self.sessions.get(table_id)
        if session is None or session.status == "closed":
            raise UserError("error.table_gone")
        async with session.lock:
            if not session.in_hand or session.hand_no != hand_no or session.seq != seq:
                raise UserError("error.outdated")
            eng = session.eng
            if eng.seats[eng.turn].user_id != user_id:
                raise UserError("turn.not_yours")
            seat = session.seats[user_id]
            if code == "x":
                session.custom_amount_user = user_id
                legal = eng.legal(eng.turn)
                await self.notify.send(user_id, t(seat.lang, "turn.custom_prompt", min=legal.min_raise_to, max=legal.max_raise_to))
                return "turn.custom_hint"
            mapping = {"f": Action.FOLD, "k": Action.CHECK, "c": Action.CALL, "a": Action.ALL_IN}
            if code == "r":
                action = Action.BET if Action.BET in eng.legal(eng.turn).actions else Action.RAISE
            elif code in mapping:
                action = mapping[code]
            else:
                raise UserError("error.unknown")
            try:
                eng.act(user_id, action, amount)
            except IllegalAction:
                raise UserError("turn.illegal")
            seat.timeouts = 0
            await self._after_action(session, user_id, action, amount, auto=False)
            return None

    async def custom_amount(self, user_id: int, amount: int) -> bool:
        """A number typed in DM after pressing "custom amount". Returns True if consumed."""
        session = self.session_for_user(user_id)
        if session is None or session.custom_amount_user != user_id:
            return False
        async with session.lock:
            if session.custom_amount_user != user_id or not session.in_hand:
                return False
            eng = session.eng
            if eng.seats[eng.turn].user_id != user_id:
                session.custom_amount_user = None
                return False
            legal = eng.legal(eng.turn)
            seat = session.seats[user_id]
            if not legal.max_raise_to:
                session.custom_amount_user = None
                return False
            if not legal.min_raise_to <= amount <= legal.max_raise_to:
                await self.notify.send(user_id, t(seat.lang, "turn.custom_range", min=legal.min_raise_to, max=legal.max_raise_to))
                return True
            action = Action.BET if Action.BET in legal.actions else Action.RAISE
            eng.act(user_id, action, amount)
            seat.timeouts = 0
            await self._after_action(session, user_id, action, amount, auto=False)
            return True

    def _describe(self, session: TableSession, user_id: int) -> str:
        last = [a for a in session.eng.actions if a["user_id"] == user_id][-1]
        key = f"act.{last['action']}"
        return t(session.lang, key, amount=last["amount"])

    async def _after_action(self, session: TableSession, user_id: int, action: Action, amount: int,
                            auto: bool, forced: bool = False) -> None:
        if session.timer and session.timer is not asyncio.current_task():
            session.timer.cancel()
        session.timer = None
        session.seq += 1
        session.custom_amount_user = None
        eng = session.eng
        seat = session.seats.get(user_id)
        what = self._describe(session, user_id)
        prefix = t(session.lang, "act.auto_prefix") if auto else ""
        name = esc(seat.name if seat else eng.seats[eng.seat_of(user_id)].name)
        session.log_lines.append(f"{prefix}<b>{name}</b> — {what}")
        if seat and not forced:
            await self._clear_prompt(session, seat, note=t(seat.lang, "turn.done", what=self._describe_for(seat, eng, user_id)))
        street_changed = eng.street != session.last_street
        if eng.finished:
            await self._update_log(session)
            await self._finish_hand(session)
            return
        if street_changed:
            session.last_street = eng.street
            session.log_lines.append(t(session.lang, "street.header", street=t(session.lang, f"street.{eng.street.value}"),
                                       board=format_cards(eng.board)))
            await self._send_group_table(session, t(session.lang, f"street.{eng.street.value}"))
            session.log_msg = None  # start a fresh log message below the new table image
        await self._prompt(session)

    def _describe_for(self, seat: SeatInfo, eng: HandEngine, user_id: int) -> str:
        last = [a for a in eng.actions if a["user_id"] == user_id][-1]
        return t(seat.lang, f"act.{last['action']}", amount=last["amount"])

    # ------------------------------------------------------------- results
    async def _finish_hand(self, session: TableSession) -> None:
        eng = session.eng
        result = eng.result
        assert result is not None
        if session.timer and session.timer is not asyncio.current_task():
            session.timer.cancel()
        session.timer = None
        seat_ids = {s.user_id: session.seats[s.user_id].seat_id for s in result.seats}
        summary = {
            "hand_no": session.hand_no, "board": [c.code for c in result.board], "ended_by": result.ended_by,
            "pots": [{"amount": p["amount"], "winners": p["winners"]} for p in result.pots],
            "actions": result.actions,
        }
        try:
            assert session.hand_id is not None
            applied = await self.store.complete_hand(session.hand_id, session.table_id, session.chat_id, seat_ids,
                                                     result.seats, summary, session.button_user)
        except StoreError:
            log.exception("failed to save hand %s; closing table safely", session.hand_id)
            await self._close(session, "db_error", announce_key="table.closed_error")
            return
        if not applied:
            log.warning("hand %s was already applied", session.hand_id)
        elif self.rewards is not None:
            try:
                await self.rewards.after_hand([r.user_id for r in result.seats])
            except Exception:  # a reward problem must never stop the game
                log.exception("referral settlement failed after hand %s", session.hand_id)
        for r in result.seats:
            session.seats[r.user_id].stack = r.final_stack
        session.engine = None
        session.last_street = Street.PREFLOP

        lang = session.lang
        lines = [t(lang, "result.title", no=session.hand_no)]
        if result.ended_by == "showdown":
            for r in result.seats:
                if not r.folded and r.hand is not None:
                    lines.append(t(lang, "result.shown", name=esc(r.name), cards=format_cards(r.hole),
                                   hand=t(lang, r.hand.name_key)))
            lines.append(t(lang, "result.board", board=format_cards(result.board)))
        for pot_no, pot in enumerate(result.pots):
            names = ", ".join(esc(next(s.name for s in result.seats if s.user_id == w)) for w in pot["winners"])
            key = "result.pot_split" if len(pot["winners"]) > 1 else "result.pot_won"
            label = t(lang, "result.main_pot") if pot_no == 0 else t(lang, "result.side_pot", n=pot_no)
            lines.append(t(lang, key, pot=label, amount=pot["amount"], names=names))
        if result.ended_by == "showdown":
            reveal = {r.user_id for r in result.seats if not r.folded}
            session.engine = eng  # temporarily for rendering the final board
            await self._send_group_table(session, "\n".join(lines), reveal=reveal)
            session.engine = None
        else:
            await self._announce(session, "\n".join(lines))

        for r in result.seats:
            seat = session.seats[r.user_id]
            key = "result.dm_win" if r.delta > 0 else ("result.dm_even" if r.delta == 0 else "result.dm_loss")
            await self.notify.send(seat.user_id, t(seat.lang, key, delta=f"{r.delta:+d}", stack=r.final_stack))

        # Leavers and busted players stand up between hands.
        for seat in list(session.seats.values()):
            if seat.leaving:
                await self._stand_up(session, seat, "table.away_left" if seat.away else "table.left")
            elif seat.stack == 0:
                await self._stand_up(session, seat, "table.busted")
        await self._refresh_lobby(session)
        if session.status == "running":
            self._schedule_next_hand(session)

    # ================================================================ views
    def _lobby_text(self, session: TableSession) -> str:
        lang = session.lang
        lines = [t(lang, "lobby.title" if session.status == "lobby" else "lobby.title_running")]
        lines.append(t(lang, "lobby.settings", sb=session.small_blind, bb=session.big_blind, min=session.min_buyin,
                       max=session.max_buyin, seats=session.max_seats, turn=self.settings.turn_seconds))
        if session.seats:
            lines.append(t(lang, "lobby.players", n=len(session.seats), max=session.max_seats))
            for s in session.ordered_seats():
                lines.append(f"• {esc(s.name)} — {s.stack}")
        else:
            lines.append(t(lang, "lobby.empty"))
        if session.confirming:
            lines.append("")
            lines.append(t(lang, "lobby.confirm_rules", sb=session.small_blind, bb=session.big_blind,
                           turn=self.settings.turn_seconds))
        else:
            lines.append(t(lang, "lobby.hint" if session.status == "lobby" else "lobby.hint_running"))
        return "\n".join(lines)

    def _lobby_buttons(self, session: TableSession) -> Buttons:
        lang, tid = session.lang, session.table_id
        if session.confirming:
            return [[(t(lang, "btn.confirm_start"), f"t:{tid}:go"), (t(lang, "btn.back"), f"t:{tid}:no")]]
        mid = (session.min_buyin + session.max_buyin) // 2
        rows = [[(t(lang, "btn.join", amount=x), f"t:{tid}:j:{x}") for x in sorted({session.min_buyin, mid, session.max_buyin})]]
        rows.append([(t(lang, "btn.leave"), f"t:{tid}:leave"), (t(lang, "btn.rules"), f"t:{tid}:rules")])
        if session.status == "lobby":
            rows.append([(t(lang, "btn.blinds"), f"t:{tid}:blinds"), (t(lang, "btn.seats"), f"t:{tid}:seats")])
            rows.append([(t(lang, "btn.start"), f"t:{tid}:start"), (t(lang, "btn.end"), f"t:{tid}:end")])
        else:
            rows.append([(t(lang, "btn.end"), f"t:{tid}:end")])
        if self.bot_username:
            rows.append([(t(lang, "btn.open_dm"), f"url:https://t.me/{self.bot_username}?start=play")])
        return rows

    async def _refresh_lobby(self, session: TableSession) -> None:
        if session.status == "closed" or session.public:  # the public lobby lives in the bot menu
            return
        text, buttons = self._lobby_text(session), self._lobby_buttons(session)
        if session.lobby_msg and await self.notify.edit(session.chat_id, session.lobby_msg, text, buttons):
            return
        session.lobby_msg = await self.notify.send(session.chat_id, text, buttons)

    async def repost_lobby(self, table_id: int) -> None:
        """/table in the group: send the lobby again at the bottom of the chat."""
        session = self._session_or_error(table_id, group_only=True)
        async with session.lock:
            old = session.lobby_msg
            session.lobby_msg = await self.notify.send(session.chat_id, self._lobby_text(session),
                                                       self._lobby_buttons(session))
            if old:
                await self.notify.edit(session.chat_id, old, t(session.lang, "table.lobby_moved"))

    async def show_state(self, user_id: int) -> bool:
        """/table in DM: re-send the player's cards and, on their turn, fresh buttons."""
        session = self.session_for_user(user_id)
        if session is None:
            return False
        async with session.lock:
            seat = session.seats[user_id]
            if not session.in_hand or user_id not in [s.user_id for s in session.eng.seats]:
                await self.notify.send(user_id, t(seat.lang, "table.state_waiting", stack=seat.stack))
                return True
            eng = session.eng
            if eng.seats[eng.turn].user_id == user_id:
                await self._clear_prompt(session, seat)
                seat.prompt_msg = await self.notify.send(user_id, self._turn_text(session, seat), self._action_buttons(session, seat))
            else:
                s = eng.seats[eng.seat_of(user_id)]
                await self.notify.send(user_id, t(seat.lang, "table.state_hand", cards=format_cards(s.hole),
                                                  board=format_cards(eng.board) if eng.board else "—", pot=eng.pot))
            return True
