"""Regression — 2026-12-07: the worker-timeout note ran as its own turn after a user prompt.

The reaper moves a timed-out parent to IDLE_READY first and builds the note
off the loop afterwards. A prompt that arrived in that gap started a turn at
once. The note found no real message waiting in the queue (the user's turn
was running, not queued), so it queued itself, and ran as a second turn once
the user's had ended.

Pinned here: with a turn in flight the note goes into that turn as an
injected harness row, and a note that turn had no round left to read is
settled instead of being re-queued as a turn.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_TIMEOUT_PREFIX, ADMIT_STARTED, SessionManager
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


def _timed_out_parent(mgr):
    """A parent whose two watched workers stalled past the timeout."""
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    futures = []
    wids = []
    for _ in range(2):
        wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
        w = mgr.get(wid)
        w._turn_id = 1
        _set_state(w, S.PROCESSING)
        w.last_activity_time = time.time() - 10_000
        w.task = asyncio.get_running_loop().create_future()
        futures.append(w.task)
        wids.append(wid)
    parent.worker_ids = list(wids)
    parent._watched_worker_ids = set(wids)
    _set_state(parent, S.AWAITING_WORKERS)
    return pid, parent, futures


def _slow_note(mgr, monkeypatch) -> threading.Event:
    """Hold the note's build until the test lets it go."""
    gate = threading.Event()
    real = mgr._build_timeout_message

    def build(*a, **k):
        gate.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(mgr, "_build_timeout_message", build)
    return gate


def _note_rows(pid):
    return [m for m in db.get_messages(pid, last=100) if (m.get("content") or "").startswith(_WORKER_TIMEOUT_PREFIX)]


async def _drain(mgr, parent):
    for _ in range(400):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks and not parent.pending_messages:
            return


async def test_a_prompt_that_beats_the_note_gets_it_inside_its_own_turn(mgr, monkeypatch):
    seen: list[str] = []
    pid, parent, futures = _timed_out_parent(mgr)
    gate = _slow_note(mgr, monkeypatch)

    async def one_leg(session, message, **kwargs):
        seen.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        # The note arrives while this turn is still working.
        gate.set()
        for _ in range(300):
            await asyncio.sleep(0.01)
            if _note_rows(session.session_id):
                break
        db.add_message(session.session_id, "assistant", "Answered.")
        ids = [
            m["id"]
            for m in db.get_messages(session.session_id, last=100)
            if json.loads(m.get("metadata") or "{}").get("delivery_status") == "pending"
        ]
        db.set_message_delivery(session.session_id, ids, "consumed")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)

    mgr.reap_idle_sessions(max_idle=100)
    assert sv2._current_state(parent) is S.IDLE_READY
    admission = await mgr.prompt(pid, "status?")
    assert admission.outcome == ADMIT_STARTED
    await _drain(mgr, parent)
    for f in futures:
        f.cancel()

    assert seen == ["status?"], "the note is not a turn of its own"
    rows = _note_rows(pid)
    assert len(rows) == 1
    meta = json.loads(rows[0]["metadata"])
    assert meta["origin"] == "harness" and meta["injected"] is True
    assert not any(str(e[0]).startswith(_WORKER_TIMEOUT_PREFIX) for e in parent.pending_messages)


async def test_a_note_the_turn_could_not_read_is_not_requeued_as_a_turn(mgr, monkeypatch):
    seen: list[str] = []
    pid, parent, futures = _timed_out_parent(mgr)
    gate = _slow_note(mgr, monkeypatch)

    async def one_leg(session, message, **kwargs):
        seen.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        session.termination_reason = "complete"
        # The last model call is over; the note lands after it.
        gate.set()
        for _ in range(300):
            await asyncio.sleep(0.01)
            if _note_rows(session.session_id):
                break

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)

    mgr.reap_idle_sessions(max_idle=100)
    await mgr.prompt(pid, "status?")
    await _drain(mgr, parent)
    for f in futures:
        f.cancel()

    assert seen == ["status?"]
    rows = _note_rows(pid)
    assert len(rows) == 1, "it stays in the transcript for the next turn to see"
    assert json.loads(rows[0]["metadata"])["delivery_status"] == "consumed"
    assert parent._watched_worker_ids, "the watch set is kept: the workers still resume the parent"


async def test_without_a_turn_in_flight_the_note_still_runs_as_a_turn(mgr, monkeypatch):
    seen: list[str] = []
    pid, parent, futures = _timed_out_parent(mgr)

    async def one_leg(session, message, **kwargs):
        seen.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Noted.")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)

    mgr.reap_idle_sessions(max_idle=100)
    await _drain(mgr, parent)
    for f in futures:
        f.cancel()

    assert len(seen) == 1 and seen[0].startswith(_WORKER_TIMEOUT_PREFIX)
