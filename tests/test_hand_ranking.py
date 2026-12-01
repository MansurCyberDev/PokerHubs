"""Hand ranking: ties, kickers, tricky straights, and a cross-check against an
independently written 7-card evaluator on many random hands."""

import random
from collections import Counter
from itertools import combinations

import pytest

from pokerhubs.core.cards import Card, full_deck, parse_cards
from pokerhubs.core.evaluator import (
    FLUSH,
    FOUR_OF_A_KIND,
    FULL_HOUSE,
    HIGH_CARD,
    ONE_PAIR,
    ROYAL_FLUSH,
    STRAIGHT,
    STRAIGHT_FLUSH,
    THREE_OF_A_KIND,
    TWO_PAIR,
    best_five,
    compare,
    evaluate,
    evaluate_five,
)
from pokerhubs.core.pots import Pot, build_pots, distribute, split_amount


def ev(s):
    return evaluate(parse_cards(s))


def cmp(a, b, board):
    return compare(parse_cards(a + " " + board), parse_cards(b + " " + board))


# ------------------------------------------------------------ categories
@pytest.mark.parametrize("cards,category", [
    ("As Ks Qs Js 10s 2d 3c", ROYAL_FLUSH),
    ("9h 8h 7h 6h 5h Ac Ad", STRAIGHT_FLUSH),
    ("Ad 2d 3d 4d 5d Kc Ks", STRAIGHT_FLUSH),
    ("7c 7d 7h 7s 2c 2d 2h", FOUR_OF_A_KIND),
    ("Kc Kd Kh 2s 2c 9d 8h", FULL_HOUSE),
    ("Kc Kd Kh 2s 2c 2d 8h", FULL_HOUSE),
    ("2h 9h Jh Qh 4h 4c 4d", FLUSH),
    ("Ac 2d 3h 4s 5c Kd Kh", STRAIGHT),
    ("10c Jd Qh Ks Ac 2d 2h", STRAIGHT),
    ("5c 5d 5h Ks Qc 2d 9h", THREE_OF_A_KIND),
    ("5c 5d 9h 9s Qc Qd 2h", TWO_PAIR),
    ("5c 5d 9h 10s Qc 2d 3h", ONE_PAIR),
    ("2c 4d 6h 8s 10c Qd Kh", HIGH_CARD),
])
def test_category(cards, category):
    assert ev(cards).category == category


# ------------------------------------------------------------ ties & kickers
def test_wheel_loses_to_six_high_straight():
    assert ev("Ac 2d 3h 4s 5c") < ev("2d 3h 4s 5c 6d")


def test_wheel_straight_flush_loses_to_six_high_straight_flush():
    assert ev("Ad 2d 3d 4d 5d") < ev("2d 3d 4d 5d 6d")


def test_ace_cannot_wrap_around():
    assert ev("Qc Kd Ah 2s 3c 8d 9h").category == HIGH_CARD


def test_six_card_straight_uses_highest_five():
    assert ev("4c 5d 6h 7s 8c 9d 2h").kickers == (9,)


def test_three_pairs_best_two_plus_kicker():
    v = ev("Ac Ad Kc Kd Qc Qd 2h")
    assert v.category == TWO_PAIR and v.kickers == (14, 13, 12)


def test_two_trips_make_full_house_of_higher_trips():
    v = ev("9c 9d 9h 4c 4d 4h 2s")
    assert v.category == FULL_HOUSE and v.kickers == (9, 4)


def test_quads_kicker_counts():
    board = "7c 7d 7h 7s 2c"
    assert cmp("Ac 3d", "Kc Qd", board) == 1
    assert cmp("3c 4d", "5c 6d", board) == -1  # 6 kicker beats 4


def test_board_plays_is_a_split():
    assert cmp("2c 3d", "2h 3s", "As Ks Qd Jc 9h") == 0


def test_kicker_decides_pair():
    assert cmp("Ac 9d", "Ah 8s", "As 4c 6d Jh 2c") == 1


def test_counterfeited_two_pair():
    # both players hold a smaller pair, the board pairs twice higher: best two pair + kicker
    assert cmp("3c 3d", "2c 2d", "Ks Kd Qs Qd 9h") == 0


def test_flush_compares_all_five_cards():
    board = "Ah 9h 6h 2h 3c"
    assert cmp("Kh 4d", "Qh Jd", board) == 1
    assert cmp("5h 4d", "4h Jd", board) == 1


def test_flush_on_board_split_unless_higher_card():
    board = "Ah Kh 9h 6h 3h"
    assert cmp("2c 4d", "5c 7d", board) == 0
    assert cmp("Qh 2c", "5c 7d", board) == 1


def test_full_house_trips_first_then_pair():
    assert cmp("Kc Kd", "Qc Qd", "Ks Qs 2h 2c 7d") == 1
    assert cmp("Kc 2d", "7c 7s", "2h 2c Ks 7d 4c") == -1  # 777-22 beats 222-KK


def test_best_five_returns_exactly_five_and_matches_value():
    cards = parse_cards("As Ks Qs Js 10s 2d 3c")
    five = best_five(cards)
    assert len(five) == 5 and evaluate_five(five) == evaluate(cards)


def test_evaluate_rejects_bad_input():
    with pytest.raises(ValueError):
        evaluate(parse_cards("As Ks Qs Js"))
    with pytest.raises(ValueError):
        evaluate(parse_cards("As Ks Qs Js 10s 9s 8s 7s"))
    with pytest.raises(ValueError):
        evaluate(parse_cards("As As Qs Js 10s"))
    with pytest.raises(ValueError):
        evaluate_five(parse_cards("As Ks Qs Js"))


def test_card_parsing_roundtrip_and_errors():
    for c in full_deck():
        assert Card.from_code(c.code) == c
    assert parse_cards("AhKdTs") == parse_cards("Ah Kd 10s") == parse_cards("Ah,Kd,10s")
    assert parse_cards("10h10d") == [Card("10", "♥"), Card("10", "♦")]
    for bad in ("1h", "Ax", "Zz"):
        with pytest.raises((ValueError, KeyError)):
            Card.from_code(bad)


# ------------------------------------------------------------ reference evaluator
def reference(cards):
    """Independent 7-card evaluator written without the production code's approach."""
    vals = sorted((c.value for c in cards), reverse=True)
    by_suit = Counter(c.suit for c in cards)
    suit, n = by_suit.most_common(1)[0]

    def straight_high(values):
        s = set(values)
        if 14 in s:
            s.add(1)
        for top in range(14, 4, -1):
            if all(v in s for v in range(top - 4, top + 1)):
                return top
        return 0

    if n >= 5:
        suited = sorted((c.value for c in cards if c.suit == suit), reverse=True)
        sf = straight_high(suited)
        if sf:
            return (ROYAL_FLUSH if sf == 14 else STRAIGHT_FLUSH, (sf,))
    counts = Counter(vals)
    quads = [v for v, k in counts.items() if k == 4]
    trips = sorted((v for v, k in counts.items() if k == 3), reverse=True)
    pairs = sorted((v for v, k in counts.items() if k == 2), reverse=True)
    if quads:
        q = quads[0]
        return (FOUR_OF_A_KIND, (q, max(v for v in vals if v != q)))
    if trips and (len(trips) > 1 or pairs):
        t = trips[0]
        p = max(trips[1:] + pairs)
        return (FULL_HOUSE, (t, p))
    if n >= 5:
        return (FLUSH, tuple(sorted((c.value for c in cards if c.suit == suit), reverse=True)[:5]))
    st = straight_high(vals)
    if st:
        return (STRAIGHT, (st,))
    if trips:
        t = trips[0]
        return (THREE_OF_A_KIND, (t, *[v for v in vals if v != t][:2]))
    if len(pairs) >= 2:
        a, b = pairs[:2]
        return (TWO_PAIR, (a, b, max(v for v in vals if v not in (a, b))))
    if pairs:
        p = pairs[0]
        return (ONE_PAIR, (p, *[v for v in vals if v != p][:3]))
    return (HIGH_CARD, tuple(vals[:5]))


def test_matches_reference_on_random_seven_card_hands():
    rng = random.Random(2026)
    deck = full_deck()
    for _ in range(4000):
        cards = rng.sample(deck, 7)
        v = evaluate(cards)
        assert (v.category, v.kickers) == reference(cards), cards


def test_ordering_matches_reference_on_random_showdowns():
    rng = random.Random(7)
    deck = full_deck()
    for _ in range(1500):
        cards = rng.sample(deck, 9)
        board, a, b = cards[:5], cards[5:7], cards[7:]
        ours = compare(a + board, b + board)
        ra, rb = reference(a + board), reference(b + board)
        assert ours == (ra > rb) - (ra < rb)


def test_category_frequencies_over_all_five_card_hands_sample():
    """Exact counts for all 2,598,960 five-card hands would take too long; check
    a deterministic slice keeps categories in the right order of rarity."""
    rng = random.Random(1)
    deck = full_deck()
    counts = Counter(evaluate_five(rng.sample(deck, 5)).category for _ in range(30000))
    assert counts[HIGH_CARD] > counts[ONE_PAIR] * 0.9 > 0
    assert counts[ONE_PAIR] > counts[TWO_PAIR] > counts[THREE_OF_A_KIND]
    assert counts[THREE_OF_A_KIND] > counts[FULL_HOUSE]


def test_every_category_reachable_and_names_exist():
    from pokerhubs.i18n import t
    examples = ["2c 4d 6h 8s 10c", "2c 2d 6h 8s 10c", "2c 2d 6h 6s 10c", "2c 2d 2h 8s 10c", "2c 3d 4h 5s 6c",
                "2c 4c 6c 8c 10c", "2c 2d 2h 8s 8c", "2c 2d 2h 2s 10c", "2c 3c 4c 5c 6c", "10c Jc Qc Kc Ac"]
    for cat, ex in enumerate(examples):
        v = evaluate_five(parse_cards(ex))
        assert v.category == cat
        for lang in ("ru", "en"):
            assert t(lang, v.name_key) != v.name_key


# ------------------------------------------------------------ pots
def test_build_pots_three_levels_with_folded_dead_money():
    pots = build_pots({0: 100, 1: 300, 2: 300, 3: 50}, folded={3})
    assert [(p.amount, p.eligible) for p in pots] == [(350, [0, 1, 2]), (400, [1, 2])]
    assert sum(p.amount for p in pots) == 750


def test_build_pots_merges_levels_with_same_players():
    pots = build_pots({0: 100, 1: 200, 2: 200}, folded={0})
    assert len(pots) == 1 and pots[0].amount == 500 and pots[0].eligible == [1, 2]


def test_build_pots_dead_money_above_all_live_levels():
    pots = build_pots({0: 500, 1: 100, 2: 100}, folded={0})
    assert sum(p.amount for p in pots) == 700 and pots[-1].eligible == [1, 2]


def test_split_amount_distributes_every_chip():
    for amount in range(0, 50):
        for n in range(1, 7):
            out = split_amount(amount, list(range(n)))
            assert sum(out.values()) == amount
            assert max(out.values()) - min(out.values()) <= 1
            assert out[0] == max(out.values())
    with pytest.raises(ValueError):
        split_amount(10, [])


def test_distribute_per_pot_winners():
    pots = [Pot(300, [0, 1, 2]), Pot(200, [1, 2])]
    rank = {0: 3, 1: 2, 2: 2}
    payouts, details = distribute(pots, rank.__getitem__, lambda seats: sorted(seats))
    assert payouts == {0: 300, 1: 100, 2: 100}
    assert details[1]["winners"] == [1, 2]


def test_pots_conserve_chips_random():
    rng = random.Random(3)
    for _ in range(2000):
        n = rng.randint(2, 9)
        contrib = {i: rng.choice([0, 10, 20, 50, 100, 250]) for i in range(n)}
        folded = {i for i in range(n) if rng.random() < 0.3}
        if all(i in folded or contrib[i] == 0 for i in range(n)):
            continue
        pots = build_pots(contrib, folded)
        assert sum(p.amount for p in pots) == sum(contrib.values())
        for p in pots:
            assert not set(p.eligible) & folded


def test_all_two_card_combinations_have_distinct_identity():
    hands = list(combinations(full_deck(), 2))
    assert len(hands) == 1326 and len(set(hands)) == 1326
