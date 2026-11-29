import pytest

from pokerhubs.core.cards import Card, Deck, DeckExhausted, full_deck, parse_cards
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

C = parse_cards


@pytest.mark.parametrize(
    "cards,category",
    [
        ("Ah Kh Qh Jh Th 2c 3d", ROYAL_FLUSH),
        ("9s 8s 7s 6s 5s Ah Ad", STRAIGHT_FLUSH),
        ("As 2s 3s 4s 5s Kd Kc", STRAIGHT_FLUSH),  # steel wheel
        ("Qc Qd Qh Qs 2d 3c 4h", FOUR_OF_A_KIND),
        ("Kc Kd Kh 2s 2d 9c 8h", FULL_HOUSE),
        ("Ac 9c 7c 4c 2c Kd Qh", FLUSH),
        ("Ts 9d 8c 7h 6s 2d 2c", STRAIGHT),
        ("Ad 2c 3h 4s 5d Kc 9h", STRAIGHT),  # wheel
        ("Ah Kd Qc Js Th 2d 3c", STRAIGHT),  # broadway
        ("7c 7d 7h Ks 2d 9c 4h", THREE_OF_A_KIND),
        ("Jc Jd 4h 4s Ad 9c 2h", TWO_PAIR),
        ("Tc Td 4h 8s Ad 9c 2h", ONE_PAIR),
        ("Ac Jd 4h 8s 3d 9c 2h", HIGH_CARD),
    ],
)
def test_all_ten_categories(cards, category):
    assert evaluate(C(cards)).category == category


def test_wheel_is_lowest_straight():
    wheel = C("Ad 2c 3h 4s 5d Kc 9h")
    six_high = C("2d 3c 4h 5s 6d Kc 9h")
    assert compare(six_high, wheel) == 1
    assert evaluate(wheel).kickers == (5,)


def test_wheel_does_not_hide_higher_straight():
    # A-2-3-4-5-6: the six-high straight must be chosen.
    assert evaluate(C("Ad 2c 3h 4s 5d 6c Kh")).kickers == (6,)


@pytest.mark.parametrize(
    "a,b,expected",
    [
        ("Ah Ad Kc 7s 3d 2c 9h", "As Ac Qc 7d 3h 2d 9s", 1),  # pair kicker
        ("Ah Ad Kc Ks 3d 2c 9h", "As Ac Kd Kh 4h 2d 9s", 0),  # two pair, same 5th card (9)
        ("Ah Ad Kc Ks Qd 2c 3h", "As Ac Kd Kh Jh 2d 3s", 1),  # two pair kicker
        ("7h 7d 7c Ks Qd 2c 3h", "7s 7c 7d Kd Jh 2d 3s", 1),  # trips kicker
        ("Ah 9h 7h 4h 2h Kd 3c", "Ad 9d 7d 4d 3d Kh 2c", -1),  # flush decided on 5th card
        ("Kc Kd Kh 2s 2d 9c 8h", "Qc Qd Qh As Ad 9c 8h", 1),  # full house trips first
        ("Qc Qd Qh Qs Ad 3c 4h", "Qc Qd Qh Qs Kd 3c 4h", 1),  # quad kicker
        ("2c 3d 4h 5s 6d", "2d 3c 4s 5h 6c", 0),  # identical straights split
    ],
)
def test_comparisons_and_kickers(a, b, expected):
    assert compare(C(a), C(b)) == expected


def test_board_plays_split():
    board = C("Ah Kh Qh Jh Th")
    assert compare(board + C("2c 3d"), board + C("4c 5d")) == 0


def test_best_five_returns_five_cards():
    five = best_five(C("Ah Kh Qh Jh Th 2c 3d"))
    assert len(five) == 5 and evaluate_five(five).category == ROYAL_FLUSH


def test_evaluate_rejects_bad_input():
    with pytest.raises(ValueError):
        evaluate(C("Ah Kh Qh Jh"))
    with pytest.raises(ValueError):
        evaluate(C("Ah Ah Qh Jh Th"))


def test_deck_unique_and_exhaustion():
    deck = Deck()
    cards = deck.deal(52)
    assert len(set(cards)) == 52 and len(deck) == 0
    with pytest.raises(DeckExhausted):
        deck.deal(1)


def test_deck_rejects_duplicates():
    with pytest.raises(ValueError):
        Deck([Card("A", "♠"), Card("A", "♠")])


def test_card_codes_roundtrip():
    for card in full_deck():
        assert Card.from_code(card.code) == card
    assert parse_cards("AhKdTs") == [Card("A", "♥"), Card("K", "♦"), Card("10", "♠")]
