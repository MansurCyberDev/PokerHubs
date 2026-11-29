"""Cards and a cryptographically shuffled deck.

The deck is the only source of cards for a hand. Nothing outside this module
can choose which card is dealt: cards are shuffled once with
``secrets.SystemRandom`` and dealt strictly from the top.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Iterable, List, Optional

SUITS = ("♠", "♥", "♦", "♣")
RANKS = ("2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A")
RANK_VALUES = {rank: i + 2 for i, rank in enumerate(RANKS)}
SUIT_EMOJI = {"♠": "♠️", "♥": "♥️", "♦": "♦️", "♣": "♣️"}
# Short codes used for storage ("Ah", "Td", "2c").
_SUIT_CODES = {"♠": "s", "♥": "h", "♦": "d", "♣": "c"}
_CODE_SUITS = {v: k for k, v in _SUIT_CODES.items()}
_RANK_CODES = {"10": "T"}
_CODE_RANKS = {"T": "10"}

_system_random = secrets.SystemRandom()


@dataclass(frozen=True, order=False)
class Card:
    rank: str
    suit: str

    def __post_init__(self) -> None:
        if self.rank not in RANK_VALUES:
            raise ValueError(f"bad rank {self.rank!r}")
        if self.suit not in SUITS:
            raise ValueError(f"bad suit {self.suit!r}")

    @property
    def value(self) -> int:
        return RANK_VALUES[self.rank]

    @property
    def code(self) -> str:
        return f"{_RANK_CODES.get(self.rank, self.rank)}{_SUIT_CODES[self.suit]}"

    @classmethod
    def from_code(cls, code: str) -> "Card":
        code = code.strip()
        rank, suit = code[:-1], code[-1].lower()
        rank = _CODE_RANKS.get(rank.upper(), rank.upper())
        return cls(rank, _CODE_SUITS[suit])

    def pretty(self) -> str:
        return f"{self.rank}{SUIT_EMOJI[self.suit]}"

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return self.pretty()

    def __repr__(self) -> str:
        return f"Card({self.code})"


def full_deck() -> List[Card]:
    return [Card(rank, suit) for suit in SUITS for rank in RANKS]


def parse_cards(codes: str) -> List[Card]:
    """Parse "Ah Kd 10s" / "AhKdTs" style strings (used by tests and history)."""
    parts = codes.replace(",", " ").split()
    if len(parts) == 1 and len(parts[0]) > 3:
        s = parts[0]
        parts = []
        i = 0
        while i < len(s):
            if s[i : i + 2] == "10":
                parts.append(s[i : i + 3])
                i += 3
            else:
                parts.append(s[i : i + 2])
                i += 2
    return [Card.from_code(p) for p in parts]


def format_cards(cards: Iterable[Card]) -> str:
    return " ".join(c.pretty() for c in cards)


class DeckExhausted(RuntimeError):
    pass


class Deck:
    """A single 52-card deck. Every card can be dealt at most once."""

    def __init__(self, cards: Optional[List[Card]] = None, rng: Optional[secrets.SystemRandom] = None):
        if cards is None:
            cards = full_deck()
            (rng or _system_random).shuffle(cards)
        if len(set(cards)) != len(cards):
            raise ValueError("deck contains duplicate cards")
        self._cards: List[Card] = list(cards)
        self._dealt: List[Card] = []

    def __len__(self) -> int:
        return len(self._cards)

    @property
    def dealt(self) -> List[Card]:
        return list(self._dealt)

    def deal(self, count: int = 1) -> List[Card]:
        if count < 0:
            raise ValueError("count must be >= 0")
        if count > len(self._cards):
            raise DeckExhausted(f"need {count} cards, {len(self._cards)} left")
        out, self._cards = self._cards[:count], self._cards[count:]
        self._dealt.extend(out)
        return out

    def burn(self) -> Card:
        return self.deal(1)[0]
