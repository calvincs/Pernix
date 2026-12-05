"""Reflect's "next user message" is what a person wrote after the turn: not a
correction typed during it, not a worker notice, not a harness resume row."""

import json

from db import models as db
from sessions.hooks import _DeferredGrade, _next_user_message, _row_origin, _turn_root_origin


def _snap(sid, first, last):
    return _DeferredGrade(session_id=sid, ticket=1, turn_id=1, turn_user_msg_id=first, attempt=1, turn_last_msg_id=last)


def _turn():
    sid = db.create_session(title="next message")
    root = db.add_message(sid, "user", "build the report")
    db.add_message(
        sid,
        "user",
        "use the csv, not the json",
        metadata=json.dumps({"injected": True, "delivery_kind": "correction"}),
    )
    last = db.add_message(sid, "assistant", "done, report written")
    return sid, root, last


def test_mid_turn_correction_is_not_the_reply():
    sid, root, last = _turn()
    assert _next_user_message(_snap(sid, root, last)) == ""


def test_worker_notification_is_not_the_reply():
    sid, root, last = _turn()
    db.add_message(
        sid, "user", "[Worker abc123 finished] summary ready", metadata=json.dumps({"delivery_kind": "worker"})
    )
    db.add_message(sid, "user", "[Worker def456 finished] old-style row without metadata")
    assert _next_user_message(_snap(sid, root, last)) == ""


def test_the_real_next_message_is_returned():
    sid, root, last = _turn()
    db.add_message(sid, "user", "[Worker abc123 finished] summary ready", metadata=json.dumps({"origin": "worker"}))
    db.add_message(sid, "user", "thanks, now add a chart")
    assert _next_user_message(_snap(sid, root, last)) == "thanks, now add a chart"


def test_no_next_message_is_empty():
    sid, root, last = _turn()
    assert _next_user_message(_snap(sid, root, last)) == ""


def test_root_origin():
    sid = db.create_session(title="origin")
    w = db.add_message(sid, "user", "[Worker abc finished] x", metadata=json.dumps({"delivery_kind": "worker"}))
    u = db.add_message(sid, "user", "hello", metadata=json.dumps({"delivery_kind": "user"}))
    s = db.add_message(sid, "user", "nightly job", metadata=json.dumps({"delivery_kind": "scheduled"}))
    assert _turn_root_origin(_snap(sid, w, w)) == "worker"
    assert _turn_root_origin(_snap(sid, u, u)) == "user"
    assert _turn_root_origin(_snap(sid, s, s)) == "scheduled"
    assert _row_origin({"content": "plain", "metadata": None}) == "user"


async def test_no_reply_notification_for_a_worker_started_turn(monkeypatch):
    from core.reflect import ReflectResult
    from sessions.hooks import _run_deferred_reflect
    from sessions.state import AgentSession

    async def _reflect(*a, **kw):
        return ReflectResult(verdict="retry", reasoning="incomplete")

    async def _no_lessons(*a, **kw):
        return ""

    sent = []
    monkeypatch.setattr("core.reflect.reflect_on_session", _reflect)
    monkeypatch.setattr("sessions.hooks._recall_lesson_evidence", _no_lessons)
    monkeypatch.setattr("sessions.hooks._deferred_verdict_notification", lambda *a, **k: sent.append(a))
    sid = db.create_session(title="worker root")
    w = db.add_message(sid, "user", "[Worker abc finished] x", metadata=json.dumps({"delivery_kind": "worker"}))
    last = db.add_message(sid, "assistant", "noted")
    await _run_deferred_reflect(AgentSession(session_id=sid), _snap(sid, w, last))
    assert sent == []
    row = json.loads([m for m in db.get_messages(sid) if m["role"] == "reflect"][-1]["content"])
    assert row["root_origin"] == "worker"

    sid2 = db.create_session(title="user root")
    u = db.add_message(sid2, "user", "do it")
    last2 = db.add_message(sid2, "assistant", "partly")
    await _run_deferred_reflect(AgentSession(session_id=sid2), _snap(sid2, u, last2))
    assert len(sent) == 1


def test_queued_correction_and_answer_count_as_the_user():
    assert _row_origin({"content": "fix x", "metadata": json.dumps({"delivery_kind": "correction"})}) == "user"
    assert _row_origin({"content": "yes", "metadata": json.dumps({"delivery_kind": "answer"})}) == "user"
    injected = json.dumps({"injected": True, "delivery_kind": "correction"})
    assert _row_origin({"content": "fix x", "metadata": injected}) == "correction"
