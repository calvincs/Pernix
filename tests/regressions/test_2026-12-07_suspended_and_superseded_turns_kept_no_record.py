"""Regression — 2026-12-07, two gaps carried over from the removed LLM grade.

Both were filed against the old grader and re-checked against the
deterministic turn close that replaced it.

a. A turn suspended on the user. The leg that ends in ask_user parks in
   AWAITING_USER, never reaches the post-turn hooks and writes no outcome
   row: there is no outcome yet. The answer starts a fresh TurnState, and
   the turn that finishes does write a row. The gap that was real: the row
   held only the tools the answer leg ran, so every tool call (and failure)
   made before the question was missing from the task's record.

b. A queued user message. _run_post_hooks returned as soon as real work was
   queued behind the turn, so the turn got no distill request, no worker
   checks (a worker's result header was never written) and no outcome row.
   That was a fair trade while the hooks ended in a model call. None of the
   three waits on a model now.

Pinned here: the resumed task writes one outcome row that covers both legs,
and a superseded turn is still recorded while the title call and the check
retry stay out of the queued message's way.
"""

from __future__ import annotations

import json

import pytest

from core.checks import CheckResult
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state import AgentSession, PendingMessage

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)

    async def runner(*args, **kwargs):
        return None

    fresh.set_agent_runner(runner)
    return fresh


def _payloads(sid: str) -> list[dict]:
    return [json.loads(p["payload_json"]) for p in db.list_post_mortems(session_id=sid)]


# --- a. suspended on the user ------------------------------------------------


async def test_a_task_suspended_on_the_user_gets_one_row_covering_both_legs(mgr, monkeypatch):
    legs: list[str] = []

    async def two_leg_task(session, message, **kwargs):
        legs.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        if len(legs) == 1:
            session.turn.tool_summary["file_read"] = {"calls": 2, "failures": 1}
            db.add_message(session.session_id, "assistant", "Which file do you mean?")
            sv2.transition(session, S.AWAITING_USER, "ask-user")
            return
        entry = session.turn.tool_summary.setdefault("file_write", {"calls": 0, "failures": 0})
        entry["calls"] += 1
        db.add_message(session.session_id, "assistant", "Written.")
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", two_leg_task)
    sid = mgr.create_session(title="Named")
    session = mgr.get(sid)

    await mgr.prompt(sid, "tidy the notes file")
    await session.task
    assert sv2._current_state(session) is S.AWAITING_USER
    assert db.list_post_mortems(session_id=sid) == [], "a suspended leg has no outcome yet"

    admission = await mgr.prompt(sid, "the second one")
    await session.task
    assert sv2._current_state(session) is S.IDLE_READY

    rows = _payloads(sid)
    assert len(rows) == 1, "the task that resumed and finished has its outcome row"
    assert rows[0]["turn_user_msg_id"] == admission.msg_id
    assert rows[0]["tool_summary"]["file_write"]["calls"] == 1
    assert rows[0]["tool_summary"]["file_read"] == {
        "calls": 2,
        "failures": 1,
    }, "the tools run before the question belong to the same task"


async def test_a_fresh_turn_does_not_inherit_the_previous_turns_tools(mgr, monkeypatch):
    async def one_tool_turn(session, message, **kwargs):
        sv2.transition(session, S.PROCESSING, "scout-done")
        entry = session.turn.tool_summary.setdefault("shell", {"calls": 0, "failures": 0})
        entry["calls"] += 1
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_tool_turn)
    sid = mgr.create_session(title="Named")
    session = mgr.get(sid)
    for text in ("first request", "second request"):
        await mgr.prompt(sid, text)
        await session.task

    assert [p["tool_summary"]["shell"]["calls"] for p in _payloads(sid)] == [1, 1]


# --- b. a queued user message ------------------------------------------------


def _finalizing_turn(mgr, **create) -> tuple[str, AgentSession, int]:
    sid = mgr.create_session(title="New session", **create)
    session = mgr.get(sid)
    uid = db.add_message(sid, "user", "do the task")
    db.add_message(sid, "assistant", "Done.")
    session.current_turn_user_msg_id = uid
    session.termination_reason = "complete"
    sv2.transition(session, S.SCOUTING, "prompt-arrived")
    sv2.transition(session, S.PROCESSING, "scout-done")
    sv2.transition(session, S.FINALIZING, "loop-complete")
    return sid, session, uid


def _queue_user_message(session: AgentSession) -> None:
    queued = db.add_message(session.session_id, "user", "and one more thing")
    session.pending_messages.append(PendingMessage("and one more thing", "", True, 0.0, queued))


async def test_a_queued_user_message_no_longer_costs_the_turn_its_record(mgr, monkeypatch):
    distill: list[str] = []
    titled: list[str] = []
    monkeypatch.setattr(hooks, "_schedule_distill", lambda sid, *a, **k: distill.append(sid))

    async def _title(session_id, emit=None):
        titled.append(session_id)

    monkeypatch.setattr(hooks, "_auto_title", _title)
    sid, session, uid = _finalizing_turn(mgr)
    _queue_user_message(session)

    await mgr._run_post_hooks(session)

    rows = _payloads(sid)
    assert len(rows) == 1 and rows[0]["turn_user_msg_id"] == uid, "the turn close ran"
    assert distill == [sid], "distill was scheduled"
    assert titled == [], "the title model call does not hold up the queued message"


async def test_a_superseded_worker_turn_runs_its_checks_but_is_not_retried(mgr, monkeypatch):
    monkeypatch.setattr("config.settings.worker_checks_enabled", True)
    ran: list[str] = []

    async def _checks(session_id, session_obj, gate_results, out=None):
        ran.append(session_id)
        return [
            CheckResult(name="deliverable_missing", command="", passed=False, output_tail="report.md was not written")
        ]

    monkeypatch.setattr(hooks, "_run_worker_checks", _checks)
    parent = mgr.create_session(title="Parent")
    sid, session, _ = _finalizing_turn(mgr, session_type="worker", parent_session_id=parent)
    _queue_user_message(session)

    await mgr._run_post_hooks(session)

    assert ran == [sid], "the worker checks ran"
    pms = db.list_post_mortems(session_id=sid)
    assert len(pms) == 1 and pms[0]["verdict"] == "retry", "the failing check is on the record"
    assert session.turn.reflect_retry_requested is False and session.turn.reflect_count == 0
    notices = [m["content"] for m in db.get_messages(sid) if m["role"] == "notice"]
    assert any("pre-empted the retry" in n for n in notices)


async def test_without_queued_work_the_full_hooks_still_run(mgr, monkeypatch):
    titled: list[str] = []

    async def _title(session_id, emit=None):
        titled.append(session_id)

    monkeypatch.setattr(hooks, "_auto_title", _title)
    sid, session, _ = _finalizing_turn(mgr)

    await mgr._run_post_hooks(session)

    assert titled == [sid]
    assert len(db.list_post_mortems(session_id=sid)) == 1
