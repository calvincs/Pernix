"""2026-12-08: the hop home after a failed finalize was marked as an expected race.

It is not a race: the turn's own task takes it. Marked as expected, a state
with no edge home would have been skipped with a debug line, leaving the
session busy with nothing logged or counted. The hop is now a plain one.
"""

import inspect
import re

from sessions import manager


def test_the_finalize_failure_hop_is_not_marked_as_an_expected_race():
    src = inspect.getsource(manager.SessionManager._run_agent_safe)
    block = src[src.index("Turn finalization failed") :]
    hop = re.search(r"_go\(session, sv2\.SessionStateV2\.IDLE_READY, reason(.*?)\)", block, re.S)
    assert hop is not None
    assert "expect_reject" not in hop.group(1)
