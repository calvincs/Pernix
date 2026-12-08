"""Regression — 2026-12-07: a scheduled message interrupted a parent parked on its workers.

Only a person's message interjects on a parent parked in AWAITING_WORKERS;
a scheduled job or a worker's notification queues and waits for the resume.
The queue drain did not keep to that. After a user interjection the parent
parks again and drains its queue from the parked state, and any entry with
a stored row was started as an interjection, whoever had sent it. A cron
prompt queued an hour earlier ran in the middle of the parked task.

Pinned here: from a parked parent the drain starts the workers' resume or a
person's message and nothing else; the held entries keep their order and
run after the resume.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, ADMIT_QUEUED, SessionManager
from sessions.state import PendingMessage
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
def seen(mgr, monkeypatch):
    out: list[tuple[str, bool]] = []

    async def one_leg(session, message, **kwargs):
        out.append((message, bool(session.turn.interjection)))
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        ids = [
            m["id"]
            for m in db.get_messages(session.session_id, last=100)
            if json.loads(m.get("metadata") or "{}").get("delivery_status") == "pending"
        ]
        db.set_message_delivery(session.session_id, ids, "consumed")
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


async def _quiet(mgr, parent):
    for _ in range(60):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks:
            await asyncio.sleep(0.02)
            task = parent.task
            if (task is None or task.done()) and not mgr._detached_tasks:
                return


async def _finish(mgr, w):
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    await mgr._on_watched_worker_done(w)


@pytest.mark.parametrize("origin", ["scheduled", "worker"])
async def test_a_queued_machine_message_waits_for_the_resume(mgr, seen, origin):
    pid, parent, w = _parked(mgr)
    admission = await mgr.prompt(pid, "nightly report", origin=origin)
    assert admission.outcome == ADMIT_QUEUED

    await mgr.prompt(pid, "status?")
    await _quiet(mgr, parent)

    assert seen == [("status?", True)], "only the person's message ran"
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert [PendingMessage.coerce(e).message for e in parent.pending_messages] == ["nightly report"]

    await _finish(mgr, w)
    await _quiet(mgr, parent)

    assert len(seen) == 3
    assert seen[1][0].startswith(_WORKER_RESUME_PREFIX) and seen[1][1] is False
    assert seen[2] == ("nightly report", False), "it runs after the resume, as its own turn"
    assert sv2._current_state(parent) is S.IDLE_READY
    assert not parent.pending_messages


async def test_a_users_queued_message_still_interjects_past_a_held_one(mgr, seen):
    pid, parent, w = _parked(mgr)
    await mgr.prompt(pid, "nightly report", origin="scheduled")

    # Two user messages: the second queues behind the first one's turn.
    await mgr.prompt(pid, "status?")
    queued = await mgr.prompt(pid, "and the totals?", exec_options=None, origin="user")
    await _quiet(mgr, parent)

    ran = [m for m, _ in seen]
    assert "nightly report" not in ran
    assert ran[0] == "status?" and any("totals" in m for m in ran)
    assert all(flag for _, flag in seen), "both ran as interjections"
    assert queued.outcome in (ADMIT_QUEUED, "absorbed")
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert [PendingMessage.coerce(e).message for e in parent.pending_messages] == ["nightly report"]


async def test_a_recovered_row_is_judged_by_its_stored_delivery_kind(mgr, seen):
    pid, parent, w = _parked(mgr)
    cron = db.add_message(
        pid, "user", "nightly report", metadata=json.dumps({"delivery_kind": "scheduled", "delivery_status": "pending"})
    )
    user = db.add_message(
        pid, "user", "status?", metadata=json.dumps({"delivery_kind": "user", "delivery_status": "pending"})
    )
    # As the orphan sweep queues them: no registered execution.
    parent.pending_messages.append(PendingMessage("nightly report", "", True, 0.0, cron))
    parent.pending_messages.append(PendingMessage("status?", "", True, 0.0, user))

    await mgr._process_pending(parent, ready_states=(S.IDLE_READY, S.AWAITING_WORKERS))
    await _quiet(mgr, parent)

    assert seen == [("status?", True)]
    assert [PendingMessage.coerce(e).msg_id for e in parent.pending_messages] == [cron]


async def test_from_idle_the_queue_runs_in_order_as_before(mgr, seen):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    cron = db.add_message(
        pid, "user", "nightly report", metadata=json.dumps({"delivery_kind": "scheduled", "delivery_status": "pending"})
    )
    parent.pending_messages.append(PendingMessage("nightly report", "", True, 0.0, cron))

    await mgr._process_pending(parent)
    await _quiet(mgr, parent)

    assert seen == [("nightly report", False)]
