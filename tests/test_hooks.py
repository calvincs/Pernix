"""Tests for sessions/hooks.py: strip_thinking, auto_title, distill, reflect, evaluate."""

import asyncio
import json

import pytest

from core.llm.types import ChatResponse, TokenUsage
from sessions.hooks import (
    _auto_title,
    _cleanup_stale_questions,
    _maybe_distill,
    _strip_thinking,
    run_post_task_hooks,
)

# ---------------------------------------------------------------------------
# _strip_thinking
# ---------------------------------------------------------------------------


def test_strip_thinking_no_tags():
    text = "This is a normal response."
    assert _strip_thinking(text) == text


def test_strip_thinking_removes_think_block():
    text = "<think>I need to figure this out...</think>The actual answer."
    result = _strip_thinking(text)
    assert "<think>" not in result
    assert "The actual answer." in result


def test_strip_thinking_multiline():
    text = "<think>\nMultiple lines\nof reasoning\n</think>Final response."
    result = _strip_thinking(text)
    assert "<think>" not in result
    assert "Final response." in result


def test_strip_thinking_title_prefix():
    text = "Some preamble\nTITLE: Clean title\nSUBTITLE: sub"
    result = _strip_thinking(text)
    assert result.startswith("TITLE:")
    assert "preamble" not in result


# ---------------------------------------------------------------------------
# _cleanup_stale_questions
# ---------------------------------------------------------------------------


async def test_cleanup_stale_questions_no_questions():
    from db import models as db

    sid = db.create_session(title="Test")
    db.add_message(sid, "user", "hello")
    # No questions → should be a no-op
    await _cleanup_stale_questions(sid)


async def test_cleanup_stale_questions_cleans_old():
    import time

    from db import models as db

    sid = db.create_session(title="Cleanup")

    # Add question, then add user message after it
    qid = db.add_question(sid, "Press Y to continue?")
    # Wait briefly then add user message
    db.add_message(sid, "user", "Let's continue", latency_ms=None)
    db.add_message(sid, "assistant", "Ok!")

    await _cleanup_stale_questions(sid)
    # Question should be cleaned since a user message came after it
    remaining = db.get_questions(sid)
    assert len(remaining) == 0


# ---------------------------------------------------------------------------
# _auto_title
# ---------------------------------------------------------------------------


async def test_auto_title_no_messages():
    from db import models as db

    sid = db.create_session(title="New session")
    # No messages → should not change title
    await _auto_title(sid)
    s = db.get_session(sid)
    assert s["title"] == "New session"


async def test_auto_title_sets_title(mock_llm_client):
    from db import models as db

    sid = db.create_session(title="New session")
    db.add_message(sid, "user", "Help me fix the login bug")
    db.add_message(sid, "assistant", "I'll look at the authentication code.")

    mock_llm_client.responses = [
        ChatResponse(
            content="TITLE: Fix Login Bug\nSUBTITLE: auth debugging",
            tool_calls=None,
            usage=TokenUsage(10, 5, 15),
            model="test",
            provider="fake",
            finish_reason="stop",
        )
    ]

    events = []
    await _auto_title(sid, emit=events.append)
    s = db.get_session(sid)
    assert s["title"] == "Fix Login Bug"
    assert s.get("subtitle") == "auth debugging"
    assert any(e.get("type") == "session.title" for e in events)


async def test_auto_title_handles_llm_failure(mock_llm_client):
    from db import models as db

    sid = db.create_session(title="New session")
    db.add_message(sid, "user", "Hello")

    async def failing_chat(*args, **kwargs):
        raise ConnectionError("LLM down")

    mock_llm_client.chat = failing_chat

    # Should not raise — just log a warning
    await _auto_title(sid)


# ---------------------------------------------------------------------------
# _maybe_distill
# ---------------------------------------------------------------------------


async def test_maybe_distill_skips_few_messages(monkeypatch):
    from db import models as db

    monkeypatch.setattr("config.settings.memory_recall", True)
    sid = db.create_session()
    db.add_message(sid, "user", "hi")
    db.add_message(sid, "assistant", "hello")
    session = db.get_session(sid)
    # Only 2 messages — below threshold (need 4)
    # Should be a no-op (no distill call)
    await _maybe_distill(sid, session)


async def test_maybe_distill_skips_if_disabled(monkeypatch):
    from db import models as db

    monkeypatch.setattr("config.settings.memory_recall", False)
    sid = db.create_session()
    for _ in range(10):
        db.add_message(sid, "user", "message " * 50)
        db.add_message(sid, "assistant", "response " * 50)
    session = db.get_session(sid)
    # Even with enough messages, disabled → no distillation
    await _maybe_distill(sid, session)


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Turn close: no model grades the turn
# ---------------------------------------------------------------------------


def _turn(title="Turn"):
    from db import models as db

    sid = db.create_session(title=title)
    uid = db.add_message(sid, "user", "Fix the login bug")
    meta = json.dumps({"parent_user_msg_id": uid})
    db.add_message(sid, "assistant", "Fixed it in auth.py", metadata=meta)
    db.add_message(sid, "tool", "file written", metadata=meta)
    return sid, uid


@pytest.mark.parametrize("session_type", ["normal", "worker", "cron"])
async def test_a_finished_turn_makes_no_reflect_llm_call(mock_llm_client, monkeypatch, session_type):
    from db import models as db
    from db.database import connect_sessions
    from sessions.state import AgentSession

    monkeypatch.setattr("sessions.hooks._schedule_distill", lambda *a, **k: None)
    sid, uid = _turn()
    db.update_session(sid, session_type=session_type)
    obj = AgentSession(session_id=sid)
    obj.current_turn_user_msg_id = uid
    obj.termination_reason = "complete"
    await run_post_task_hooks(sid, session_obj=obj)
    await asyncio.sleep(0)
    assert mock_llm_client.call_count == 0
    with connect_sessions() as conn:
        n = conn.execute("SELECT COUNT(*) FROM token_usage WHERE source = 'reflect'").fetchone()[0]
    assert n == 0
    assert [p["outcome_source"] for p in db.list_post_mortems(session_id=sid)] == ["gate"]


async def test_a_failing_gate_requests_one_retry_without_a_model(mock_llm_client, monkeypatch):
    from core.checks import CheckResult
    from db import models as db
    from sessions.hooks import _apply_check_retry
    from sessions.state import AgentSession

    monkeypatch.setattr("config.settings.reflect_max_retries", 1)
    sid, uid = _turn("Gate")
    obj = AgentSession(session_id=sid)
    failing = CheckResult(name="tests", command="pytest -q", passed=False, exit_code=1, output_tail="2 failed")
    events = []
    await _apply_check_retry(sid, db.get_session(sid), obj, [failing], emit=events.append)
    assert obj.turn.reflect_retry_requested is True and obj.turn.reflect_count == 1
    assert "tests" in obj.turn.reflect_lessons
    obj.turn.reflect_retry_requested = False
    await _apply_check_retry(sid, db.get_session(sid), obj, [failing], emit=events.append)
    assert obj.turn.reflect_retry_requested is False
    assert [e["type"] for e in events] == ["reflect.retry", "reflect.exhausted"]
    assert mock_llm_client.call_count == 0
