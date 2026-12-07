"""wait_for_turn_end waits on the turn's task, not on a state poll."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from sessions import state_v2 as sv2
from sessions import turn_wait


def test_waits_for_the_task_then_the_parked_state(monkeypatch):
    monkeypatch.setattr(turn_wait, "_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(sv2, "_current_state", lambda s: sv2.SessionStateV2.IDLE_READY)

    async def go():
        finished = []

        async def turn():
            await asyncio.sleep(0.05)
            finished.append(True)

        session = SimpleNamespace(session_id="s", task=asyncio.create_task(turn()))
        ended = await turn_wait.wait_for_turn_end(session, time.monotonic() + 5)
        return ended, finished

    ended, finished = asyncio.run(go())
    assert ended and finished  # did not report "ended" before the turn ran


def test_times_out_on_a_turn_that_does_not_end(monkeypatch):
    async def go():
        session = SimpleNamespace(session_id="s", task=asyncio.create_task(asyncio.sleep(10)))
        try:
            return await turn_wait.wait_for_turn_end(session, time.monotonic() + 0.05)
        finally:
            session.task.cancel()

    assert asyncio.run(go()) is False
