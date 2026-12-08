"""The session clock no longer ends a turn; goal budgets still do.

The per-session LLM clock (off by default) once ended long turns as
budget_exhausted, and a web of top-ups grew around it: every worker spawn,
revive, long tool call, RLM run, compaction, round renewal and goal
continuation bought it more time. The clock is gone, and with it every one of
those callers. What it shared with goal budgets stays: a goal whose time or
token budget is spent still ends the turn as budget_exhausted, maps to the
BUDGET_EXHAUSTED termination, and still leaves the goal notice.
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from db import models as db

ROOT = Path(__file__).resolve().parents[2]

# The files that used to top up, reset or check the clock.
CALLERS = (
    "sessions/manager.py",
    "core/agent.py",
    "core/tools/executor.py",
    "core/extensions/rlm/__init__.py",
    "core/extensions/orchestration/__init__.py",
    "core/context/compaction.py",
)
CLOCK_API = re.compile(
    r"extend_session_budget|ensure_session_budget|renew_phase_budget|phase_budget_ceiling"
    r"|reset_session_budget|session_seconds_remaining|LLMSessionTimeoutError|llm_session_timeout"
)


@pytest.mark.parametrize("rel", CALLERS)
def test_no_caller_touches_the_session_clock(rel):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert CLOCK_API.findall(text) == []


def test_the_session_clock_notice_is_gone():
    from core import notices

    assert "sessions.timeout" not in notices.CATEGORIES
    assert "sessions.goal_budget" in notices.CATEGORIES


async def test_a_stream_error_is_an_error_whatever_its_text():
    """The soft-landing branch read the clock's error text and called the turn
    budget_exhausted. A stream error is now an error."""
    from core.agent import _end_turn_on_stream_error

    events: list[dict] = []
    session = SimpleNamespace(session_type="worker", emit_event=events.append, error=None, termination_reason="")
    await _end_turn_on_stream_error(
        session=session,
        session_id="no-such-session",
        error="Session x has exceeded the 1800s LLM time limit",
        partial_content="",
        save_turn_msg=None,
    )
    assert session.termination_reason == "error"
    assert [e["type"] for e in events] == ["stream.error"]


@pytest.fixture
def goal_session(monkeypatch):
    monkeypatch.setattr("config.settings.goals_enabled", True)
    from sessions.manager import SessionManager

    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    sid = mgr.create_session(title="timed goal")
    gid = db.create_goal(sid, "a goal with a one-second time budget", time_budget_s=1, continuation_budget=5)
    with db.connect_sessions() as conn:
        conn.execute("UPDATE session_goals SET started_at = ? WHERE id = ?", ("2020-01-01T00:00:00+00:00", gid))
    session = mgr.get(sid)
    session.active_goal_id = gid
    session.pause_event.set()
    return mgr, session, gid


async def test_a_spent_goal_time_budget_still_ends_the_turn_budget_exhausted(goal_session):
    from core.agent import _pre_round_gate
    from sessions import manager as manager_mod
    from sessions import state_v2 as sv2

    _mgr, session, _gid = goal_session
    events: list[dict] = []
    session.emit_event = events.append
    assert await _pre_round_gate(session, session.session_id, 3) == "break"
    assert session.termination_reason == "budget_exhausted"
    assert any(e.get("type") == "goal.budget_exceeded" for e in events)
    assert manager_mod._map_termination_to_v2_reason("budget_exhausted")[1] is sv2.TerminationReason.BUDGET_EXHAUSTED


def test_a_spent_goal_time_budget_still_leaves_the_goal_notice(goal_session, monkeypatch):
    from sessions import state_v2 as sv2
    from sessions.manager import SessionManager

    mgr, session, gid = goal_session
    monkeypatch.setattr(sv2, "_current_state", lambda s: sv2.SessionStateV2.FINALIZING)
    notified: list[dict] = []
    monkeypatch.setattr("db.models.add_notification", lambda **k: notified.append(k) or "nid")
    fake = SimpleNamespace(
        session_id=session.session_id,
        session_type="normal",
        termination_reason="budget_exhausted",
        pending_messages=deque(),
        emit_event=lambda e: None,
    )
    asyncio.run(SessionManager._maybe_enqueue_goal_continuation(mgr, fake))
    assert not fake.pending_messages
    assert db.get_goal(gid)["status"] == "budget_limited"
    assert notified and "time budget spent" in notified[0]["body"]
