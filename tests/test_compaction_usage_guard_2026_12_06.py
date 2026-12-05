"""A summarizer response the LLM layer already booked is not booked twice.

The LLM layer may write the usage row itself and mark the response with
``usage_recorded``. Compaction then must not add a second row for the same
call. Responses without the attribute are booked as before.
"""

import pytest

from core.context.compaction import compact_with_llm
from core.llm.types import ChatResponse, TokenUsage


def _response(model: str) -> ChatResponse:
    return ChatResponse(
        content=(
            '```json\n{"goal": "earlier work", "progress": ["asked and answered several questions"]}\n```\n'
            "The user asked a series of questions and the agent answered each of them in turn."
        ),
        tool_calls=None,
        usage=TokenUsage(prompt_tokens=1200, completion_tokens=80, total_tokens=1280),
        model=model,
        provider="fake",
        finish_reason="stop",
    )


def _count(sid):
    from db.database import connect_sessions

    with connect_sessions() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM token_usage WHERE session_id = ? AND source = 'compaction'", (sid,)
        ).fetchone()[0]


def _session(db):
    sid = db.create_session(title="usage guard")
    for i in range(8):
        db.add_message(sid, "user", f"question {i} " * 60)
        db.add_message(sid, "assistant", f"answer {i} " * 60)
    live = db.add_message(sid, "user", "live ask")
    return sid, live


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr("config.settings.compaction_keep_tokens", 2_000)
    monkeypatch.setattr("config.settings.context_auto", False)
    monkeypatch.setattr("config.settings.llm_model", "primary-model")


@pytest.mark.asyncio
async def test_already_recorded_response_writes_no_row(mock_llm_client, setup):
    from db import models as db

    sid, live = _session(db)
    resp = _response("primary-model")
    resp.usage_recorded = True
    mock_llm_client.responses = [resp]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=live) is True
    assert _count(sid) == 0


@pytest.mark.asyncio
async def test_unmarked_response_is_still_booked(mock_llm_client, setup):
    from db import models as db

    sid, live = _session(db)
    mock_llm_client.responses = [_response("primary-model")]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=live) is True
    assert _count(sid) >= 1
