"""Tests for offline replay / counterfactual policy evaluation.

Replay exists so the learning loop can be EVALUATED, not merely run. The two
properties worth pinning are (a) a replay never mutates the live policy and
(b) the same log under two learning rates produces different endpoints — if
either breaks, "measure before you change" becomes a lie.
"""

from __future__ import annotations

import pytest

from core.learning.rl_weight_optimizer import FeedbackRecord, RLWeightOptimizer

INIT = {
    "relevance": 0.40,
    "recency": 0.20,
    "frequency": 0.15,
    "explicit_feedback": 0.15,
    "trust_score": 0.10,
}


def _opt(**kw):
    return RLWeightOptimizer(dict(INIT), seed=0, **kw)


def _log(n: int, *, balanced: bool = True) -> list[FeedbackRecord]:
    out = []
    for i in range(n):
        pos = (i % 2 == 1) if balanced else True
        out.append(FeedbackRecord(
            user_id="u1",
            task_id=f"t{i}",
            retrieved_memories=[{"source": "knowledge", "id": f"k{i}",
                                 "relevance": 0.8}],
            user_feedback="positive" if pos else "negative",
        ))
    return out


def test_replay_does_not_touch_live_policy():
    """The whole point of replaying on a throwaway instance.

    _update_weights calls snapshot_policy() and advances the LR/exploration
    schedule; doing that on ``self`` would corrupt the live trajectory while
    claiming to only measure it.
    """
    opt = _opt()
    before = opt.get_current_weights()
    opt.replay(_log(30))
    assert opt.get_current_weights() == before


def test_replay_reflects_all_feedback_including_partial_flush():
    """25 records with flush_size=10 must still apply the last 5.

    A partial final batch is easy to drop: the loop only flushes on multiples
    of flush_size, so without an explicit trailing flush the reported weights
    describe 20 of 25 records.
    """
    opt = _opt()
    r = opt.replay(_log(25), flush_size=10)
    assert r["n_feedback"] == 25
    assert r["final"] != r["initial"], "feedback had no effect at all"
    assert r["trajectory"], "no trajectory captured"


def test_replay_is_deterministic():
    opt = _opt()
    a = opt.replay(_log(20))
    b = opt.replay(_log(20))
    assert a["final"] == b["final"]


def test_different_learning_rates_give_different_endpoints():
    """The counterfactual the API exists for.

    If two learning rates converged to the same point on a fixed log, tuning
    would be unobservable and compare_replays() would be useless.
    """
    opt = _opt()
    log = _log(40)
    slow = opt.replay(log, learning_rate=0.005)
    fast = opt.replay(log, learning_rate=0.200)
    assert slow["final"] != fast["final"]


def test_compare_replays_returns_one_result_per_config():
    opt = _opt()
    out = opt.compare_replays(_log(20), [
        {"learning_rate": 0.01},
        {"learning_rate": 0.05},
        {"learning_rate": 0.10},
    ])
    assert len(out) == 3
    assert [r["learning_rate"] for r in out] == [0.01, 0.05, 0.10]


def test_replay_weights_stay_inside_declared_ranges():
    """Replay must not produce a policy the loader would reject.

    load_weights_for_user clamps out-of-range values; if replay could emit
    them, evaluating it would test a policy that can never be deployed.
    """
    opt = _opt()
    r = opt.replay(_log(60, balanced=False), learning_rate=0.15)
    for key, spec in opt._WEIGHT_SPEC.items():
        lo, hi = spec["range"]
        assert lo - 1e-6 <= r["final"][key] <= hi + 1e-6, f"{key}={r['final'][key]}"


def test_empty_log_is_handled():
    opt = _opt()
    r = opt.replay([])
    assert r["n_feedback"] == 0
    assert r["final"] == pytest.approx(r["initial"], abs=1e-9)
