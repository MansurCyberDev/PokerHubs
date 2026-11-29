"""Test helpers: stacked decks for deterministic hands."""

from typing import Dict, List

from pokerhubs.core.cards import Card, Deck, full_deck, parse_cards


def stacked_deck(n_players: int, button: int, holes: Dict[int, str], board: str = "") -> Deck:
    """Build a deck so that seat ``i`` receives ``holes[i]`` and the board is ``board``.

    Deal order matches HandEngine: two rounds clockwise from button+1, then
    burn, flop (3), burn, turn, burn, river. Unspecified cards are filled from
    the remaining deck in a fixed order.
    """
    wanted: Dict[int, List[Card]] = {i: parse_cards(h) for i, h in holes.items()}
    board_cards = parse_cards(board) if board else []
    used = {c for cs in wanted.values() for c in cs} | set(board_cards)
    if len(used) != sum(len(v) for v in wanted.values()) + len(board_cards):
        raise ValueError("duplicate card in stacked deck")
    filler = [c for c in full_deck() if c not in used]

    def take() -> Card:
        return filler.pop(0)

    order = [(button + 1 + k) % n_players for k in range(n_players)]
    seq: List[Card] = []
    for rnd in range(2):
        for i in order:
            hole = wanted.get(i)
            seq.append(hole[rnd] if hole else take())
    board_iter = iter(board_cards)

    def next_board() -> Card:
        return next(board_iter, None) or take()

    seq.append(take())  # burn
    seq.extend(next_board() for _ in range(3))
    seq.append(take())
    seq.append(next_board())
    seq.append(take())
    seq.append(next_board())
    seq.extend(filler)
    return Deck(seq)
