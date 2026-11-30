"""Monte-Carlo checks of the engine: >= 10 000 hands per scenario."""

import random
from collections import Counter

from pokerhubs.core.engine import Action, HandEngine

N_HANDS = 10_000


def _random_action(engine: HandEngine, rng: random.Random):
    i = engine.current
    legal = engine.legal(i)
    acts = list(legal.actions)
    choice = rng.choice(acts)
    uid = engine.seats[i].user_id
    if choice in (Action.BET, Action.RAISE):
        amount = rng.randint(legal.min_raise_to, legal.max_raise_to)
        engine.act(uid, choice, amount)
    else:
        engine.act(uid, choice)


def test_random_play_invariants():
    rng = random.Random(1234)
    totals = Counter()
    for h in range(N_HANDS):
        n = rng.randint(2, 9)
        stacks = [rng.randint(1, 3000) for _ in range(n)]
        players = [(k + 1, f"p{k}", s) for k, s in enumerate(stacks)]
        e = HandEngine(players, rng.randrange(n), 10, 20)
        steps = 0
        while not e.finished:
            _random_action(e, rng)
            steps += 1
            assert steps < 500, "hand did not terminate"
        r = e.result
        all_cards = [c for s in r.seats for c in s.hole] + r.board
        assert len(all_cards) == len(set(all_cards)), "duplicate card dealt"
        assert sum(s.delta for s in r.seats) == 0, "chips not conserved"
        assert sum(p["amount"] for p in r.pots) == sum(s.contributed for s in r.seats)
        for s in r.seats:
            assert s.final_stack >= 0
            assert s.final_stack == s.start_stack + s.delta
            assert s.contributed <= s.start_stack
        if r.ended_by == "showdown":
            assert len(r.board) == 5
        totals[r.ended_by] += 1
    assert totals["showdown"] > 1000 and totals["fold"] > 1000


def test_no_positional_or_player_advantage_in_check_down():
    """With identical passive play, every player wins about 1/4 of pots."""
    shares = Counter()
    for h in range(N_HANDS):
        players = [(uid, f"p{uid}", 1000) for uid in (1, 2, 3, 4)]
        e = HandEngine(players, h % 4, 10, 20)
        while not e.finished:
            legal = e.legal(e.current)
            e.act(e.seats[e.current].user_id, Action.CHECK if Action.CHECK in legal.actions else Action.CALL)
        pot = sum(s.payout for s in e.result.seats)
        for s in e.result.seats:
            shares[s.user_id] += s.payout / pot
    for uid in (1, 2, 3, 4):
        assert 0.23 < shares[uid] / N_HANDS < 0.27, shares


def test_card_distribution_is_uniform():
    counts = Counter()
    for h in range(N_HANDS):
        e = HandEngine([(1, "a", 100), (2, "b", 100)], 0, 1, 2)
        counts[e.seats[0].hole[0]] += 1
    expected = N_HANDS / 52
    chi2 = sum((counts[c] - expected) ** 2 / expected for c in counts)
    assert len(counts) == 52
    # 51 degrees of freedom: p=0.001 critical value is ~87.
    assert chi2 < 87, chi2
