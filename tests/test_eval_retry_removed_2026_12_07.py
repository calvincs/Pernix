"""The eval-retry loop is gone (2026-12-07).

The feature-eval judge that requested these retries was removed in the
2026-10 prune and the gate runner in 2026-12; nothing could set the request
flag any more, but the turn loop, the turn state, the state machine and the
client still carried the path. Pinned here: the path is gone on every side,
the one remaining retry still works through the same channel, and state-log
rows an older build wrote are still readable.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

from db import models as db
from sessions import state_v2 as sv2
from sessions.state import TurnState

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_the_turn_state_has_no_eval_fields():
    names = {f.name for f in dataclasses.fields(TurnState)}
    assert not {n for n in names if n.startswith("eval")}
    assert {"retry_count", "retry_lessons", "retry_requested"} <= names


def test_the_state_machine_has_one_retry_edge():
    S = sv2.SessionStateV2
    retry_edges = {
        reason for (state, reason), to in sv2.TRANSITIONS.items() if state == S.FINALIZING and to == S.SCOUTING
    }
    # check-retry, plus its pre-3.5.2 name for old state-log rows.
    assert retry_edges == {"check-retry", "reflect-retry"}
    assert sv2._RETRY_REASONS == frozenset({"check-retry", "reflect-retry"})


def test_the_manager_and_the_client_carry_no_eval_retry_path():
    manager = (REPO_ROOT / "sessions" / "manager.py").read_text()
    assert "eval_retry" not in manager and "eval-retry" not in manager and "_EVAL_MAX_RETRIES" not in manager
    assert "eval_feedback" not in manager
    for name in ("sse.js", "app.js"):
        src = (REPO_ROOT / "static" / "js" / name).read_text()
        for event in ("eval.start", "eval.pass", "eval.done", "eval.retry", "eval.exhausted"):
            assert f"'{event}'" not in src, (name, event)


def test_the_retry_directive_is_the_worker_check_lessons():
    from sessions.manager import SessionManager, _build_retry_directive

    mgr = SessionManager()
    session = mgr.get(mgr.create_session(title="t"))
    assert _build_retry_directive(session) == ""
    session.turn.retry_lessons = "  the named output file was never written \n"
    assert _build_retry_directive(session) == "the named output file was never written"


def test_a_state_log_row_from_an_older_build_still_reads():
    """The eval_count column stays in the table (retired, default 0). A row
    with an eval-retry reason written before the removal is still returned
    by the readers."""
    from db.database import connect_sessions

    sid = db.create_session(title="old")
    db.add_state_log(
        sid, turn_id=1, from_state="idle_ready", to_state="scouting", reason="prompt-arrived", timestamp_ms=1000
    )
    with connect_sessions() as conn:
        conn.execute(
            "INSERT INTO session_state_log (session_id, turn_id, retry_index, from_state, to_state, reason, "
            "eval_count, timestamp_ms) VALUES (?, 1, 1, 'finalizing', 'scouting', 'eval-retry', 1, 2000)",
            (sid,),
        )
    db.add_state_log(
        sid,
        turn_id=1,
        retry_index=1,
        from_state="finalizing",
        to_state="idle_ready",
        reason="turn-complete",
        timestamp_ms=3000,
    )
    rows = db.get_state_log(sid)
    assert [r["reason"] for r in rows] == ["prompt-arrived", "eval-retry", "turn-complete"]
    (turn,) = db.get_turns(sid)["turns"]
    assert turn["retry_index"] == 1 and "eval_count" not in turn
