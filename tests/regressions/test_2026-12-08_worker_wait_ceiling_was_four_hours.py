"""Regression — 2026-12-08: the worker-wait ceiling was four hours.

A parent parked on workers was freed after min(24 h, 4x the stall rule),
four hours in practice, and the bound was borrowed from the LLM session
clock. A worker in a long run (an RLM run, a long command) has a live child
process, so the stall rule never fires and the ceiling cut a legitimate
wait short.

Pinned here: the ceiling is its own constant, 24 hours, and a park shorter
than it with a progressing worker is left alone.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import sessions.manager as manager_mod
from config import settings
from sessions import state_v2 as sv2
from sessions.manager import SessionManager

S = sv2.SessionStateV2


def test_the_ceiling_is_24_hours():
    assert manager_mod.WORKER_WAIT_CEILING_S == 24 * 3600
    assert manager_mod._worker_wait_ceiling() == 24 * 3600


def test_the_ceiling_does_not_read_the_llm_session_clock(monkeypatch):
    monkeypatch.setattr(manager_mod, "WORKER_WAIT_CEILING_S", 123)
    assert manager_mod._worker_wait_ceiling() == 123


@pytest.fixture
def parked(monkeypatch):
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: mgr)
    monkeypatch.setattr(settings, "goals_enabled", False)

    async def run_agent_safe(session, message, system_prompt, **kwargs):
        return None

    monkeypatch.setattr(mgr, "_run_agent_safe", run_agent_safe)
    parent_id = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    parent = mgr.get(parent_id)
    parent.worker_ids = [wid]
    parent._watched_worker_ids = {wid}
    parent._state_v2 = S.AWAITING_WORKERS
    w = mgr.get(wid)
    w._state_v2 = S.PROCESSING
    w._turn_id = 1
    return mgr, parent, w


async def _reap(mgr, w):
    w.task = asyncio.get_running_loop().create_future()
    try:
        mgr.reap_idle_sessions(max_idle=1800)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not mgr._detached_tasks:
                break
    finally:
        w.task.cancel()


async def test_a_five_hour_park_with_a_progressing_worker_holds(parked):
    mgr, parent, w = parked
    w.touch()
    parent._awaiting_workers_since = time.monotonic() - 5 * 3600

    await _reap(mgr, w)

    assert sv2._current_state(parent) is S.AWAITING_WORKERS


async def test_a_park_past_24_hours_is_freed(parked):
    mgr, parent, w = parked
    w.touch()
    parent._awaiting_workers_since = time.monotonic() - 25 * 3600

    await _reap(mgr, w)

    assert sv2._current_state(parent) is S.IDLE_READY
