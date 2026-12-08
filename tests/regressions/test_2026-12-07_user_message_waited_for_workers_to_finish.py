"""Regression — 2026-12-07: a user message to a parent parked on workers waited.

prompt() queued anything that arrived outside IDLE_READY / AWAITING_USER, and
a parent parked in AWAITING_WORKERS has no live task, so "status?" sat in the
queue until every worker finished or the wait timed out. steer() made it worse:
it treated AWAITING_WORKERS as steerable and wrote a pending correction row no
loop would read. The timeout note then ran as its own, outdated turn behind
the user's message.

Pinned here: a person's message interjects at once, the parent parks again
when the workers are still running, a resume that arrives meanwhile runs once
afterwards, a timeout note does not become an extra turn, and worker / cron
messages keep their old routes.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, ADMIT_QUEUED, ADMIT_STARTED, SessionManager
from sessions.state_v2 import _set_state

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)

    async def runner(*args, **kwargs):
        return None

    fresh.set_agent_runner(runner)
    return fresh


@pytest.fixture
def legs(mgr, monkeypatch):
    """Every turn's message; each turn answers and ends clean."""
    seen: list[str] = []
    hooks_during: list = []

    async def one_leg(session, message, **kwargs):
        seen.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        # What the agent loop's acknowledgement does for every pending row
        # the model call carried (injected corrections included).
        ids = [
            m["id"]
            for m in db.get_messages(session.session_id, last=100)
            if json.loads(m.get("metadata") or "{}").get("delivery_status") == "pending"
        ]
        db.set_message_delivery(session.session_id, ids, "consumed")
        for fn in hooks_during:
            await fn(session)
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)
    return seen, hooks_during


def _parked(mgr, n: int = 2):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    wids = []
    for _ in range(n):
        wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
        w = mgr.get(wid)
        w._turn_id = 1
        _set_state(w, S.PROCESSING)
        wids.append(wid)
    parent.worker_ids = list(wids)
    parent._watched_worker_ids = set(wids)
    _set_state(parent, S.AWAITING_WORKERS)
    return pid, parent, wids


async def _finish(mgr, wid):
    w = mgr.get(wid)
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    await mgr._on_watched_worker_done(w)


async def _drain(mgr, parent):
    for _ in range(300):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks and not parent.pending_messages:
            return


def _pending_corrections(sid):
    out = []
    for m in db.get_messages(sid, last=100):
        meta = json.loads(m.get("metadata") or "{}")
        if meta.get("delivery_kind") == "correction" and meta.get("delivery_status") == "pending":
            out.append(meta)
    return out


async def test_a_user_message_interjects_and_the_parent_parks_again(mgr, legs):
    seen, _ = legs
    pid, parent, wids = _parked(mgr)

    admission = await mgr.prompt(pid, "status?")
    assert admission.outcome == ADMIT_STARTED
    await parent.task
    await _drain(mgr, parent)

    assert seen == ["status?"]
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert parent._watched_worker_ids == set(wids)
    assert len(db.list_post_mortems(session_id=pid)) == 1, "the interjection has its own row"


async def test_a_user_steer_on_a_parked_parent_starts_a_turn(mgr, legs):
    seen, _ = legs
    pid, parent, _wids = _parked(mgr)

    out = await mgr.steer(pid, "status?")
    assert out["status"] == ADMIT_STARTED
    await parent.task
    await _drain(mgr, parent)

    assert seen == ["status?"]
    assert not _pending_corrections(pid)


async def test_a_worker_that_finishes_during_the_interjection_resumes_once_after_it(mgr, legs):
    seen, hooks_during = legs
    pid, parent, wids = _parked(mgr)

    async def finish_all(session):
        # From the workers' own tasks, as their finalize does.
        if len(seen) == 1:
            for wid in wids:
                await asyncio.create_task(_finish(mgr, wid))

    hooks_during.append(finish_all)
    await mgr.prompt(pid, "status?")
    await _drain(mgr, parent)

    assert seen[0] == "status?"
    assert sum(m.startswith(_WORKER_RESUME_PREFIX) for m in seen) == 1
    assert len(seen) == 2
    assert sv2._current_state(parent) is S.IDLE_READY


async def test_a_timeout_with_a_message_queued_runs_one_turn(mgr, legs):
    seen, _ = legs
    pid, parent, wids = _parked(mgr)
    admission = await mgr.prompt(pid, "nightly report", origin="scheduled")
    assert admission.outcome == ADMIT_QUEUED
    for wid in wids:
        mgr.get(wid).last_activity_time = time.time() - 10_000

    futures = []
    for wid in wids:
        mgr.get(wid).task = asyncio.get_running_loop().create_future()
        futures.append(mgr.get(wid).task)
    mgr.reap_idle_sessions(max_idle=100)
    await _drain(mgr, parent)
    for f in futures:
        f.cancel()

    assert seen == ["nightly report"], "the note is delivered inside that turn, not as its own"
    rows = [m for m in db.get_messages(pid, last=100) if (m.get("content") or "").startswith("[Worker wait timed out")]
    assert len(rows) == 1
    assert json.loads(rows[0]["metadata"])["origin"] == "harness"


async def test_a_worker_steer_on_a_parked_parent_keeps_the_pending_row(mgr, legs):
    seen, _ = legs
    pid, _parent, _wids = _parked(mgr)

    out = await mgr.steer(pid, "half way there", origin="worker")

    assert out["status"] == "injected"
    assert _pending_corrections(pid)
    assert not seen


async def test_a_scheduled_prompt_on_a_parked_parent_still_queues(mgr, legs):
    seen, _ = legs
    pid, parent, _wids = _parked(mgr)

    admission = await mgr.prompt(pid, "nightly report", origin="scheduled")

    assert admission.outcome == ADMIT_QUEUED
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert not seen


async def test_cancelling_an_interjection_cascades_to_the_workers(mgr, monkeypatch):
    started = asyncio.Event()

    async def hang(session, message, **kwargs):
        sv2.transition(session, S.PROCESSING, "scout-done")
        started.set()
        await asyncio.sleep(30)

    monkeypatch.setattr(mgr, "_run_scout_and_process", hang)
    cancelled: list[str] = []
    real_cancel = mgr.cancel_session

    def spy(session, *a, **k):
        cancelled.append(session.session_id)
        return real_cancel(session, *a, **k)

    monkeypatch.setattr(mgr, "cancel_session", spy)
    pid, parent, wids = _parked(mgr)
    await mgr.prompt(pid, "status?")
    await asyncio.wait_for(started.wait(), 5)
    parent.task.cancel()
    await asyncio.gather(parent.task, return_exceptions=True)

    assert set(wids) <= set(cancelled), "stop means stop everything"
    assert sv2._current_state(parent) is S.IDLE_READY


async def test_a_queued_timeout_note_is_dropped_once_its_workers_settle(mgr, legs):
    from sessions.manager import _WORKER_TIMEOUT_PREFIX
    from sessions.state import PendingMessage

    seen, _ = legs
    pid, parent, wids = _parked(mgr)
    _set_state(parent, S.IDLE_READY)
    for wid in wids:
        w = mgr.get(wid)
        _set_state(w, S.IDLE_READY)
        w.termination_reason = "complete"
    note = PendingMessage(
        f"{_WORKER_TIMEOUT_PREFIX} after 9s]", None, False, time.monotonic(), watch_key=frozenset(wids)
    )
    parent.pending_messages.append(note)

    await mgr._process_pending(parent)
    await _drain(mgr, parent)

    assert not seen, "the resume covers settled workers; the note is not a turn of its own"
