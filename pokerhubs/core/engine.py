"""Pure No-Limit Texas Hold'em hand engine.

The engine knows nothing about Telegram or the database. It takes the players
dealt into one hand (in clockwise seat order), the button position and the
blinds, and enforces the betting rules until the hand is complete. The result
lists, for every player, the chips contributed and won, so the caller can
persist ``delta = payout - contributed`` atomically.

Rules implemented:
* heads-up: the button posts the small blind and acts first pre-flop, last after;
* 3+ players: SB left of the button, BB next, UTG acts first pre-flop;
* minimum bet = big blind, minimum raise = size of the last full bet/raise;
* an all-in for less than a full raise does not reopen betting to players
  who already acted;
* uncalled chips are returned to the bettor;
* side pots by contribution level, split pots with odd chips going to the first
  winner clockwise from the button.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum

from .cards import Card, Deck
from .evaluator import HandValue, evaluate
from .pots import build_pots, distribute

MIN_PLAYERS = 2
MAX_PLAYERS = 9


class Street(str, Enum):
    PREFLOP = "preflop"
    FLOP = "flop"
    TURN = "turn"
    RIVER = "river"
    COMPLETE = "complete"


class Action(str, Enum):
    FOLD = "fold"
    CHECK = "check"
    CALL = "call"
    BET = "bet"
    RAISE = "raise"
    ALL_IN = "all_in"


class IllegalAction(ValueError):
    pass


@dataclass
class Seat:
    user_id: int
    name: str
    start_stack: int
    stack: int
    hole: list[Card] = field(default_factory=list)
    bet: int = 0  # chips committed on the current street
    contributed: int = 0  # chips committed this hand
    folded: bool = False
    all_in: bool = False
    acted_level: int = -1  # raise counter value at this seat's last action

    @property
    def total_on_street(self) -> int:
        return self.stack + self.bet


@dataclass(frozen=True)
class Legal:
    actions: frozenset
    to_call: int
    min_raise_to: int
    max_raise_to: int

    def can(self, action: Action) -> bool:
        return action in self.actions


@dataclass
class SeatResult:
    user_id: int
    name: str
    start_stack: int
    contributed: int
    payout: int
    final_stack: int
    hole: list[Card]
    folded: bool
    hand: HandValue | None

    @property
    def delta(self) -> int:
        return self.payout - self.contributed


@dataclass
class HandResult:
    board: list[Card]
    seats: list[SeatResult]
    pots: list[dict]
    ended_by: str  # "fold" | "showdown"
    actions: list[dict]

    @property
    def winners(self) -> list[int]:
        return [s.user_id for s in self.seats if s.payout > 0]

    def by_user(self, user_id: int) -> SeatResult:
        return next(s for s in self.seats if s.user_id == user_id)


class HandEngine:
    def __init__(
        self,
        players: Sequence[tuple[int, str, int]],
        button: int,
        small_blind: int,
        big_blind: int,
        deck: Deck | None = None,
    ):
        if not MIN_PLAYERS <= len(players) <= MAX_PLAYERS:
            raise ValueError("a hand needs 2..9 players")
        if len({p[0] for p in players}) != len(players):
            raise ValueError("duplicate player in hand")
        if not 0 <= button < len(players):
            raise ValueError("button out of range")
        if small_blind <= 0 or big_blind < small_blind:
            raise ValueError("bad blinds")
        if any(stack <= 0 for _, _, stack in players):
            raise ValueError("every player in a hand needs chips")

        self.seats: list[Seat] = [Seat(uid, name, stack, stack) for uid, name, stack in players]
        self.n = len(self.seats)
        self.button = button
        self.small_blind = small_blind
        self.big_blind = big_blind
        self.deck = deck or Deck()
        self.board: list[Card] = []
        self.street = Street.PREFLOP
        self.current_bet = 0
        self.min_raise = big_blind
        self.raise_counter = 0
        self.pending: set[int] = set()
        self.current: int | None = None
        self.actions: list[dict] = []
        self.result: HandResult | None = None

        self._deal_hole_cards()
        self._post_blinds()

    # ------------------------------------------------------------------ setup
    def _clockwise_from(self, start: int) -> list[int]:
        return [(start + k) % self.n for k in range(self.n)]

    def order_from_button(self, seats: Sequence[int]) -> list[int]:
        """Seats ordered clockwise starting left of the button."""
        wanted = set(seats)
        return [i for i in self._clockwise_from(self.button + 1) if i in wanted]

    def _deal_hole_cards(self) -> None:
        order = self._clockwise_from(self.button + 1)
        for _ in range(2):
            for i in order:
                self.seats[i].hole.extend(self.deck.deal(1))

    @property
    def sb_index(self) -> int:
        return self.button if self.n == 2 else (self.button + 1) % self.n

    @property
    def bb_index(self) -> int:
        return (self.button + 1) % self.n if self.n == 2 else (self.button + 2) % self.n

    def _commit(self, i: int, chips: int) -> int:
        seat = self.seats[i]
        chips = max(0, min(chips, seat.stack))
        seat.stack -= chips
        seat.bet += chips
        seat.contributed += chips
        if seat.stack == 0:
            seat.all_in = True
        return chips

    def _post_blinds(self) -> None:
        sb = self._commit(self.sb_index, self.small_blind)
        bb = self._commit(self.bb_index, self.big_blind)
        self.actions.append({"street": "preflop", "user_id": self.seats[self.sb_index].user_id, "action": "small_blind", "amount": sb})
        self.actions.append({"street": "preflop", "user_id": self.seats[self.bb_index].user_id, "action": "big_blind", "amount": bb})
        self.current_bet = self.big_blind
        self.min_raise = self.big_blind
        self.raise_counter = 0
        self.pending = set(self._able())
        first = self.button if self.n == 2 else (self.bb_index + 1) % self.n
        self._set_next_actor(first, include_start=True)

    # ---------------------------------------------------------------- queries
    def _able(self) -> list[int]:
        return [i for i, s in enumerate(self.seats) if not s.folded and not s.all_in]

    def _live(self) -> list[int]:
        return [i for i, s in enumerate(self.seats) if not s.folded]

    @property
    def finished(self) -> bool:
        return self.result is not None

    @property
    def turn(self) -> int:
        """Index of the seat to act; raises if nobody is to act (hand over)."""
        if self.current is None:
            raise IllegalAction("nobody is to act")
        return self.current

    @property
    def pot(self) -> int:
        return sum(s.contributed for s in self.seats)

    def seat_of(self, user_id: int) -> int:
        for i, s in enumerate(self.seats):
            if s.user_id == user_id:
                return i
        raise KeyError(user_id)

    def _raise_cap(self, i: int) -> int:
        """Highest total bet that someone else could still match."""
        others = [s.total_on_street for j, s in enumerate(self.seats) if j != i and not s.folded]
        return min(self.seats[i].total_on_street, max(others) if others else 0)

    def legal(self, i: int) -> Legal:
        seat = self.seats[i]
        if self.finished or i != self.current or seat.folded or seat.all_in:
            return Legal(frozenset(), 0, 0, 0)
        to_call = max(0, self.current_bet - seat.bet)
        actions = set()
        if to_call == 0:
            actions.add(Action.CHECK)
        else:
            actions.update({Action.FOLD, Action.CALL})
        others_can_act = any(j != i for j in self._able())
        reopened = seat.acted_level < self.raise_counter
        cap = self._raise_cap(i)
        min_to = self.big_blind if self.current_bet == 0 else self.current_bet + self.min_raise
        min_to = min(min_to, cap)  # a short stack may only raise all-in
        can_raise = others_can_act and reopened and cap > self.current_bet and seat.stack > to_call
        if can_raise:
            actions.add(Action.BET if self.current_bet == 0 else Action.RAISE)
            actions.add(Action.ALL_IN)
        elif seat.stack <= to_call and seat.stack > 0:
            actions.add(Action.ALL_IN)  # calling all-in
        return Legal(frozenset(actions), min(to_call, seat.stack), min_to if can_raise else 0, cap if can_raise else 0)

    # ---------------------------------------------------------------- actions
    def act(self, user_id: int, action: Action | str, amount: int = 0) -> None:
        """Apply ``action`` for ``user_id``. ``amount`` is the *raise-to* total."""
        if self.finished:
            raise IllegalAction("hand is over")
        action = Action(action)
        i = self.seat_of(user_id)
        if i != self.current:
            raise IllegalAction("not your turn")
        legal = self.legal(i)
        if action not in legal.actions:
            raise IllegalAction(f"{action.value} is not allowed now")
        seat = self.seats[i]

        if action == Action.FOLD:
            seat.folded = True
            self._log(i, action, 0)
        elif action == Action.CHECK:
            self._log(i, action, 0)
        elif action == Action.CALL:
            added = self._commit(i, self.current_bet - seat.bet)
            self._log(i, Action.ALL_IN if seat.all_in else action, added)
        else:
            if action == Action.ALL_IN:
                target = legal.max_raise_to if legal.max_raise_to else seat.total_on_street
            else:
                target = int(amount)
                if not legal.min_raise_to <= target <= legal.max_raise_to:
                    raise IllegalAction(f"amount must be between {legal.min_raise_to} and {legal.max_raise_to}")
            if target <= self.current_bet:  # all-in that is only a call
                added = self._commit(i, target - seat.bet)
                self._log(i, Action.ALL_IN if seat.all_in else Action.CALL, added)
            else:
                increment = target - self.current_bet
                full = increment >= self.min_raise or self.current_bet == 0
                kind = Action.BET if self.current_bet == 0 else Action.RAISE
                self._commit(i, target - seat.bet)
                if full:
                    self.min_raise = max(self.min_raise, increment) if self.current_bet else max(increment, self.big_blind)
                    self.raise_counter += 1
                self.current_bet = target
                self.pending = set(self._able()) - {i}
                self._log(i, Action.ALL_IN if seat.all_in else kind, target)
        seat.acted_level = self.raise_counter
        self.pending.discard(i)
        self._advance(i)

    def timeout(self) -> Action:
        """Auto-action for the player whose turn it is: check if free, else fold."""
        if self.current is None or self.finished:
            raise IllegalAction("nobody to act")
        uid = self.seats[self.current].user_id
        action = Action.CHECK if Action.CHECK in self.legal(self.current).actions else Action.FOLD
        self.act(uid, action)
        return action

    def force_fold(self, user_id: int) -> None:
        """Fold a player out of turn (they left the table)."""
        if self.finished:
            return
        i = self.seat_of(user_id)
        seat = self.seats[i]
        if seat.folded or seat.all_in:
            return
        if i == self.current:
            # Not ``act(FOLD)``: a player who leaves while checking is free must
            # still be folded (the fold button is hidden then, not the right to leave).
            seat.folded = True
            seat.acted_level = self.raise_counter
            self.pending.discard(i)
            self._log(i, Action.FOLD, 0)
            self._advance(i)
            return
        seat.folded = True
        self.pending.discard(i)
        self._log(i, Action.FOLD, 0)
        if len(self._live()) == 1:
            self._finish_fold()
        elif self._betting_closed():
            self._end_street()
        elif self.current not in self.pending:
            self._set_next_actor(self.current if self.current is not None else i)

    def _log(self, i: int, action: Action, amount: int) -> None:
        self.actions.append({"street": self.street.value, "user_id": self.seats[i].user_id, "action": action.value, "amount": amount})

    # ------------------------------------------------------------- progression
    def _set_next_actor(self, start: int, include_start: bool = False) -> None:
        order = self._clockwise_from(start if include_start else start + 1)
        self.current = next((j for j in order if j in self.pending), None)
        if self.current is None or self._betting_closed():
            self._end_street()

    def _betting_closed(self) -> bool:
        able = self._able()
        if not self.pending:
            return True
        if len(able) == 1 and able[0] in self.pending:
            # Only one player can still act; they act only if facing a bet.
            highest = max(self.seats[j].bet for j in self._live())
            return self.seats[able[0]].bet >= highest and len(self._live()) > 1
        return False

    def _advance(self, last: int) -> None:
        if len(self._live()) == 1:
            self._finish_fold()
            return
        if self._betting_closed():
            self._end_street()
        else:
            self._set_next_actor(last)

    def _return_uncalled(self) -> None:
        bets = sorted(((s.bet, i) for i, s in enumerate(self.seats)), reverse=True)
        if len(bets) < 2:
            return
        (top, ti), (second, _) = bets[0], bets[1]
        if top > second and not self.seats[ti].folded:
            refund = top - second
            seat = self.seats[ti]
            seat.bet -= refund
            seat.contributed -= refund
            seat.stack += refund
            if seat.stack > 0:
                seat.all_in = False
            self.actions.append({"street": self.street.value, "user_id": seat.user_id, "action": "uncalled_return", "amount": refund})

    def _end_street(self) -> None:
        while not self.finished:
            self._return_uncalled()
            for s in self.seats:
                s.bet = 0
                s.acted_level = -1
            self.current_bet = 0
            self.min_raise = self.big_blind
            self.raise_counter = 0
            if self.street == Street.RIVER:
                self._finish_showdown()
                return
            self._deal_next_street()
            self.pending = set(self._able())
            if len(self.pending) >= 2:
                self.current = None
                self._set_next_actor(self.button)
                return
            # Zero or one player can act: run the board out.
            self.pending = set()
            self.current = None

    def _deal_next_street(self) -> None:
        self.deck.burn()
        if self.street == Street.PREFLOP:
            self.board.extend(self.deck.deal(3))
            self.street = Street.FLOP
        elif self.street == Street.FLOP:
            self.board.extend(self.deck.deal(1))
            self.street = Street.TURN
        elif self.street == Street.TURN:
            self.board.extend(self.deck.deal(1))
            self.street = Street.RIVER

    # ----------------------------------------------------------------- results
    def _finish_fold(self) -> None:
        self._return_uncalled()
        winner = self._live()[0]
        payouts = {winner: self.pot}
        pots = [{"amount": self.pot, "eligible": [winner], "winners": [winner], "shares": {winner: self.pot}}]
        self._finalize(payouts, pots, "fold", hands={})

    def _finish_showdown(self) -> None:
        live = self._live()
        hands: dict[int, HandValue] = {i: evaluate(self.seats[i].hole + self.board) for i in live}
        contributions = {i: s.contributed for i, s in enumerate(self.seats)}
        folded = {i for i, s in enumerate(self.seats) if s.folded}
        pots = build_pots(contributions, folded)
        payouts, details = distribute(pots, lambda i: hands[i], self.order_from_button)
        self._finalize(payouts, details, "showdown", hands)

    def _finalize(self, payouts: dict[int, int], pots: list[dict], ended_by: str, hands: dict[int, HandValue]) -> None:
        total_in = self.pot
        if sum(payouts.values()) != total_in:
            raise AssertionError(f"pot mismatch: paid {sum(payouts.values())} of {total_in}")
        seats: list[SeatResult] = []
        for i, s in enumerate(self.seats):
            payout = payouts.get(i, 0)
            s.stack += payout
            final = s.start_stack - s.contributed + payout
            if final != s.stack or final < 0:
                raise AssertionError("stack accounting error")
            seats.append(SeatResult(s.user_id, s.name, s.start_stack, s.contributed, payout, final, list(s.hole), s.folded, hands.get(i)))
        if sum(r.delta for r in seats) != 0:
            raise AssertionError("chips created or destroyed")
        self.street = Street.COMPLETE
        self.current = None
        self.pending = set()
        user_pots = [
            {"amount": p["amount"], "winners": [self.seats[w].user_id for w in p["winners"]],
             "shares": {self.seats[w].user_id: c for w, c in p["shares"].items()}}
            for p in pots
        ]
        self.result = HandResult(list(self.board), seats, user_pots, ended_by, list(self.actions))
