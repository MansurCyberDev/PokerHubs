"""Main pot / side pot construction and pot distribution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Dict, List, Mapping, Sequence, Set


@dataclass
class Pot:
    amount: int
    eligible: List[int] = field(default_factory=list)  # seat indices, button order irrelevant


def build_pots(contributions: Mapping[int, int], folded: Set[int]) -> List[Pot]:
    """Split total contributions into a main pot and side pots.

    ``contributions`` maps seat index -> chips put in this hand (uncalled bets
    already returned). Folded players' chips stay in the pots, but folded
    players are never eligible.
    """
    live_levels = sorted({c for i, c in contributions.items() if i not in folded and c > 0})
    pots: List[Pot] = []
    prev = 0
    for level in live_levels:
        amount = sum(max(0, min(c, level) - prev) for c in contributions.values())
        eligible = sorted(i for i, c in contributions.items() if i not in folded and c >= level)
        if amount > 0:
            if pots and pots[-1].eligible == eligible:
                pots[-1].amount += amount
            else:
                pots.append(Pot(amount, eligible))
        prev = level
    # Dead money above the highest live level (only possible from folded players
    # in unusual sequences) belongs to the last pot.
    leftover = sum(max(0, c - prev) for c in contributions.values())
    if leftover:
        if pots:
            pots[-1].amount += leftover
        else:  # everyone folded – caller handles fold wins before this
            pots.append(Pot(leftover, []))
    return pots


def split_amount(amount: int, winners_in_order: Sequence[int]) -> Dict[int, int]:
    """Split ``amount`` evenly; odd chips go one by one starting from the first
    winner (callers pass winners ordered clockwise from the button)."""
    if not winners_in_order:
        raise ValueError("no winners")
    share, rem = divmod(amount, len(winners_in_order))
    out = {w: share for w in winners_in_order}
    for w in winners_in_order[:rem]:
        out[w] += 1
    return out


def distribute(
    pots: Sequence[Pot],
    rank_of: Callable[[int], object],
    order_from_button: Callable[[Sequence[int]], List[int]],
) -> tuple[Dict[int, int], List[dict]]:
    """Award every pot to its best eligible hand(s).

    Returns (payouts by seat, per-pot details for history/rendering).
    """
    payouts: Dict[int, int] = {}
    details: List[dict] = []
    for pot in pots:
        if not pot.eligible:
            continue
        best = max(rank_of(i) for i in pot.eligible)  # type: ignore[type-var]
        winners = order_from_button([i for i in pot.eligible if rank_of(i) == best])
        shares = split_amount(pot.amount, winners)
        for seat, chips in shares.items():
            payouts[seat] = payouts.get(seat, 0) + chips
        details.append({"amount": pot.amount, "eligible": list(pot.eligible), "winners": winners, "shares": shares})
    return payouts, details
