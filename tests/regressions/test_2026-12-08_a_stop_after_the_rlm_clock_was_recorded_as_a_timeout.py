"""2026-12-08: a user's Stop after the run clock ran out was filed as a timeout.

A root call that failed once the run clock had expired is recorded as
`timeout`. That branch did not look at the cancel flag, so a run the user
stopped while its root call was still queued past the clock was recorded
as ended by the clock. A cancel wins there too.
"""

import time

from core.extensions.rlm.engine import RunClock
from core.extensions.rlm.types import RLMCaps
from tests.test_rlm_engine import _make_engine


def _cut_root(messages, timeout):
    time.sleep(0.5)
    raise ConnectionResetError("connection closed around the call")


def test_a_cancel_wins_over_an_expired_clock(tmp_path):
    engine = _make_engine(
        tmp_path,
        root_chat=_cut_root,
        caps=RLMCaps(max_iterations=3, timeout_seconds=60),
        deadline=RunClock.fixed(time.monotonic() + 0.2),
    )
    started = time.monotonic()
    # Not cancelled when the run starts; cancelled by the time the call fails.
    engine._cancel_check = lambda: time.monotonic() - started > 0.3
    assert engine.run().status == "cancelled"


def test_without_a_cancel_the_clock_ending_is_still_a_timeout(tmp_path):
    engine = _make_engine(
        tmp_path,
        root_chat=_cut_root,
        caps=RLMCaps(max_iterations=3, timeout_seconds=60),
        deadline=RunClock.fixed(time.monotonic() + 0.2),
    )
    assert engine.run().status == "timeout"
