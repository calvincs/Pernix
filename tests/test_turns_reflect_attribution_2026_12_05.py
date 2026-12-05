"""A deferred reflect verdict shows under the turn it graded (2026-12-05).

The timeline places rows by time window. A deferred grade is written
minutes after its turn, often while a later turn runs, so its verdict
appeared under that later turn. The grade now records the turn it graded,
and the turn builder uses that instead of the window.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from core.reflect import ReflectResult
from db import models as db
from sessions.hooks import _DeferredGrade, _run_deferred_reflect
from sessions.state import AgentSession

T0 = 1_760_000_000_000
SECOND = 1000


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


def _msg(sid, role, ms, content=""):
    mid = db.add_message(sid, role, content)
    with db.connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (_iso(ms), mid))
    return mid


def _turn(sid, turn_id, start):
    _msg(sid, "user", start - 2, f"ask {turn_id}")
    db.add_state_log(
        sid,
        turn_id=turn_id,
        from_state="idle_ready",
        to_state="processing",
        reason="prompt-arrived",
        timestamp_ms=start,
    )
    _msg(sid, "assistant", start + SECOND, f"answer {turn_id}")
    db.add_state_log(
        sid,
        turn_id=turn_id,
        from_state="processing",
        to_state="idle_ready",
        reason="turn-complete",
        timestamp_ms=start + 10 * SECOND,
    )


def _three_turns():
    sid = db.create_session(title="Timeline")
    for n in (1, 2, 3):
        _turn(sid, n, T0 + (n - 1) * 300 * SECOND)
    return sid


def _verdicts(page):
    return {t["turn_id"]: [r.get("verdict") for r in t.get("reflect") or []] for t in page["turns"]}


def test_a_late_grade_lands_on_the_turn_it_graded():
    sid = _three_turns()
    during_turn3 = T0 + 600 * SECOND + 5 * SECOND
    _msg(sid, "reflect", during_turn3, json.dumps({"verdict": "retry", "graded_turn_id": 1}))

    verdicts = _verdicts(db.get_turns(sid))

    assert verdicts[1] == ["retry"]
    assert verdicts[3] == []


def test_a_grade_without_the_field_keeps_the_time_window():
    sid = _three_turns()
    during_turn3 = T0 + 600 * SECOND + 5 * SECOND
    _msg(sid, "reflect", during_turn3, json.dumps({"verdict": "pass"}))

    verdicts = _verdicts(db.get_turns(sid))

    assert verdicts[3] == ["pass"]
    assert verdicts[1] == []


def test_a_grade_for_a_turn_off_the_page_is_not_shown_on_it():
    sid = _three_turns()
    during_turn3 = T0 + 600 * SECOND + 5 * SECOND
    _msg(sid, "reflect", during_turn3, json.dumps({"verdict": "retry", "graded_turn_id": 1}))

    page = db.get_turns(sid, limit=2)

    assert [t["turn_id"] for t in page["turns"]] == [3, 2]
    assert all(not t.get("reflect") for t in page["turns"])


async def test_the_deferred_grade_records_the_turn_it_graded(monkeypatch):
    async def _reflect(*a, **kw):
        return ReflectResult(verdict="pass", reasoning="fine")

    async def _no_lessons(*a, **kw):
        return ""

    monkeypatch.setattr("core.reflect.reflect_on_session", _reflect)
    monkeypatch.setattr("sessions.hooks._recall_lesson_evidence", _no_lessons)
    sid = db.create_session(title="Graded")
    db.add_message(sid, "user", "do it")
    session_obj = AgentSession(session_id=sid)
    snap = _DeferredGrade(session_id=sid, ticket=1, turn_id=7, turn_user_msg_id=None, attempt=1)

    await _run_deferred_reflect(session_obj, snap)

    rows = [m for m in db.get_messages(sid) if m["role"] == "reflect"]
    assert json.loads(rows[-1]["content"])["graded_turn_id"] == 7
