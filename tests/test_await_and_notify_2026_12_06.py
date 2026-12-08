"""A blocking await_workers was deaf, and notify_parent rows were invisible.

The blocking wait polled for up to 30 minutes and returned only when every
worker was done: a worker's notify_parent, the user's own message and the
first finished worker all waited behind the slowest one. notify_parent wrote a
bare user row into a busy parent, which the compiler hid from the live turn
and which later read as an orphan; to an idle parent it was admitted as if the
user had typed it.

Now notify_parent goes through steer (mid-turn) or prompt (idle) with
origin="worker", and the blocking wait returns on the first finished worker, on
a worker message and on a user message.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import core.extensions.orchestration as orch
from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state_v2 import _set_state


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(orch, "_AWAIT_POLL_S", 0.02)
    monkeypatch.setattr(settings, "goals_enabled", False)
    return fresh


def _meta(mid: int) -> dict:
    return json.loads(db.get_message(mid).get("metadata") or "{}")


def _worker(mgr, parent_id: str, state=sv2.S.PROCESSING) -> str:
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids.append(wid)
    w = mgr.get(wid)
    _set_state(w, state)
    w._turn_id = 1
    return wid


def _finish(mgr, wid: str) -> None:
    db.add_message(wid, "assistant", "done: the answer")
    _set_state(mgr.get(wid), sv2.S.IDLE_READY)


class _BusyParent:
    """A parent mid-turn: PROCESSING with a live task and a turn root."""

    def __init__(self, mgr):
        self.mgr = mgr
        self.parent_id = mgr.create_session(title="P")
        self.parent = mgr.get(self.parent_id)
        self.root = db.add_message(self.parent_id, "user", "do the work")
        self.parent.current_turn_user_msg_id = self.root
        self.hold = asyncio.Event()
        self.parent.task = asyncio.create_task(self.hold.wait())
        _set_state(self.parent, sv2.S.PROCESSING)

    async def close(self):
        self.hold.set()
        await self.parent.task


def _stub_turns(mgr) -> asyncio.Event:
    """Admit turns without running scout or a model."""
    started = asyncio.Event()

    async def runner(*args, **kwargs):
        return None

    async def run_agent_safe(session, message, system_prompt, **kwargs):
        started.set()

    mgr.set_agent_runner(runner)
    mgr._run_agent_safe = run_agent_safe
    return started


def _ctx(session_id: str) -> dict:
    return {"session_id": session_id, "_loop": asyncio.get_running_loop()}


def _notify(worker_id: str, message: str) -> "asyncio.Future":
    return asyncio.to_thread(orch.notify_parent, message, "", _ctx(worker_id))


def _start_await(parent_id: str, **kwargs) -> asyncio.Task:
    ctx = _ctx(parent_id)
    return asyncio.create_task(asyncio.to_thread(orch.await_workers, _context=ctx, **kwargs))


async def _still_waiting(task: asyncio.Task, seconds: float = 0.25) -> bool:
    await asyncio.sleep(seconds)
    return not task.done()


# ---------------------------------------------------------------------------
# notify_parent
# ---------------------------------------------------------------------------


async def test_mid_turn_notify_is_a_pending_worker_correction_the_compiler_shows(mgr):
    from core.context.compiler import compile_context

    busy = _BusyParent(mgr)
    wid = _worker(mgr, busy.parent_id)
    try:
        out = await _notify(wid, "stage 1 verified")
        assert out.startswith("Delivered"), out
        rows = [m for m in db.get_messages(busy.parent_id) if "stage 1 verified" in (m.get("content") or "")]
        assert len(rows) == 1
        row = rows[0]
        assert row["content"].startswith(f"[Worker {wid[:8]} notification]")
        meta = _meta(row["id"])
        assert meta["injected"] is True
        assert meta["delivery_status"] == "pending"
        assert meta["origin"] == "worker"
        assert busy.parent.worker_notify_seq == 1
        # A worker message is not the user's correction.
        assert busy.parent.user_steer_seq == 0

        payload = compile_context(busy.parent_id, turn_user_msg_id=busy.root)
        assert row["id"] in payload.delivered_message_ids
        assert "stage 1 verified" in str(payload.messages)

        # Once a model call consumed it, it is not an orphan for the next turn.
        db.set_message_delivery(busy.parent_id, [row["id"]], "consumed")
        assert row["id"] not in [o["id"] for o in mgr._find_db_orphans(busy.parent)]
    finally:
        await busy.close()


async def test_idle_notify_starts_a_turn_marked_as_the_workers(mgr):
    started = _stub_turns(mgr)
    parent_id = mgr.create_session(title="P")
    wid = _worker(mgr, parent_id)

    out = await _notify(wid, "found the file")

    assert "starts a new parent turn" in out, out
    row = next(m for m in db.get_messages(parent_id) if "found the file" in (m.get("content") or ""))
    assert _meta(row["id"])["delivery_kind"] == "worker"
    await asyncio.wait_for(started.wait(), 2)
    parent = mgr.get(parent_id)
    if parent.task is not None:
        await asyncio.wait({parent.task}, timeout=2)


async def test_notify_to_a_suspended_parent_queues_as_a_worker_message(mgr):
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    wid = _worker(mgr, parent_id)
    parent._watched_worker_ids.add(wid)
    _set_state(parent, sv2.S.AWAITING_WORKERS)

    out = await _notify(wid, "half way")

    assert out.startswith("Queued"), out
    assert sv2._current_state(parent) is sv2.S.AWAITING_WORKERS
    assert len(parent.pending_messages) == 1
    row = next(m for m in db.get_messages(parent_id) if "half way" in (m.get("content") or ""))
    assert _meta(row["id"])["delivery_kind"] == "worker"
    assert parent.worker_notify_seq == 1


async def test_notify_racing_the_end_of_the_parents_turn_is_queued_not_lost(mgr):
    """The parent read as mid-turn, but its task ended before steer took the
    lock: steer must not inject into a turn that no longer reads its rows. It
    falls through to prompt, which queues the message for the turn's drain."""
    _stub_turns(mgr)
    busy = _BusyParent(mgr)
    wid = _worker(mgr, busy.parent_id)
    await busy.close()  # task done; state still reads PROCESSING

    out = await _notify(wid, "late news")

    assert out.startswith("Queued"), out
    row = next(m for m in db.get_messages(busy.parent_id) if "late news" in (m.get("content") or ""))
    meta = _meta(row["id"])
    assert meta.get("delivery_kind") == "worker"
    assert not meta.get("injected")
    assert [e.msg_id for e in busy.parent.pending_messages] == [row["id"]]


async def test_a_refused_notify_says_so_and_does_not_wake_anyone(mgr):
    busy = _BusyParent(mgr)
    wid = _worker(mgr, busy.parent_id)
    busy.parent.cancel_requested = True
    try:
        out = await _notify(wid, "nobody listens")
        assert out.startswith("Refused"), out
        assert busy.parent.worker_notify_seq == 0
    finally:
        busy.parent.cancel_requested = False
        await busy.close()


# ---------------------------------------------------------------------------
# blocking await_workers
# ---------------------------------------------------------------------------


async def test_blocking_await_returns_on_the_first_finished_worker(mgr):
    busy = _BusyParent(mgr)
    w1, w2, w3 = (_worker(mgr, busy.parent_id) for _ in range(3))
    try:
        waiting = _start_await(busy.parent_id)
        assert await _still_waiting(waiting)
        _finish(mgr, w2)
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("[Partial: 1/3 done]"), out
        assert "2 worker(s) still running" in out
        # Running workers are not reported as having produced nothing.
        assert "NO OUTPUT" not in out
    finally:
        await busy.close()


async def test_a_second_await_with_one_already_done_waits_for_the_next(mgr):
    busy = _BusyParent(mgr)
    w1, w2, w3 = (_worker(mgr, busy.parent_id) for _ in range(3))
    _finish(mgr, w1)
    try:
        waiting = _start_await(busy.parent_id)
        assert await _still_waiting(waiting), "an already-finished worker must not end the wait again"
        _finish(mgr, w3)
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("[Partial: 2/3 done]"), out
    finally:
        await busy.close()


async def test_blocking_await_returns_when_a_worker_notifies(mgr):
    busy = _BusyParent(mgr)
    w1, w2 = (_worker(mgr, busy.parent_id) for _ in range(2))
    try:
        waiting = _start_await(busy.parent_id)
        assert await _still_waiting(waiting)
        assert busy.parent.blocking_await_active
        reply = await _notify(w1, "need a decision")
        assert "is woken for it" in reply, reply
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("[Partial: a worker sent a message; it is in your context]"), out
        assert not busy.parent.blocking_await_active
    finally:
        await busy.close()


async def test_blocking_await_returns_when_the_user_steers(mgr):
    busy = _BusyParent(mgr)
    for _ in range(2):
        _worker(mgr, busy.parent_id)
    try:
        waiting = _start_await(busy.parent_id)
        assert await _still_waiting(waiting)
        result = await mgr.steer(busy.parent_id, "stop and summarise", origin="user")
        assert result["status"] == "injected"
        assert _meta(result["message_id"])["origin"] == "user"
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("[Interrupted: the user sent a message]"), out
    finally:
        await busy.close()


async def test_min_done_keeps_its_meaning(mgr):
    busy = _BusyParent(mgr)
    w1, w2, w3 = (_worker(mgr, busy.parent_id) for _ in range(3))
    try:
        waiting = _start_await(busy.parent_id, min_done=2)
        _finish(mgr, w1)
        assert await _still_waiting(waiting), "min_done=2 must not return after one"
        _finish(mgr, w2)
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("[Partial: 2/3 done]"), out
    finally:
        await busy.close()


async def test_setting_off_waits_for_all(mgr, monkeypatch):
    monkeypatch.setattr(settings, "await_return_on_first", False, raising=False)
    busy = _BusyParent(mgr)
    w1, w2 = (_worker(mgr, busy.parent_id) for _ in range(2))
    try:
        waiting = _start_await(busy.parent_id)
        _finish(mgr, w1)
        assert await _still_waiting(waiting), "with the setting off the wait is for all"
        _finish(mgr, w2)
        out = await asyncio.wait_for(waiting, 5)
        assert not out.startswith("[Partial"), out
        assert out.startswith("Workers: 2/2 done"), out
    finally:
        await busy.close()


async def test_a_single_watched_worker_waits_for_it(mgr):
    busy = _BusyParent(mgr)
    w1 = _worker(mgr, busy.parent_id)
    try:
        waiting = _start_await(busy.parent_id)
        assert await _still_waiting(waiting)
        _finish(mgr, w1)
        out = await asyncio.wait_for(waiting, 5)
        assert out.startswith("Workers: 1/1 done"), out
    finally:
        await busy.close()


# ---------------------------------------------------------------------------
# A message that landed while the model was writing the await call
# ---------------------------------------------------------------------------


def _inject(parent_id: str, content: str, origin: str, status: str = "pending") -> int:
    meta = {"injected": True, "delivery_kind": "correction", "delivery_status": status, "origin": origin}
    return db.add_message(parent_id, "user", content, metadata=json.dumps(meta))


async def test_an_unread_worker_message_from_before_the_call_returns_at_once(mgr):
    busy = _BusyParent(mgr)
    for _ in range(2):
        _worker(mgr, busy.parent_id)
    _inject(busy.parent_id, "[Worker abcd1234 notification]\nlook", "worker")
    try:
        out = await asyncio.wait_for(_start_await(busy.parent_id), 5)
        assert out.startswith("[Partial: a worker sent a message"), out
    finally:
        await busy.close()


async def test_an_unread_user_message_from_before_the_call_returns_at_once(mgr):
    busy = _BusyParent(mgr)
    for _ in range(2):
        _worker(mgr, busy.parent_id)
    _inject(busy.parent_id, "[Worker abcd1234 notification]\nlook", "worker")
    _inject(busy.parent_id, "stop", "user")
    try:
        out = await asyncio.wait_for(_start_await(busy.parent_id), 5)
        assert out.startswith("[Interrupted: the user sent a message]"), out
    finally:
        await busy.close()


async def test_a_message_already_read_does_not_end_the_wait(mgr):
    busy = _BusyParent(mgr)
    for _ in range(2):
        _worker(mgr, busy.parent_id)
    _inject(busy.parent_id, "stop", "user", status="consumed")
    try:
        assert await _still_waiting(_start_await(busy.parent_id))
    finally:
        await busy.close()


async def test_a_user_message_is_not_folded_into_a_queued_worker_notification(mgr):
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    wid = _worker(mgr, parent_id)
    # Mid-turn: a person's message to a PARKED parent now runs at once as an
    # interjection (2026-12-07), so the fold question only arises while busy.
    _set_state(parent, sv2.S.PROCESSING)
    await _notify(wid, "half way")
    note_id = parent.pending_messages[0].msg_id

    admission = await mgr.prompt(parent_id, "and also this")

    assert admission.outcome == "queued", admission
    assert "and also this" not in db.get_message(note_id)["content"]
    assert len(parent.pending_messages) == 2
