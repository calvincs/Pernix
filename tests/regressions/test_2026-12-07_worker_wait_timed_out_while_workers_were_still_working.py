"""Regression — 2026-12-07: the worker-wait timeout used the parent's idle time.

reap_idle_sessions compared 2x max_idle with the PARENT's idle time. A parked
parent never touches itself, so the timeout fired a fixed time after parking
whatever the workers were doing. It then cleared the watch set, so a worker
that finished afterwards resumed nobody, and left stale finished ids behind.

Pinned here: the timeout fires on the workers' stall (or a hard ceiling),
keeps the watch set, names the running workers, consumes the finished
snapshot, and a worker that finishes later still resumes the parent.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from config import settings
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_TIMEOUT_PREFIX, SessionManager, _mark_finished_watch

S = sv2.SessionStateV2
MAX_IDLE = 100
STALL_S = 200  # the stall threshold
CEILING_S = 800  # the park ceiling


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr("sessions.manager.WORKER_STALL_S", STALL_S)
    monkeypatch.setattr("sessions.manager.WORKER_WAIT_CEILING_S", CEILING_S)
    return fresh


@pytest.fixture
def parked(mgr, monkeypatch):
    """A parent parked on one running worker, with the turn machinery stubbed."""
    started: list[str] = []

    async def run_agent_safe(session, message, system_prompt, **kwargs):
        started.append(message)

    monkeypatch.setattr(mgr, "_run_agent_safe", run_agent_safe)
    parent_id = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    parent = mgr.get(parent_id)
    parent.worker_ids = [wid]
    parent._watched_worker_ids = {wid}
    parent._state_v2 = S.AWAITING_WORKERS
    parent.last_activity_time = time.time() - 7200  # parked two hours ago
    w = mgr.get(wid)
    w._state_v2 = S.PROCESSING
    w._turn_id = 1
    return parent, w, started


async def _settle(mgr):
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not mgr._detached_tasks:
            return


async def _reap(mgr, w):
    # A live turn task, so the PROCESSING unstick leaves the worker alone.
    w.task = asyncio.get_running_loop().create_future()
    try:
        mgr.reap_idle_sessions(max_idle=MAX_IDLE)
        await _settle(mgr)
    finally:
        w.task.cancel()


async def test_a_progressing_worker_holds_off_the_timeout(mgr, parked):
    parent, w, started = parked
    w.touch()
    parent._awaiting_workers_since = time.monotonic() - 300

    await _reap(mgr, w)

    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert not parent.pending_messages and not started


async def test_a_stalled_wait_times_out_and_keeps_the_watch_set(mgr, parked):
    parent, w, started = parked
    w.last_activity_time = time.time() - 500
    done = mgr.create_session(title="W2", session_type="worker", parent_session_id=parent.session_id)
    parent.worker_ids.append(done)
    d = mgr.get(done)
    d._turn_id = 1
    d.termination_reason = "complete"
    _mark_finished_watch(parent, (done,))

    await _reap(mgr, w)

    assert sv2._current_state(parent) is S.IDLE_READY
    assert parent._watched_worker_ids == {w.session_id}
    assert not parent._finished_watch_ids, "the note consumed the finished snapshot"
    note = started[0] if started else parent.pending_messages[0].message
    assert note.startswith(_WORKER_TIMEOUT_PREFIX)
    assert "no watched worker made progress" in note
    assert f"{w.session_id} (watched): still running" in note
    assert f"- {done}" in note


async def test_the_ceiling_fires_while_a_worker_still_progresses(mgr, parked):
    parent, w, started = parked
    w.touch()
    parent._awaiting_workers_since = time.monotonic() - 900

    await _reap(mgr, w)

    assert sv2._current_state(parent) is S.IDLE_READY
    note = started[0] if started else parent.pending_messages[0].message
    assert "ceiling" in note
    assert parent._watched_worker_ids == {w.session_id}


async def test_a_worker_that_finishes_after_the_timeout_resumes_the_parent(mgr, parked):
    parent, w, started = parked
    w.last_activity_time = time.time() - 500
    await _reap(mgr, w)
    started.clear()
    parent.pending_messages.clear()

    sv2._set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    await mgr._on_watched_worker_done(w)
    await _settle(mgr)
    for _ in range(50):
        if started:
            break
        await mgr._process_pending(parent)
        await asyncio.sleep(0.01)

    assert any(m.startswith("[Watched workers have completed") for m in started)
