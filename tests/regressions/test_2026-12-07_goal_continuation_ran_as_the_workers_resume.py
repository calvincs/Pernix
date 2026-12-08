"""Regression — 2026-12-07: a goal continuation ran as the workers' resume.

A user message to a parent parked on its workers runs as an interjection
turn and the parent parks again afterwards. In a session with an active
goal, that interjection ended "complete" in FINALIZING, so the goal
continuation was queued; the re-parked parent then popped it from
AWAITING_WORKERS, where a synthetic entry is taken for the workers' resume.
The continuation started as "workers-complete" while the workers were still
running, took the parked legs' tool record and spent one of the goal's
continuations. An interjection that leaves watched workers behind no longer
queues a continuation: the task it interrupted is not finished, and the turn
that resumes it reaches the continuation check itself.
"""

from __future__ import annotations

import asyncio

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, ADMIT_STARTED, SessionManager
from sessions.state_v2 import _set_state

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", True)
    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)

    async def runner(*args, **kwargs):
        return None

    fresh.set_agent_runner(runner)
    return fresh


@pytest.fixture
def seen(mgr, monkeypatch):
    messages: list[str] = []

    async def one_leg(session, message, **kwargs):
        messages.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)
    return messages


def _parked_with_a_goal(mgr):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
    w = mgr.get(wid)
    w._turn_id = 1
    _set_state(w, S.PROCESSING)
    parent.worker_ids = [wid]
    parent._watched_worker_ids = {wid}
    _set_state(parent, S.AWAITING_WORKERS)
    gid = db.create_goal(pid, "finish the report end to end", continuation_budget=3)
    return pid, parent, wid, gid


async def _drain(mgr, parent):
    for _ in range(300):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks and not parent.pending_messages:
            return


async def test_an_interjection_does_not_queue_a_goal_continuation(mgr, seen):
    pid, parent, wid, gid = _parked_with_a_goal(mgr)

    admission = await mgr.prompt(pid, "status?")
    assert admission.outcome == ADMIT_STARTED
    await parent.task
    await _drain(mgr, parent)

    assert seen == ["status?"], "no continuation turn ran while the workers were still running"
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert parent._watched_worker_ids == {wid}
    assert int(db.get_goal(gid).get("continuations_used") or 0) == 0


async def test_the_resumed_task_still_continues_the_goal(mgr, seen):
    pid, parent, wid, gid = _parked_with_a_goal(mgr)
    await mgr.prompt(pid, "status?")
    await parent.task
    await _drain(mgr, parent)

    w = mgr.get(wid)
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    await mgr._on_watched_worker_done(w)
    for _ in range(300):
        await asyncio.sleep(0.01)
        if len(seen) >= 3:
            break

    assert seen[1].startswith(_WORKER_RESUME_PREFIX)
    assert seen[2].startswith("[goal continuation 1/3]")
    db.update_goal(gid, status="paused")
    await _drain(mgr, parent)
