"""Regression — 2026-12-08: the worker stall rule followed the reaper's idle limit.

A parked parent gave up on its workers after 2x the reaper's ``max_idle``
without progress. The rule had no name of its own, so changing the reaper's
idle limit silently changed how long a parent waits for a quiet worker.

Pinned here: the stall threshold is the module constant ``WORKER_STALL_S``
(one hour) whatever ``max_idle`` the reaper runs with.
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


def test_the_stall_rule_is_one_hour():
    assert manager_mod.WORKER_STALL_S == 3600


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
    parent._awaiting_workers_since = time.monotonic() - 10
    w = mgr.get(wid)
    w._state_v2 = S.PROCESSING
    w._turn_id = 1
    return mgr, parent, w


async def _reap(mgr, w, max_idle):
    w.task = asyncio.get_running_loop().create_future()
    try:
        mgr.reap_idle_sessions(max_idle=max_idle)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not mgr._detached_tasks:
                break
    finally:
        w.task.cancel()


async def test_the_constant_not_max_idle_sets_the_stall(parked, monkeypatch):
    mgr, parent, w = parked
    monkeypatch.setattr(manager_mod, "WORKER_STALL_S", 200)
    w.last_activity_time = time.time() - 500

    # A huge reaper idle limit no longer stretches the stall rule.
    await _reap(mgr, w, max_idle=100_000)

    assert sv2._current_state(parent) is S.IDLE_READY


async def test_a_short_reaper_idle_limit_does_not_shorten_it(parked, monkeypatch):
    mgr, parent, w = parked
    monkeypatch.setattr(manager_mod, "WORKER_STALL_S", 10_000)
    w.last_activity_time = time.time() - 500

    await _reap(mgr, w, max_idle=100)

    assert sv2._current_state(parent) is S.AWAITING_WORKERS
