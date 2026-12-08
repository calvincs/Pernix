"""Regression — 2026-12-07: an interjection restarted the worker-wait ceiling.

A park on workers is bounded by a hard ceiling (24 hours by default),
counted from the time the parent parked. Every turn cleared that time when
it started, the interjection turn included, and the parent that parked
again after it started a new count. A user who asked "status?" once an hour
kept the parent parked on hung workers for good.

Pinned here: an interjection keeps the original park time, through the turn
and the re-park, so the ceiling still fires on time; a turn that continues
the task ends the park; a new park starts a new count.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_TIMEOUT_PREFIX, SessionManager
from sessions.state_v2 import _set_state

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
    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)

    async def runner(*args, **kwargs):
        return None

    fresh.set_agent_runner(runner)
    return fresh


@pytest.fixture
def seen(mgr, monkeypatch):
    out: list[str] = []

    async def one_leg(session, message, **kwargs):
        out.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)
    return out


def _parked(mgr):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
    w = mgr.get(wid)
    w._turn_id = 1
    _set_state(w, S.PROCESSING)
    parent.worker_ids = [wid]
    parent._watched_worker_ids = {wid}
    _set_state(parent, S.AWAITING_WORKERS)
    return pid, parent, w


async def _drain(mgr, parent):
    for _ in range(400):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks and not parent.pending_messages:
            return


async def _reap(mgr, w):
    w.touch()  # the worker is progressing: only the ceiling can fire
    w.task = asyncio.get_running_loop().create_future()
    try:
        mgr.reap_idle_sessions(max_idle=MAX_IDLE)
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not mgr._detached_tasks:
                break
    finally:
        w.task.cancel()


async def test_the_ceiling_counts_from_the_original_park(mgr, seen):
    pid, parent, w = _parked(mgr)
    parked_at = time.monotonic() - 700  # 100 s short of the ceiling
    parent._awaiting_workers_since = parked_at

    await mgr.prompt(pid, "status?")
    await parent.task
    await _drain(mgr, parent)

    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert parent._awaiting_workers_since == parked_at, "the interjection must not restart the count"

    await _reap(mgr, w)
    assert sv2._current_state(parent) is S.AWAITING_WORKERS, "not yet at the ceiling"

    parent._awaiting_workers_since -= 150  # the original park is now 850 s old
    await _reap(mgr, w)
    await _drain(mgr, parent)
    notes = [m for m in seen if m.startswith(_WORKER_TIMEOUT_PREFIX)]
    assert len(notes) == 1 and "ceiling" in notes[0], seen


async def test_an_interjection_before_the_reaper_saw_the_park_starts_the_count(mgr, seen):
    pid, parent, w = _parked(mgr)
    assert parent._awaiting_workers_since is None
    before = time.monotonic()

    await mgr.prompt(pid, "status?")
    await parent.task
    await _drain(mgr, parent)

    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert before <= parent._awaiting_workers_since <= time.monotonic()


async def test_the_turn_that_continues_the_task_ends_the_park(mgr, seen):
    pid, parent, w = _parked(mgr)
    parent._awaiting_workers_since = time.monotonic() - 700
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"

    await mgr._on_watched_worker_done(w)
    await _drain(mgr, parent)

    assert sv2._current_state(parent) is S.IDLE_READY
    assert parent._awaiting_workers_since is None


async def test_an_interjection_that_ends_idle_leaves_no_park_time_behind(mgr, seen, monkeypatch):
    pid, parent, w = _parked(mgr)
    parent._awaiting_workers_since = time.monotonic() - 700

    async def failing_leg(session, message, **kwargs):
        seen.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        raise RuntimeError("model down")

    monkeypatch.setattr(mgr, "_run_scout_and_process", failing_leg)
    await mgr.prompt(pid, "status?")
    await asyncio.gather(parent.task, return_exceptions=True)
    await _drain(mgr, parent)

    assert sv2._current_state(parent) is S.IDLE_READY
    assert parent._awaiting_workers_since is None, "a stale time would shorten the next park's ceiling"
