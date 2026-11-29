"""Texas Hold'em hand evaluator (best 5 of 5-7 cards)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations

from .cards import Card

# Category ids, weakest to strongest. Keys are localisation keys.
HIGH_CARD, ONE_PAIR, TWO_PAIR, THREE_OF_A_KIND, STRAIGHT, FLUSH, FULL_HOUSE, FOUR_OF_A_KIND, STRAIGHT_FLUSH, ROYAL_FLUSH = range(10)

CATEGORY_KEYS = (
    "hand.high_card",
    "hand.one_pair",
    "hand.two_pair",
    "hand.three_of_a_kind",
    "hand.straight",
    "hand.flush",
    "hand.full_house",
    "hand.four_of_a_kind",
    "hand.straight_flush",
    "hand.royal_flush",
)


@dataclass(frozen=True, order=True)
class HandValue:
    """Comparable hand strength: compare category first, then kickers."""

    category: int
    kickers: tuple[int, ...]

    @property
    def name_key(self) -> str:
        return CATEGORY_KEYS[self.category]


def _straight_high(values: Sequence[int]) -> int:
    """Return the high card of a straight in ``values`` (5 distinct values) or 0."""
    v = sorted(set(values), reverse=True)
    if len(v) != 5:
        return 0
    if v[0] - v[4] == 4:
        return v[0]
    if v == [14, 5, 4, 3, 2]:
        return 5
    return 0


def evaluate_five(cards: Sequence[Card]) -> HandValue:
    if len(cards) != 5:
        raise ValueError("exactly five cards required")
    values = sorted((c.value for c in cards), reverse=True)
    is_flush = len({c.suit for c in cards}) == 1
    high = _straight_high(values)

    if is_flush and high:
        return HandValue(ROYAL_FLUSH if high == 14 else STRAIGHT_FLUSH, (high,))

    counts: dict[int, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    # Groups sorted by (count desc, value desc).
    groups = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    shape = [cnt for _, cnt in groups]
    ordered = tuple(v for v, _ in groups)

    if shape[0] == 4:
        return HandValue(FOUR_OF_A_KIND, ordered)
    if shape[:2] == [3, 2]:
        return HandValue(FULL_HOUSE, ordered)
    if is_flush:
        return HandValue(FLUSH, tuple(values))
    if high:
        return HandValue(STRAIGHT, (high,))
    if shape[0] == 3:
        return HandValue(THREE_OF_A_KIND, ordered)
    if shape[:2] == [2, 2]:
        return HandValue(TWO_PAIR, ordered)
    if shape[0] == 2:
        return HandValue(ONE_PAIR, ordered)
    return HandValue(HIGH_CARD, tuple(values))


def evaluate(cards: Iterable[Card]) -> HandValue:
    """Best five-card value from 5, 6 or 7 cards."""
    cards = list(cards)
    if len(cards) < 5 or len(cards) > 7:
        raise ValueError("evaluate needs 5 to 7 cards")
    if len(set(cards)) != len(cards):
        raise ValueError("duplicate cards in hand")
    return max(evaluate_five(combo) for combo in combinations(cards, 5))


def best_five(cards: Iterable[Card]) -> list[Card]:
    cards = list(cards)
    return list(max(combinations(cards, 5), key=lambda combo: evaluate_five(list(combo))))


def compare(a: Iterable[Card], b: Iterable[Card]) -> int:
    """1 if ``a`` wins, -1 if ``b`` wins, 0 for a split."""
    va, vb = evaluate(a), evaluate(b)
    return (va > vb) - (va < vb)
