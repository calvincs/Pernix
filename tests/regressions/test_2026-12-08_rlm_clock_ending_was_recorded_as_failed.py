"""An RLM run cut by its clock during a root call was recorded as `failed`.

In the field window 10 of the 21 runs that ended at the clock read
"root model call failed": the root call raised something other than
TimeoutError once the clock had run out, and the run was filed as a
failure, hiding how often the clock ends runs. A root-call error after the
clock expired is now `timeout`, both in the root-call path and in the
status picked for any run error.
"""

import time

from core.extensions.rlm.engine import RunClock, _status_for_run_error
from core.extensions.rlm.types import RLMCaps
from tests.test_rlm_engine import _make_engine


def test_status_for_a_run_error_after_the_clock_is_timeout():
    assert _status_for_run_error(None, clock_expired=True) == "timeout"
    assert _status_for_run_error(None, clock_expired=False) == "failed"
    assert _status_for_run_error(lambda: True, clock_expired=True) == "cancelled"  # the user's stop wins


def test_a_root_call_cut_by_the_clock_ends_as_timeout(tmp_path):
    def cut_root(messages, timeout):
        time.sleep(0.5)
        raise ConnectionResetError("connection closed by the run's end")

    engine = _make_engine(
        tmp_path,
        root_chat=cut_root,
        caps=RLMCaps(max_iterations=3, timeout_seconds=60),
        deadline=RunClock.fixed(time.monotonic() + 0.2),
    )
    result = engine.run()
    assert result.status == "timeout"
