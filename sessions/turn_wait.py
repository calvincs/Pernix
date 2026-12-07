"""Wait for a prompted session's turn to finish (job test dispatch)."""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 1.0
# Only used on the degraded no-task-handle path: how long to give a turn to
# visibly leave IDLE_READY before assuming it already ended.
_START_GRACE_S = 5.0


async def wait_for_turn_end(session, deadline: float) -> bool:
    """Wait until the turn scheduled on `session` has actually finished.

    Returns True when the turn ended on its own; False on timeout (after
    which the caller has already requested cancel and granted grace).
    AWAITING_USER counts as an ending: a turn that asks a question into the
    void is over.

    **This must not be a bare "is the state parked?" poll.** `manager.prompt()`
    does not run the turn — its last act is
    `session.task = asyncio.create_task(_run_agent_safe(...))`, and the
    transition out of IDLE_READY happens *inside* that coroutine, which has
    not been entered when prompt() returns. A state-only poll therefore
    matches on its first check and reports "ended" before the agent has
    executed a single round, and the real turn runs on orphaned after the
    caller has cleaned up under it (2026-08-12).

    So wait on the task handle, which is the only signal that is true exactly
    when the turn is over. Awaiting it also covers reflect retries and the
    queue drain, since `_finalize_turn` runs inside that same task.
    """
    from sessions import state_v2 as sv2

    parked = (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER)

    task = getattr(session, "task", None)
    if task is not None:
        if not task.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            done, _pending = await asyncio.wait({task}, timeout=remaining)
            if not done:
                return False
        # The task is finished. State normally already reads parked; give the
        # last transition a moment to land rather than trusting the ordering.
        while time.monotonic() < deadline:
            if sv2._current_state(session) in parked:
                return True
            await asyncio.sleep(_POLL_INTERVAL_S)
        return False

    # No task handle. In production `prompt()` always leaves one on an
    # accepted turn, so this means either a rejected prompt or a caller that
    # does not model the manager — worth saying out loud, because the failure
    # it degrades into is the silent one above.
    logger.warning(
        "Session %s has no task handle after prompt — falling back to "
        "state polling, which cannot tell 'not started yet' from 'finished'",
        getattr(session, "session_id", "?"),
    )
    start_deadline = min(deadline, time.monotonic() + _START_GRACE_S)
    while time.monotonic() < start_deadline:
        if sv2._current_state(session) not in parked:
            break  # the turn is visibly running; fall through to wait it out
        await asyncio.sleep(_POLL_INTERVAL_S)
    while time.monotonic() < deadline:
        if sv2._current_state(session) in parked:
            return True
        await asyncio.sleep(_POLL_INTERVAL_S)
    return False
