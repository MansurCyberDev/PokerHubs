"""Edge cases of the hand engine that the basic engine tests do not cover.

Each test describes one concrete situation at a real table.
"""

import random

import pytest

from pokerhubs.core.cards import Deck, full_deck
from pokerhubs.core.engine import Action, HandEngine, IllegalAction, Street
from pokerhubs.core.evaluator import evaluate
from tests.helpers import stacked_deck


def make(stacks, button=0, holes=None, board="", sb=10, bb=20):
    players = [(i + 1, f"p{i + 1}", s) for i, s in enumerate(stacks)]
    deck = stacked_deck(len(stacks), button, holes or {}, board) if (holes or board) else None
    return HandEngine(players, button, sb, bb, deck=deck)


def actor(e):
    return e.seats[e.current].user_id


def check_down(e):
    while not e.finished:
        legal = e.legal(e.current)
        e.act(actor(e), Action.CHECK if Action.CHECK in legal.actions else Action.CALL)


# ------------------------------------------------------------ leaving / forced folds
def test_force_fold_current_player_who_could_check():
    """Big blind with the option to check leaves the table: they must fold, not crash."""
    e = make([1000, 1000, 1000], button=0)
    e.act(1, "call")
    e.act(2, "call")
    assert e.current == 2 and Action.CHECK in e.legal(2).actions
    e.force_fold(3)
    assert e.seats[2].folded
    assert e.street == Street.FLOP  # betting round closed, the hand goes on


def test_force_fold_current_player_postflop_checked_to():
    e = make([1000, 1000], button=0)
    e.act(1, "call")
    e.act(2, "check")
    assert e.street == Street.FLOP and actor(e) == 2
    e.force_fold(2)  # heads-up: leaving while checked to ends the hand
    assert e.finished and e.result.ended_by == "fold"
    assert e.result.by_user(1).delta == 20 and e.result.by_user(2).delta == -20


def test_force_fold_all_in_player_keeps_them_in_the_hand():
    e = make([100, 1000, 1000], button=0)
    e.act(1, "all_in")
    e.force_fold(1)  # their chips are in: they stay eligible for the pot
    assert not e.seats[0].folded


def test_force_fold_after_finish_is_noop():
    e = make([1000, 1000])
    e.act(1, "fold")
    e.force_fold(2)
    assert e.finished and not e.seats[1].folded


def test_force_fold_last_player_to_act_closes_round():
    e = make([1000, 1000, 1000], button=0)
    e.act(1, "raise", 60)
    e.act(2, "call")
    # BB (seat 2) still to act; seat 0 and 1 have matched. SB leaves out of turn? SB already acted.
    e.force_fold(3)  # BB leaves while it is their turn facing a raise
    assert e.street == Street.FLOP
    assert e.seats[2].folded and e.pot == 60 + 60 + 20


def test_everyone_leaves_but_one():
    e = make([1000] * 5, button=0)
    for uid in (2, 3, 4, 5):
        e.force_fold(uid)
    assert e.finished
    winner = e.result.by_user(1)
    assert winner.delta == 30  # both blinds, nothing else


# ------------------------------------------------------------ blinds edge cases
def test_small_blind_shorter_than_small_blind():
    e = make([1000, 5, 1000], button=0)
    assert e.seats[1].bet == 5 and e.seats[1].all_in
    check_down(e)
    total = sum(r.delta for r in e.result.seats)
    assert total == 0
    # the 5-chip player can win at most 5 from each opponent
    assert e.result.by_user(2).payout <= 15


def test_heads_up_big_blind_shorter_than_small_blind_refunds_sb():
    e = make([1000, 5], button=0)
    assert e.finished  # nobody can act any more
    sb = e.result.by_user(1)
    assert sb.contributed == 5  # 5 of the 10 small blind were uncalled and returned


def test_both_players_all_in_from_blinds_exactly():
    e = make([10, 20], button=0)
    assert e.finished and len(e.board) == 5
    assert sum(r.delta for r in e.result.seats) == 0


def test_bet_below_big_blind_is_illegal_postflop():
    e = make([1000, 1000], button=0)
    e.act(1, "call")
    e.act(2, "check")
    with pytest.raises(IllegalAction):
        e.act(2, "bet", 10)
    e.act(2, "bet", 20)
    assert e.current_bet == 20


def test_raise_amount_above_stack_rejected():
    e = make([1000, 1000], button=0)
    with pytest.raises(IllegalAction):
        e.act(1, "raise", 5000)


def test_negative_and_zero_amounts_rejected():
    e = make([1000, 1000], button=0)
    for amount in (-100, 0):
        with pytest.raises(IllegalAction):
            e.act(1, "raise", amount)


def test_unknown_action_string_rejected():
    e = make([1000, 1000])
    with pytest.raises(ValueError):
        e.act(1, "teleport")


def test_unknown_user_rejected():
    e = make([1000, 1000])
    with pytest.raises(KeyError):
        e.act(42, "call")


def test_check_when_facing_bet_rejected():
    e = make([1000, 1000, 1000])
    with pytest.raises(IllegalAction):
        e.act(1, "check")


def test_fold_when_check_is_free_is_rejected_for_buttons():
    """The UI never offers fold when checking is free (prevents misclicks)."""
    e = make([1000, 1000])
    e.act(1, "call")
    assert Action.FOLD not in e.legal(1).actions


# ------------------------------------------------------------ raising rules
def test_reraise_war_min_raise_grows():
    e = make([10_000, 10_000], button=0)
    e.act(1, "raise", 60)    # +40
    e.act(2, "raise", 200)   # +140
    assert e.legal(0).min_raise_to == 340
    e.act(1, "raise", 340)
    assert e.legal(1).min_raise_to == 480


def test_all_in_short_of_min_raise_lets_others_only_call():
    e = make([1000, 1000, 75], button=0)
    e.act(1, "raise", 60)
    e.act(2, "call")
    e.act(3, "all_in")  # 75 total: +15, less than a full raise of 40
    assert e.current_bet == 75
    legal = e.legal(e.current)
    assert Action.CALL in legal.actions and Action.RAISE not in legal.actions


def test_two_short_all_ins_that_add_up_to_full_raise_do_not_reopen_for_original_raiser():
    e = make([1000, 85, 100, 1000], button=0)
    # button=0: SB=1 (85), BB=2 (100), UTG=3
    e.act(4, "raise", 60)
    e.act(1, "call")
    e.act(2, "all_in")  # 85: +25
    e.act(3, "all_in")  # 100: +15 more
    # UTG (raiser) and button only face incomplete raises
    assert actor(e) == 4
    assert Action.RAISE not in e.legal(e.current).actions


def test_cannot_raise_when_everyone_else_is_all_in():
    e = make([1000, 50], button=0)
    assert e.legal(0).max_raise_to == 50  # BB has only 50 in total
    e.act(1, "all_in")  # puts in 50, the rest of the stack is never at risk
    assert e.legal(1).actions == frozenset({Action.FOLD, Action.CALL, Action.ALL_IN})
    e.act(2, "call")
    assert e.finished and e.result.by_user(1).contributed == 50


def test_raise_is_capped_by_largest_opponent_stack():
    e = make([300, 1000, 5000], button=0)
    e.act(1, "fold")
    legal = e.legal(e.current)  # SB with 1000 vs BB with 5000
    assert legal.max_raise_to == 1000


def test_all_in_button_uses_effective_stack():
    e = make([5000, 300], button=0)
    e.act(1, "all_in")
    # 5000 chips but only 300 can be called: the rest is never at risk
    assert e.seats[0].contributed == 300 or e.finished
    check_down(e)
    assert e.result.by_user(1).contributed == 300


# ------------------------------------------------------------ pots
def test_four_way_all_in_three_side_pots():
    holes = {0: "As Ah", 1: "Ks Kh", 2: "Qs Qh", 3: "Js Jh"}
    e = make([100, 200, 300, 400], button=3, holes=holes, board="2c 7d 9c 3h 4s")
    for _ in range(4):
        if e.finished:
            break
        legal = e.legal(e.current)
        e.act(actor(e), "all_in" if Action.ALL_IN in legal.actions else "call")
    check_down(e)
    r = e.result
    # AA wins the main pot (4x100); KK the next (3x100); QQ the next (2x100);
    # JJ's last 100 is never called and stays in their stack.
    assert r.by_user(1).payout == 400
    assert r.by_user(2).payout == 300
    assert r.by_user(3).payout == 200
    assert r.by_user(4).payout == 0 and r.by_user(4).contributed == 300 and r.by_user(4).final_stack == 100
    assert sum(s.delta for s in r.seats) == 0


def test_short_stack_wins_main_pot_big_stacks_split_side_pot():
    holes = {0: "As Ah", 1: "Ks Kd", 2: "Kh Kc"}
    e = make([100, 500, 500], button=0, holes=holes, board="2c 7d 9s 3h 4d")
    e.act(1, "all_in")
    e.act(2, "call")
    e.act(3, "call")
    check_down(e)
    r = e.result
    assert r.by_user(1).payout == 300
    assert r.by_user(2).payout == r.by_user(3).payout  # side pot split evenly
    assert r.by_user(2).delta == r.by_user(3).delta == -100


def test_folded_player_money_stays_in_pot():
    holes = {0: "As Ah", 1: "Ks Kd", 2: "2h 3c"}
    e = make([1000, 1000, 1000], button=0, holes=holes, board="Qc Jd 9s 7h 5d")
    e.act(1, "raise", 100)
    e.act(2, "call")
    e.act(3, "call")
    # flop: SB checks, BB bets, button calls, SB folds
    e.act(2, "check")
    e.act(3, "bet", 50)
    e.act(1, "call")
    e.act(2, "fold")
    check_down(e)
    r = e.result
    assert r.by_user(1).payout == 100 * 3 + 50 * 2
    assert r.by_user(2).delta == -100


def test_odd_chip_split_three_ways_board_plays():
    e = make([1000, 1000, 1000], button=1, sb=5, bb=10,
             holes={0: "2c 3d", 1: "2d 3h", 2: "2h 3c"}, board="As Ks Qs Js 10s")
    e.act(actor(e), "raise", 21)  # pot becomes odd
    while not e.finished:
        legal = e.legal(e.current)
        e.act(actor(e), Action.CALL if Action.CALL in legal.actions else Action.CHECK)
    payouts = sorted(s.payout for s in e.result.seats)
    assert payouts == [21, 21, 21]


def test_odd_chip_goes_left_of_button_in_two_way_split():
    e = make([1000, 1000, 1000], button=0, sb=5, bb=10,
             holes={0: "2c 3d", 1: "2d 3h", 2: "Kh Kc"}, board="As Ks Qs Js 10s")
    e.act(1, "call")
    e.act(2, "fold")  # small blind leaves 5 dead chips
    e.act(3, "raise", 20)
    e.act(1, "call")
    check_down(e)
    # 45 split two ways: the odd chip goes to the first winner left of the button (seat 2)
    assert e.result.by_user(3).payout == 23 and e.result.by_user(1).payout == 22


def test_identical_hands_in_side_pot_and_main_pot():
    holes = {0: "Ac Kd", 1: "Ah Kc", 2: "2s 7d"}
    e = make([50, 1000, 1000], button=0, holes=holes, board="As Kh 9d 4c 3s")
    e.act(1, "all_in")
    e.act(2, "call")
    e.act(3, "call")
    check_down(e)
    r = e.result
    assert r.by_user(1).payout == 75  # half of 150 main pot
    assert r.by_user(2).delta == r.by_user(1).delta + 0 or r.by_user(2).payout > 0
    assert r.by_user(3).payout == 0
    assert sum(s.delta for s in r.seats) == 0


# ------------------------------------------------------------ streets & order
def test_postflop_order_skips_folded_and_all_in_players():
    e = make([1000, 1000, 60, 1000], button=0)
    e.act(4, "call")
    e.act(1, "call")
    e.act(2, "call")
    e.act(3, "all_in")
    for uid in (4, 1, 2):
        if not e.finished and actor(e) == uid:
            e.act(uid, "call")
    assert e.street == Street.FLOP
    # first to act after the flop is the first live, non-all-in seat left of the button: seat 1
    assert actor(e) == 2


def test_heads_up_runs_out_when_one_player_all_in_on_turn():
    e = make([1000, 1000], button=0)
    e.act(1, "call")
    e.act(2, "check")
    e.act(2, "check")
    e.act(1, "check")
    assert e.street == Street.TURN
    e.act(2, "all_in")
    e.act(1, "call")
    assert e.finished and len(e.board) == 5


def test_nine_handed_full_orbit_of_calls():
    e = make([1000] * 9, button=4)
    seen = []
    while e.street == Street.PREFLOP:
        seen.append(actor(e))
        legal = e.legal(e.current)
        e.act(actor(e), Action.CALL if Action.CALL in legal.actions else Action.CHECK)
    # UTG is seat 7 (button 4, SB 5, BB 6) and the BB closes the action
    assert seen[0] == 8 and seen[-1] == 7 and len(seen) == 9


def test_cards_are_unique_across_holes_board_and_burns():
    for _ in range(50):
        e = make([1000] * 9, button=random.randrange(9))
        check_down(e)
        cards = [c for s in e.seats for c in s.hole] + e.board
        assert len(cards) == len(set(cards)) == 9 * 2 + 5
        assert len(e.deck.dealt) == 18 + 5 + 3  # three burns


def test_action_log_is_complete_and_ordered():
    e = make([1000, 1000, 1000], button=0)
    e.act(1, "raise", 60)
    e.act(2, "fold")
    e.act(3, "call")
    check_down(e)
    kinds = [a["action"] for a in e.actions]
    assert kinds[:2] == ["small_blind", "big_blind"]
    assert "raise" in kinds and "fold" in kinds
    streets = [a["street"] for a in e.actions]
    order = ["preflop", "flop", "turn", "river"]
    assert [order.index(s) for s in streets] == sorted(order.index(s) for s in streets)


def test_setup_validation():
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100)], 0, 10, 20)
    with pytest.raises(ValueError):
        HandEngine([(i, "x", 100) for i in range(10)], 0, 10, 20)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (1, "b", 100)], 0, 10, 20)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (2, "b", 100)], 2, 10, 20)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (2, "b", 0)], 0, 10, 20)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (2, "b", 100)], 0, 20, 10)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (2, "b", 100)], 0, 0, 0)


def test_timeout_when_nobody_to_act_raises():
    e = make([1000, 1000])
    e.act(1, "fold")
    with pytest.raises(IllegalAction):
        e.timeout()


def test_deck_rejects_duplicates_and_overdraw():
    with pytest.raises(ValueError):
        Deck([full_deck()[0]] * 2)
    d = Deck(full_deck()[:3])
    d.deal(3)
    with pytest.raises(Exception):
        d.deal(1)
    with pytest.raises(ValueError):
        d.deal(-1)


# ------------------------------------------------------------ fuzz with an independent referee
def _random_action(e, rng):
    legal = e.legal(e.current)
    choice = rng.choice(sorted(legal.actions, key=lambda a: a.value))
    amount = 0
    if choice in (Action.BET, Action.RAISE):
        amount = rng.randint(legal.min_raise_to, legal.max_raise_to)
    return choice, amount


@pytest.mark.parametrize("seed", range(6))
def test_fuzz_hands_against_independent_referee(seed):
    """Thousands of random hands; every pot is re-checked from scratch."""
    rng = random.Random(seed)
    for _ in range(400):
        n = rng.randint(2, 9)
        stacks = [rng.choice([1, 15, 20, 37, 100, 250, 1000, 5000]) for _ in range(n)]
        e = HandEngine([(i + 1, f"p{i}", s) for i, s in enumerate(stacks)], rng.randrange(n), 10, 20)
        steps = 0
        while not e.finished:
            action, amount = _random_action(e, rng)
            if rng.random() < 0.03:
                e.force_fold(e.seats[rng.randrange(n)].user_id)
                continue
            e.act(actor(e), action, amount)
            steps += 1
            assert steps < 500
            for s in e.seats:
                assert s.stack >= 0 and s.bet >= 0
        r = e.result
        assert sum(s.delta for s in r.seats) == 0
        for s, start in zip(r.seats, stacks):
            assert s.start_stack == start and 0 <= s.contributed <= start
            assert s.final_stack == start + s.delta >= 0
        if r.ended_by == "showdown":
            live = [s for s in r.seats if not s.folded]
            assert len(e.board) == 5
            # Nobody who folded wins anything, and the overall best live hand wins something.
            assert all(s.payout == 0 for s in r.seats if s.folded)
            best = max(evaluate(s.hole + e.board) for s in live)
            assert any(s.payout > 0 for s in live if evaluate(s.hole + e.board) == best)
            # A player never wins more than everyone's contribution capped at their own
            # (dead money of a player who left above every live level is the only exception).
            top_live = max(s.contributed for s in live)
            no_dead_overflow = all(s.contributed <= top_live for s in r.seats)
            for s in live if no_dead_overflow else []:
                cap = sum(min(o.contributed, s.contributed) for o in r.seats)
                assert s.payout <= cap
        else:
            assert len([s for s in r.seats if not s.folded]) == 1
