"""A turn that ended on two reasoning caps in a row must not silently halt an
active goal: before the reasoning-cap retry existed the same turn ended as
"complete" and the goal continued."""

import inspect

from sessions import manager


def test_goal_continuation_accepts_reasoning_cap():
    src = inspect.getsource(manager)
    i = src.index('if session.termination_reason not in ("complete", "round_ceiling", "budget_exhausted"')
    assert '"reasoning_cap"' in src[i : i + 140]
