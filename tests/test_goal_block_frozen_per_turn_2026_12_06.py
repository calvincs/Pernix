"""A goal created or completed mid-turn keeps the turn briefing still (2026-12-06).

The goal block lives in the turn briefing, right after the turn's user
message. It was rebuilt from the live goal on every compile, so a goal
completed (or created) mid-turn changed the briefing and the inference
server re-read the whole turn: ~10k tokens in a short first turn, 100k+ in
a long goal-driven one. The block is now frozen per turn, and the change is
told in the volatile tail.
"""

from __future__ import annotations

import pytest

from config import settings
from core.context.compiler import compile_context
from db import models as db

TOOLS = [{"type": "function", "function": {"name": "bash", "parameters": {}}}]


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "scout_first_turn_only", True)
    monkeypatch.setattr(settings, "goals_enabled", True)


def _briefing(payload) -> str:
    return next(str(m["content"]) for m in payload.messages if str(m["content"]).startswith("[TURN BRIEFING"))


def _tail(payload) -> str:
    return str(payload.messages[-1]["content"])


def _turn() -> tuple[str, int]:
    sid = db.create_session()
    uid = db.add_message(sid, "user", "do the task")
    db.add_message(sid, "assistant", "working")
    return sid, uid


def test_a_goal_completed_mid_turn_leaves_the_briefing_unchanged():
    sid, uid = _turn()
    gid = db.create_goal(sid, "ship the page")
    before = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid)
    assert "[ACTIVE GOAL" in _briefing(before)

    db.update_goal(gid, status="complete")
    after = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid)

    at = next(i for i, m in enumerate(before.messages) if str(m["content"]).startswith("[TURN BRIEFING"))
    assert before.messages[: at + 1] == after.messages[: at + 1]
    assert "No goal is active now" in _tail(after)


def test_a_goal_created_mid_turn_is_told_in_the_tail():
    sid, uid = _turn()
    before = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid)

    db.create_goal(sid, "new objective")
    after = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid)

    assert _briefing(before) == _briefing(after)
    assert "[ACTIVE GOAL" not in _briefing(after)
    assert "[GOAL CHANGED THIS TURN]" in _tail(after) and "new objective" in _tail(after)


def test_the_next_turn_shows_the_live_goal_in_its_briefing():
    sid, uid = _turn()
    gid = db.create_goal(sid, "ship the page")
    compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid)
    db.update_goal(gid, status="complete")

    uid2 = db.add_message(sid, "user", "next question")
    nxt = compile_context(sid, tool_schemas=TOOLS, scout_report_text="plan", turn_user_msg_id=uid2)

    assert "[ACTIVE GOAL" not in _briefing(nxt)
    assert "[GOAL CHANGED THIS TURN]" not in _tail(nxt)
