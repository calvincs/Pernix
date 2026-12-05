"""The compaction summarizer books its tokens to token_usage (source 'compaction').

Only the stream ladder wrote usage rows, so a summarizer call, and a paid
backup model answering it, left no trace in the usage ledger.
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


def _rows(sid):
    from db.database import connect_sessions

    with connect_sessions() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT model, requested_model, source, routing_reason, prompt_tokens, completion_tokens, "
                "total_tokens FROM token_usage WHERE session_id = ? ORDER BY id",
                (sid,),
            ).fetchall()
        ]


def _session(db):
    sid = db.create_session(title="usage")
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
async def test_one_row_per_summarizer_call(mock_llm_client, setup):
    from db import models as db

    sid, live = _session(db)
    mock_llm_client.responses = [_response("primary-model")]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=live) is True

    rows = _rows(sid)
    assert len(rows) == mock_llm_client.call_count >= 1
    row = rows[0]
    assert row["source"] == "compaction"
    assert row["model"] == "primary-model"
    assert row["routing_reason"] == "selected"
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (1200, 80, 1280)


@pytest.mark.asyncio
async def test_fallback_answer_is_booked_to_the_fallback_model(mock_llm_client, setup):
    from db import models as db

    sid, live = _session(db)
    mock_llm_client.responses = [_response("paid-backup")]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=live) is True

    row = _rows(sid)[0]
    assert row["model"] == "paid-backup"
    assert row["requested_model"] == "primary-model"
    assert row["routing_reason"] == "automatic_failover"


@pytest.mark.asyncio
async def test_failed_usage_write_does_not_fail_compaction(mock_llm_client, setup, monkeypatch):
    from db import models as db

    sid, live = _session(db)

    def boom(**_kw):
        raise RuntimeError("usage table locked")

    monkeypatch.setattr("db.models.add_token_usage", boom)
    mock_llm_client.responses = [_response("primary-model")]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=live) is True
    assert any(m["role"] == "compaction" for m in db.get_messages(sid))
