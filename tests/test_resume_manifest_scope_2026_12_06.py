"""The resume manifest listed every worker ever, and a stale resume could run.

_build_resume_message listed the parent's whole worker inventory and said the
parent MUST read every worker listed, so a parent on its third batch re-read
the first two. A resume queued while a turn was in flight was dispatched later
with no check that the parent still waited on the workers it described: a
parent that had meanwhile parked on a new batch was started on the old one.
"""

from __future__ import annotations

import asyncio

import pytest

from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, SessionManager
from sessions.state_v2 import _set_state


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    return fresh


@pytest.fixture
def turns(mgr):
    """Record the messages turns start with, without running scout or a model."""
    started: list[str] = []

    async def run_agent_safe(session, message, system_prompt, **kwargs):
        started.append(message)

    mgr._run_agent_safe = run_agent_safe
    return started


def _worker(mgr, parent_id: str, *, done: bool) -> str:
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids.append(wid)
    w = mgr.get(wid)
    w._turn_id = 1
    db.add_message(wid, "assistant", "result")
    _set_state(w, sv2.S.IDLE_READY if done else sv2.S.PROCESSING)
    if done:
        w.termination_reason = "complete"
    return wid


def _finish(mgr, wid: str) -> None:
    w = mgr.get(wid)
    _set_state(w, sv2.S.IDLE_READY)
    w.termination_reason = "complete"


def _listed(text: str, wid: str) -> bool:
    return any(line.strip().startswith(f"- {wid}") for line in text.splitlines())


async def _drain(mgr) -> None:
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not mgr._detached_tasks:
            return


def test_the_second_batch_manifest_lists_only_the_second_batch(mgr):
    parent_id = mgr.create_session(title="P")
    a, b = (_worker(mgr, parent_id, done=True) for _ in range(2))
    for wid in (a, b):
        db.mark_worker_result_consumed(wid)
    c = _worker(mgr, parent_id, done=True)
    mgr.get(parent_id)._finished_watch_ids.add(c)

    text = mgr._build_resume_message(mgr.get(parent_id))

    assert text.startswith(f"{_WORKER_RESUME_PREFIX} — 1 to read, 0 still running, 3 total]")
    assert _listed(text, c)
    assert not _listed(text, a) and not _listed(text, b)
    assert "2 earlier worker(s) already read: not listed." in text


def test_an_unread_first_batch_worker_is_still_listed(mgr):
    parent_id = mgr.create_session(title="P")
    a, b = (_worker(mgr, parent_id, done=True) for _ in range(2))
    db.mark_worker_result_consumed(a)
    c = _worker(mgr, parent_id, done=True)
    mgr.get(parent_id)._finished_watch_ids.add(c)

    text = mgr._build_resume_message(mgr.get(parent_id))

    assert _listed(text, b) and _listed(text, c)
    assert not _listed(text, a)
    assert "1 earlier worker(s) already read" in text


def test_an_abandoned_worker_is_not_listed_as_unread(mgr):
    parent_id = mgr.create_session(title="P")
    a = _worker(mgr, parent_id, done=True)
    db.mark_worker_abandoned(a)
    c = _worker(mgr, parent_id, done=True)
    mgr.get(parent_id)._finished_watch_ids.add(c)

    text = mgr._build_resume_message(mgr.get(parent_id))

    assert _listed(text, c) and not _listed(text, a)


async def test_a_real_resume_lists_the_batch_that_finished(mgr, turns):
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    a = _worker(mgr, parent_id, done=True)
    db.mark_worker_result_consumed(a)
    c = _worker(mgr, parent_id, done=False)
    parent._watched_worker_ids.add(c)
    _set_state(parent, sv2.S.AWAITING_WORKERS)

    _finish(mgr, c)
    await mgr._on_watched_worker_done(mgr.get(c))
    await asyncio.wait({parent.task}, timeout=2)

    assert len(turns) == 1
    assert _listed(turns[0], c) and not _listed(turns[0], a)
    assert not parent._finished_watch_ids


async def test_a_queued_resume_is_dropped_once_the_parent_parks_on_new_workers(mgr, turns):
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    # The parent's turn is in flight (blocked, then deciding what to do next).
    hold = asyncio.Event()
    parent.task = asyncio.create_task(hold.wait())
    _set_state(parent, sv2.S.PROCESSING)
    a = _worker(mgr, parent_id, done=False)
    parent._watched_worker_ids.add(a)

    # Batch 1 finishes while the turn is still in flight: the resume queues.
    _finish(mgr, a)
    await mgr._on_watched_worker_done(mgr.get(a))
    assert len(parent.pending_messages) == 1
    assert parent.pending_messages[0].watch_key == frozenset({a})

    # The same turn spawns batch 2 and suspends on it, then its task exits.
    d = _worker(mgr, parent_id, done=False)
    parent._watched_worker_ids.add(d)
    _set_state(parent, sv2.S.AWAITING_WORKERS)
    events_before = len(parent.events)
    hold.set()
    await parent.task
    await _drain(mgr)

    assert turns == [], "a resume for batch 1 must not start while the parent waits on batch 2"
    assert not parent.pending_messages
    assert sv2._current_state(parent) is sv2.S.AWAITING_WORKERS
    skipped = [e for e in list(parent.events)[events_before:] if e.get("type") == "workers.resume_skipped"]
    assert skipped and skipped[0]["reason"] == "stale-watch-set"

    # Batch 2's own resume fires, and still lists batch 1's unread result.
    _finish(mgr, d)
    await mgr._on_watched_worker_done(mgr.get(d))
    await asyncio.wait({parent.task}, timeout=2)
    assert len(turns) == 1
    assert _listed(turns[0], d) and _listed(turns[0], a)


async def test_a_queued_resume_for_the_current_set_still_runs(mgr, turns):
    """The drop needs a DIFFERENT live set; a parent that is merely settling
    its suspended turn with nothing left to watch gets its resume."""
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    hold = asyncio.Event()
    parent.task = asyncio.create_task(hold.wait())
    _set_state(parent, sv2.S.PROCESSING)
    a = _worker(mgr, parent_id, done=False)
    parent._watched_worker_ids.add(a)
    _set_state(parent, sv2.S.AWAITING_WORKERS)

    _finish(mgr, a)
    await mgr._on_watched_worker_done(mgr.get(a))
    hold.set()
    await parent.task
    await _drain(mgr)
    if parent.task is not None:
        await asyncio.wait({parent.task}, timeout=2)

    assert len(turns) == 1
    assert _listed(turns[0], a)
