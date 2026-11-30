import pytest

from pokerhubs.core.engine import Action, HandEngine, IllegalAction, Street
from tests.helpers import stacked_deck


def make(stacks, button=0, holes=None, board="", sb=10, bb=20):
    players = [(i + 1, f"p{i + 1}", s) for i, s in enumerate(stacks)]
    deck = stacked_deck(len(stacks), button, holes or {}, board) if (holes or board) else None
    return HandEngine(players, button, sb, bb, deck=deck)


def uid(e, i):
    return e.seats[i].user_id


def test_heads_up_button_posts_sb_and_acts_first():
    e = make([1000, 1000], button=0)
    assert e.seats[0].bet == 10 and e.seats[1].bet == 20
    assert e.current == 0
    e.act(1, "call")
    assert e.current == 1  # BB option
    assert Action.RAISE in e.legal(1).actions
    e.act(2, "check")
    assert e.street == Street.FLOP
    assert e.current == 1  # non-button acts first after the flop


def test_three_handed_order():
    e = make([1000, 1000, 1000], button=0)
    assert (e.sb_index, e.bb_index) == (1, 2)
    assert e.current == 0  # UTG = button in 3-handed
    e.act(1, "call")
    e.act(2, "call")
    e.act(3, "check")
    assert e.street == Street.FLOP and e.current == 1


def test_six_handed_utg_and_button_rotation_positions():
    e = make([500] * 6, button=3)
    assert (e.sb_index, e.bb_index, e.current) == (4, 5, 0)


def test_min_raise_enforced_and_reraise_size_tracks_last_raise():
    e = make([1000, 1000, 1000], button=0)
    with pytest.raises(IllegalAction):
        e.act(1, "raise", 30)  # min raise-to is 40
    e.act(1, "raise", 60)  # raise of 40
    legal = e.legal(1)
    assert legal.min_raise_to == 100  # 60 + 40
    with pytest.raises(IllegalAction):
        e.act(2, "raise", 90)
    e.act(2, "raise", 100)
    assert e.legal(2).min_raise_to == 140


def test_not_your_turn_and_unknown_actions_rejected():
    e = make([1000, 1000, 1000])
    with pytest.raises(IllegalAction):
        e.act(2, "call")
    with pytest.raises(IllegalAction):
        e.act(1, "check")  # facing the big blind


def test_incomplete_all_in_does_not_reopen_betting():
    # Seat0 (UTG/button 3-handed) opens to 100, seat1 calls, seat2 (BB) shoves 130:
    # raise of 30 < 80, so seat0 and seat1 may only call or fold.
    e = make([1000, 1000, 130], button=0)
    e.act(1, "raise", 100)
    e.act(2, "call")
    e.act(3, "all_in")
    assert e.current == 0
    legal = e.legal(0)
    assert Action.RAISE not in legal.actions and Action.CALL in legal.actions
    assert legal.to_call == 30


def test_full_all_in_raise_reopens():
    e = make([1000, 1000, 400], button=0)
    e.act(1, "raise", 100)
    e.act(2, "call")
    e.act(3, "all_in")  # raise to 400, increment 300 >= 80
    assert Action.RAISE in e.legal(0).actions


def test_split_pot_tie_returns_each_stake_regression():
    # Regression for audit P0-3: on a chop both balances must be unchanged.
    e = make([500, 500], button=0, holes={0: "2c 3d", 1: "4c 5d"}, board="Ah Kh Qh Jh Th")
    e.act(1, "all_in")
    e.act(2, "call")
    r = e.result
    assert r.ended_by == "showdown"
    assert [s.delta for s in r.seats] == [0, 0]
    assert [s.final_stack for s in r.seats] == [500, 500]


def test_side_pots_partial_win():
    # Seat order: button=0 -> seat1 SB, seat2 BB, seat0 acts first.
    holes = {0: "Ac Ad", 1: "Kc Kd", 2: "Qc Qd"}
    e = make([100, 500, 500], button=0, holes=holes, board="2s 7h 9d 3c 4s")
    e.act(1, "all_in")  # 100
    e.act(2, "raise", 500)  # all-in 500
    e.act(3, "call")  # all-in 500
    r = e.result
    by = {s.user_id: s for s in r.seats}
    assert by[1].payout == 300 and by[1].delta == 200  # main pot only
    assert by[2].payout == 800 and by[2].delta == 300  # side pot
    assert by[3].delta == -500
    assert sum(s.delta for s in r.seats) == 0


def test_odd_chip_goes_to_first_winner_left_of_button():
    holes = {0: "7c 8d", 1: "2c 3d", 2: "2d 3c"}
    e = make([1000, 1000, 1000], button=0, holes=holes, board="Ah Kh Qh Jh Th", sb=5, bb=10)
    e.act(1, "raise", 25)
    e.act(2, "call")
    e.act(3, "call")  # pot 75
    e.act(2, "bet", 20)
    e.act(3, "call")
    e.act(1, "fold")  # pot 115, split between seats 1 and 2 (both play the board)
    while not e.finished:
        e.timeout()
    by = {s.user_id: s for s in e.result.seats}
    assert by[2].payout == 58 and by[3].payout == 57  # seat1 is first left of the button
    assert (by[1].delta, by[2].delta, by[3].delta) == (-25, 13, 12)


def test_three_way_split():
    holes = {0: "2c 3d", 1: "2d 3c", 2: "2h 3s"}
    e = make([101, 101, 101], button=0, holes=holes, board="Ah Kh Qh Jh Th", sb=1, bb=2)
    e.act(1, "all_in")
    e.act(2, "call")
    e.act(3, "call")
    assert [s.delta for s in e.result.seats] == [0, 0, 0]


def test_uncalled_bet_returned_on_fold():
    e = make([1000, 1000], button=0)
    e.act(1, "raise", 300)
    e.act(2, "fold")
    r = e.result
    assert r.ended_by == "fold"
    by = {s.user_id: s for s in r.seats}
    assert by[1].delta == 20 and by[2].delta == -20
    assert any(a["action"] == "uncalled_return" and a["amount"] == 280 for a in r.actions)


def test_raise_is_capped_by_effective_stack():
    e = make([1000, 300], button=0)
    legal = e.legal(0)
    assert legal.max_raise_to == 300
    e.act(1, "all_in")
    assert e.seats[0].stack == 700  # only 300 committed
    assert not e.seats[0].all_in


def test_short_big_blind_all_in():
    e = make([1000, 15], button=0)  # BB has 15 < 20
    assert e.seats[1].all_in and e.seats[1].bet == 15
    e.act(1, "call")
    assert e.finished  # board runs out
    assert sum(s.delta for s in e.result.seats) == 0
    assert e.result.seats[0].contributed == 15  # uncalled excess returned


def test_both_blinds_all_in_runs_out():
    e = make([5, 8], button=0)
    assert e.finished and len(e.result.board) == 5


def test_timeout_checks_when_free_and_folds_when_facing_bet():
    e = make([1000, 1000], button=0)
    assert e.timeout() == Action.FOLD
    e2 = make([1000, 1000], button=0)
    e2.act(1, "call")
    assert e2.timeout() == Action.CHECK


def test_force_fold_out_of_turn_keeps_current_actor():
    e = make([1000, 1000, 1000, 1000], button=0)
    # seat3 (UTG) is to act; seat1 leaves the table.
    assert e.current == 3
    e.force_fold(2)
    assert e.current == 3 and e.seats[1].folded
    e.act(4, "call")
    assert e.current == 0


def test_force_fold_to_one_player_ends_hand():
    e = make([1000, 1000], button=0)
    e.force_fold(2)
    assert e.finished and e.result.by_user(1).delta == 20


def test_all_in_preflop_runs_board():
    e = make([1000, 1000], button=0)
    e.act(1, "all_in")
    e.act(2, "call")
    assert e.finished and len(e.result.board) == 5
    assert sum(s.delta for s in e.result.seats) == 0


def test_check_down_to_showdown_and_board_size():
    e = make([1000, 1000, 1000], button=1)
    while not e.finished:
        legal = e.legal(e.current)
        e.act(uid(e, e.current), "check" if Action.CHECK in legal.actions else "call")
    assert len(e.result.board) == 5 and e.result.ended_by == "showdown"


def test_illegal_after_finish_and_bad_setup():
    e = make([1000, 1000])
    e.act(1, "fold")
    with pytest.raises(IllegalAction):
        e.act(2, "check")
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100)], 0, 1, 2)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (2, "b", 0)], 0, 1, 2)
    with pytest.raises(ValueError):
        HandEngine([(1, "a", 100), (1, "b", 100)], 0, 1, 2)
