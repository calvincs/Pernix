"""A document pasted in the turn where compaction fires must survive it.

Before 2026-12-05 the boundary could pass the live turn's root user message
(the compiler pinned it by id for that turn only), so on the next turn the
document was gone and the summary held its first 4,000 characters. Now the
root is never summarized: as the slice's last row it stays in the window,
with later rows a stand-in line replaces it and the marker records
`kept_root_id`, which the compiler honours on later turns. The summarizer
also sees head + tail of long bodies within a bounded total.
"""

import json

import pytest

from core.context.compaction import (
    _BODY_CLIP_CHARS,
    _BODY_CLIP_MAX_CHARS,
    NOTHING_TO_SUMMARIZE,
    CompactionOutcome,
    _body_clip_limit,
    _clip,
    compact_with_llm,
)
from core.llm.types import ChatResponse, TokenUsage

NEEDLE = "NEEDLE-MIDDLE-7Q3"


def _summary() -> ChatResponse:
    return ChatResponse(
        content=(
            '```json\n{"goal": "review the pasted document", "progress": ["read the earlier turns", '
            '"answered the questions about them"], "next_steps": ["continue"]}\n```\n'
            "The user and the agent worked through several earlier questions and answers."
        ),
        tool_calls=None,
        usage=TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        model="test",
        provider="fake",
        finish_reason="stop",
    )


def _document() -> str:
    half = "lorem ipsum dolor sit amet " * 800  # ~21,600 chars, ~4k tokens
    return f"DOC-HEAD {half}{NEEDLE} {half}DOC-TAIL"


def _markers(db, sid):
    return [json.loads(m["metadata"]) for m in db.get_messages(sid) if m["role"] == "compaction"]


def _summarizer_input(client) -> str:
    return "\n".join(c["messages"][-1]["content"] for c in client.calls)


def _old_history(db, sid, pairs=6):
    for i in range(pairs):
        db.add_message(sid, "user", f"old question {i} " * 40)
        db.add_message(sid, "assistant", f"old answer {i} " * 40)


def _next_turn_text(sid, turn_id) -> str:
    from core.context.compiler import compile_context

    payload = compile_context(sid, context_budget=500_000, turn_user_msg_id=turn_id)
    return "\n".join(m["content"] if isinstance(m["content"], str) else "" for m in payload.messages)


@pytest.fixture
def small_keep(monkeypatch):
    monkeypatch.setattr("config.settings.compaction_keep_tokens", 2_000)
    monkeypatch.setattr("config.settings.context_auto", False)


@pytest.mark.asyncio
async def test_root_larger_than_keep_survives_the_next_turn(mock_llm_client, small_keep):
    from db import models as db

    sid = db.create_session(title="paste")
    _old_history(db, sid)
    root = db.add_message(sid, "user", _document())

    mock_llm_client.responses = [_summary()]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True

    sent = _summarizer_input(mock_llm_client)
    assert "DOC-HEAD" not in sent and NEEDLE not in sent
    assert _markers(db, sid)[-1]["compacted_up_to"] < root

    nxt = db.add_message(sid, "user", "what is the marker in the middle?")
    text = _next_turn_text(sid, nxt)
    assert NEEDLE in text and "DOC-HEAD" in text and "DOC-TAIL" in text


async def _long_turn(db, client, sid):
    """Root, then rounds that alone exceed keep_tokens: the boundary passes the root."""
    _old_history(db, sid)
    root = db.add_message(sid, "user", _document())
    for r in range(6):
        db.add_message(
            sid,
            "assistant",
            "",
            tool_calls=json.dumps([{"id": f"c{r}", "name": "bash", "arguments": "{}"}]),
            metadata=json.dumps({"parent_user_msg_id": root}),
        )
        db.add_message(
            sid,
            "tool",
            f"round {r} output " * 300,
            tool_call_id=f"c{r}",
            metadata=json.dumps({"parent_user_msg_id": root}),
        )
    client.responses = [_summary()]
    outcome = CompactionOutcome()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root, outcome=outcome) is True
    return root, outcome


@pytest.mark.asyncio
async def test_long_single_turn_folds_rounds_and_keeps_the_root(mock_llm_client, small_keep):
    from db import models as db

    sid = db.create_session(title="long turn")
    root, outcome = await _long_turn(db, mock_llm_client, sid)

    assert outcome.in_turn is True
    meta = _markers(db, sid)[-1]
    assert meta["compacted_up_to"] > root
    assert meta["coverage"]["kept_root_id"] == root
    sent = _summarizer_input(mock_llm_client)
    assert f"[user #{root}] (kept verbatim in the context, not summarized)" in sent
    assert "DOC-HEAD" not in sent and NEEDLE not in sent
    assert "round 0 output" in sent  # the rounds were folded

    nxt = db.add_message(sid, "user", "next question")
    assert NEEDLE in _next_turn_text(sid, nxt)


@pytest.mark.asyncio
async def test_second_compaction_same_turn_carries_kept_root(mock_llm_client, small_keep):
    from db import models as db

    sid = db.create_session(title="same turn")
    root, _ = await _long_turn(db, mock_llm_client, sid)
    for r in range(6, 12):
        db.add_message(
            sid,
            "assistant",
            "",
            tool_calls=json.dumps([{"id": f"c{r}", "name": "bash", "arguments": "{}"}]),
            metadata=json.dumps({"parent_user_msg_id": root}),
        )
        db.add_message(
            sid,
            "tool",
            f"round {r} output " * 300,
            tool_call_id=f"c{r}",
            metadata=json.dumps({"parent_user_msg_id": root}),
        )
    mock_llm_client.calls.clear()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True

    markers = _markers(db, sid)
    assert len(markers) == 2
    assert markers[-1]["coverage"]["kept_root_id"] == root
    assert markers[-1]["compacted_up_to"] > markers[0]["compacted_up_to"]
    assert "DOC-HEAD" not in _summarizer_input(mock_llm_client)


@pytest.mark.asyncio
async def test_compaction_in_a_later_turn_summarizes_the_kept_root(mock_llm_client, small_keep):
    from db import models as db

    sid = db.create_session(title="later turn")
    root, _ = await _long_turn(db, mock_llm_client, sid)
    first = _markers(db, sid)[-1]

    turn2 = db.add_message(sid, "user", "second turn ask")
    for r in range(4):
        db.add_message(sid, "assistant", f"reply part {r} " * 300, metadata=json.dumps({"parent_user_msg_id": turn2}))
    mock_llm_client.calls.clear()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=turn2) is True

    latest = _markers(db, sid)[-1]
    # The old kept row is folded; this turn's own root is the one kept now.
    assert latest["coverage"].get("kept_root_id") == turn2
    assert latest["compacted_up_to"] >= first["compacted_up_to"]
    sent = _summarizer_input(mock_llm_client)
    # Summarized now, head and tail, under the wider clip.
    assert f"[user #{root}] DOC-HEAD" in sent and "DOC-TAIL" in sent

    turn3 = db.add_message(sid, "user", "third turn")
    assert "DOC-HEAD" not in _next_turn_text(sid, turn3)


@pytest.mark.asyncio
async def test_kept_root_alone_is_still_refolded(mock_llm_client, small_keep):
    """A later turn with almost nothing else to fold still folds the kept
    document, and the pointer never moves back."""
    from db import models as db

    sid = db.create_session(title="refold alone")
    root, _ = await _long_turn(db, mock_llm_client, sid)
    first = _markers(db, sid)[-1]
    turn2 = db.add_message(sid, "user", "short")

    mock_llm_client.calls.clear()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=turn2) is True
    latest = _markers(db, sid)[-1]
    assert latest["compacted_up_to"] >= first["compacted_up_to"]
    assert "kept_root_id" not in latest["coverage"]
    assert f"[user #{root}] DOC-HEAD" in _summarizer_input(mock_llm_client)
    assert "DOC-HEAD" not in _next_turn_text(sid, turn2)


@pytest.mark.asyncio
async def test_turn_start_paste_that_is_most_of_the_window_does_not_loop(mock_llm_client, small_keep):
    """Turn-start compaction where the paste is nearly all of the history:
    the old rows fold once, then the same turn has nothing left to fold
    (a refusal, which the agent loop answers with trim, not another try)."""
    from db import models as db

    sid = db.create_session(title="big paste")
    _old_history(db, sid, pairs=2)
    root = db.add_message(sid, "user", _document() * 3)

    mock_llm_client.responses = [_summary()]
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    again = CompactionOutcome()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root, outcome=again) is False
    assert again.reason == NOTHING_TO_SUMMARIZE
    assert len(_markers(db, sid)) == 1
    assert NEEDLE not in _summarizer_input(mock_llm_client)


def test_clip_keeps_head_and_tail():
    clips: list[dict] = []
    text = "H" * 5000 + "M" * 5000 + "T" * 5000
    out = _clip(text, 6000, 42, "user", clips)
    assert out.startswith("H" * 4000)
    assert out.endswith("T" * 2000)
    assert "M" not in out
    assert "session_read(42)" in out
    assert clips == [{"msg_id": 42, "role": "user", "kept": 6000, "total": 15000}]
    assert _clip("short", 6000, 1, "user", clips) == "short"


def test_body_limit_follows_the_budget():
    def long_rows(n):
        return [{"role": "user", "content": "x" * 20_000} for _ in range(n)]

    assert _body_clip_limit(long_rows(2)) == _BODY_CLIP_MAX_CHARS == 16_000
    assert _body_clip_limit(long_rows(40)) == _BODY_CLIP_CHARS == 4_000
    assert _body_clip_limit(long_rows(10)) == 12_000
    # Tool bodies do not count as long user/assistant bodies.
    assert _body_clip_limit([{"role": "tool", "content": "x" * 20_000}] * 50) == 4_000


@pytest.mark.asyncio
async def test_manual_path_is_unchanged(mock_llm_client, small_keep):
    from db import models as db

    sid = db.create_session(title="manual")
    _old_history(db, sid)
    live = db.add_message(sid, "user", "LIVE ask")
    db.add_message(sid, "assistant", "working")
    mock_llm_client.responses = [_summary()]
    assert await compact_with_llm(sid, [], history_budget=4_000) is True
    meta = _markers(db, sid)[-1]
    assert "kept_root_id" not in meta["coverage"]
    assert meta["compacted_up_to"] < live
    assert "kept verbatim" not in _summarizer_input(mock_llm_client)


@pytest.mark.asyncio
async def test_manual_compact_after_a_kept_root_still_folds(mock_llm_client, small_keep):
    """A manual /compact (no turn id) on an idle session must not read the
    refolded old root as the live turn and clamp everything away."""
    from db import models as db

    sid = db.create_session(title="manual after kept")
    root, _ = await _long_turn(db, mock_llm_client, sid)
    first = _markers(db, sid)[-1]
    for r in range(8):
        db.add_message(sid, "assistant", f"more {r} " * 300, metadata=json.dumps({"parent_user_msg_id": root}))

    mock_llm_client.calls.clear()
    outcome = CompactionOutcome()
    assert await compact_with_llm(sid, [], history_budget=4_000, outcome=outcome) is True
    latest = _markers(db, sid)[-1]
    assert latest["compacted_up_to"] > first["compacted_up_to"]
    assert "kept_root_id" not in latest["coverage"]
    sent = _summarizer_input(mock_llm_client)
    assert f"[user #{root}] DOC-HEAD" in sent and "more 0" in sent


@pytest.mark.asyncio
async def test_small_kept_root_is_not_refolded_alone(mock_llm_client, small_keep, monkeypatch):
    from db import models as db

    monkeypatch.setattr("core.context.compaction._REFOLD_ALONE_MIN_TOKENS", 10**9)
    sid = db.create_session(title="small refold")
    await _long_turn(db, mock_llm_client, sid)
    turn2 = db.add_message(sid, "user", "short")
    outcome = CompactionOutcome()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=turn2, outcome=outcome) is False
    assert outcome.reason == NOTHING_TO_SUMMARIZE
