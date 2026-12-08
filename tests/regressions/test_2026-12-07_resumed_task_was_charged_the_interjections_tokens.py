"""Regression — 2026-12-07: a resumed task's record was charged the interjection's tokens.

A task that parks on its workers and resumes writes one record, with
turn_metrics counted from the first leg's user row to the end of the last
leg. A user message that interjects while the task is parked runs as its own
turn, with its own record, inside that span. Its model calls were counted
twice: in its own record and again in the resumed task's.

Pinned here: the interjection's user row is marked, and the task's window
leaves out everything from a marked row to the row that starts the next leg.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from config import settings
from core.turn_close import close_turn
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state_v2 import _set_state

S = sv2.SessionStateV2


def _stamp_msg(mid: int, iso: str) -> None:
    with db.connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at=? WHERE id=?", (iso, mid))


def _usage(sid: str, total: int, at: str) -> None:
    db.add_token_usage(session_id=sid, model="m", total_tokens=total)
    with db.connect_sessions() as conn:
        conn.execute(
            "UPDATE token_usage SET created_at=? WHERE id=(SELECT MAX(id) FROM token_usage WHERE session_id=?)",
            (at, sid),
        )


def _metrics(sid: str, index: int = 0) -> dict:
    return json.loads(db.list_post_mortems(session_id=sid)[index]["payload_json"])["turn_metrics"]


def _park_interject_resume(sid: str, *, mark: bool = True) -> tuple[int, int, int]:
    root = db.add_message(sid, "user", "fan the work out")
    _stamp_msg(root, "2026-01-01T09:50:00+00:00")
    _usage(sid, 500, "2026-01-01 09:51:00")  # leg 1, then parked
    ask = db.add_message(sid, "user", "status?")
    _stamp_msg(ask, "2026-01-01T09:54:00+00:00")
    if mark:
        db.mark_message_interjection(sid, ask)
    _usage(sid, 7000, "2026-01-01 09:54:10")  # the interjection's own calls
    _usage(sid, 3000, "2026-01-01 09:54:40")
    resume = db.add_message(sid, "user", "[Watched workers have completed — 2 to read, 0 still running, 2 total]")
    _stamp_msg(resume, "2026-01-01T09:59:00+00:00")
    _usage(sid, 40, "2026-01-01 09:59:30")
    _usage(sid, 60, "2026-01-01 10:01:00")
    return root, ask, resume


def test_the_resumed_task_leaves_the_interjection_out():
    sid = db.create_session(title="t")
    root, ask, resume = _park_interject_resume(sid)

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=root, legs=2)
    tm = _metrics(sid)
    assert tm["tokens"] == 600, "500 for the first leg, 100 for the resume leg"
    assert tm["llm_calls"] == 3


def test_the_interjection_keeps_its_own_tokens_in_its_own_record():
    sid = db.create_session(title="t")
    root, ask, resume = _park_interject_resume(sid)

    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=ask)
    tm = _metrics(sid)
    assert tm["tokens"] == 10_000 and tm["llm_calls"] == 2


def test_two_interjections_and_a_correction_are_all_left_out():
    sid = db.create_session(title="t")
    root = db.add_message(sid, "user", "fan the work out")
    _stamp_msg(root, "2026-01-01T09:50:00+00:00")
    _usage(sid, 500, "2026-01-01 09:51:00")
    first = db.add_message(sid, "user", "status?")
    _stamp_msg(first, "2026-01-01T09:54:00+00:00")
    db.mark_message_interjection(sid, first)
    _usage(sid, 1000, "2026-01-01 09:54:10")
    fix = db.add_message(
        sid, "user", "shorter please", metadata=json.dumps({"injected": True, "delivery_kind": "correction"})
    )
    _stamp_msg(fix, "2026-01-01T09:54:20+00:00")
    _usage(sid, 2000, "2026-01-01 09:54:30")
    queued = db.add_message(
        sid, "user", "nightly report", metadata=json.dumps({"delivery_kind": "scheduled", "delivery_status": "pending"})
    )
    _stamp_msg(queued, "2026-01-01T09:55:00+00:00")  # waits for the resume: starts no turn here
    second = db.add_message(sid, "user", "and now?")
    _stamp_msg(second, "2026-01-01T09:56:00+00:00")
    db.mark_message_interjection(sid, second)
    _usage(sid, 4000, "2026-01-01 09:56:10")
    resume = db.add_message(sid, "user", "[Watched workers have completed — 1 to read, 0 still running, 1 total]")
    _stamp_msg(resume, "2026-01-01T09:59:00+00:00")
    _usage(sid, 100, "2026-01-01 09:59:30")

    assert db.interjection_windows(sid, root, resume) == [("2026-01-01T09:54:00+00:00", "2026-01-01T09:59:00+00:00")]
    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=root, legs=2)
    tm = _metrics(sid)
    assert tm["tokens"] == 600 and tm["llm_calls"] == 2


def test_a_task_with_no_interjection_is_counted_as_before():
    sid = db.create_session(title="t")
    root = db.add_message(sid, "user", "fan the work out")
    _stamp_msg(root, "2026-01-01T09:50:00+00:00")
    _usage(sid, 500, "2026-01-01 09:51:00")
    resume = db.add_message(sid, "user", "[Watched workers have completed — 2 to read, 0 still running, 2 total]")
    _stamp_msg(resume, "2026-01-01T09:59:00+00:00")
    _usage(sid, 100, "2026-01-01 09:59:30")

    assert db.interjection_windows(sid, root, resume) == []
    close_turn(sid, attempt=1, gate_results=[], turn_user_msg_id=resume, metrics_root_msg_id=root, legs=2)
    assert _metrics(sid)["tokens"] == 600


# --- the manager marks the row -------------------------------------------------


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


async def test_an_interjection_turn_marks_its_user_row_and_a_plain_turn_does_not(mgr, monkeypatch):
    async def one_leg(session, message, **kwargs):
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)

    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    await mgr.prompt(pid, "plain question")
    await parent.task

    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
    w = mgr.get(wid)
    w._turn_id = 1
    _set_state(w, S.PROCESSING)
    parent.worker_ids = [wid]
    parent._watched_worker_ids = {wid}
    _set_state(parent, S.AWAITING_WORKERS)
    await mgr.prompt(pid, "status?")
    await parent.task
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not mgr._detached_tasks:
            break

    marks = {
        m["content"]: bool(json.loads(m.get("metadata") or "{}").get("interjection"))
        for m in db.get_messages(pid, last=100)
        if m["role"] == "user"
    }
    assert marks == {"plain question": False, "status?": True}
