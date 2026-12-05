"""A consumed mid-turn correction no longer blocks compaction (2026-12-06).

The boundary stopped at the first user row after the turn root. Once the
root itself was folded, the fallback guess took the correction for the
root, and with fewer than four rows before it compaction refused for the
rest of the turn. A correction the model has already answered is now kept
verbatim like the root (listed in the marker's kept_ids) and the boundary
passes it. A pending correction still stops it.
"""

import json

import pytest

from core.context.compaction import NOTHING_TO_SUMMARIZE, CompactionOutcome, compact_with_llm
from core.llm.types import ChatResponse, TokenUsage

ROOT_TEXT = "ROOT-ASK please process every file"
CORR_TEXT = "CORRECTION-7Z skip the archived ones"


def _summary() -> ChatResponse:
    return ChatResponse(
        content=(
            '```json\n{"goal": "process files", "progress": ["ran several rounds of tools", '
            '"checked the outputs"], "next_steps": ["continue"]}\n```\n'
            "The agent worked through several rounds of tool calls for the user's task."
        ),
        tool_calls=None,
        usage=TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        model="test",
        provider="fake",
        finish_reason="stop",
    )


@pytest.fixture
def small_keep(monkeypatch, mock_llm_client):
    monkeypatch.setattr("config.settings.compaction_keep_tokens", 2_000)
    monkeypatch.setattr("config.settings.context_auto", False)
    mock_llm_client.responses = [_summary()] * 20
    return mock_llm_client


def _rounds(db, sid, root, start, n):
    for r in range(start, start + n):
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
            f"round {r} output " * 100,
            tool_call_id=f"c{r}",
            metadata=json.dumps({"parent_user_msg_id": root}),
        )


def _correction(db, sid, root, status="consumed", text=CORR_TEXT):
    meta = {"injected": True, "delivery_kind": "correction", "delivery_status": status, "parent_user_msg_id": root}
    return db.add_message(sid, "user", text, metadata=json.dumps(meta))


def _start(db, title):
    sid = db.create_session(title=title)
    for i in range(3):
        db.add_message(sid, "user", f"old question {i} " * 40)
        db.add_message(sid, "assistant", f"old answer {i} " * 40)
    root = db.add_message(sid, "user", ROOT_TEXT)
    return sid, root


def _markers(db, sid):
    return [json.loads(m["metadata"]) for m in db.get_messages(sid) if m["role"] == "compaction"]


def _sent(client) -> str:
    return "\n".join(c["messages"][-1]["content"] for c in client.calls)


def _window(sid, turn_id) -> str:
    from core.context.compiler import compile_context

    payload = compile_context(sid, context_budget=500_000, turn_user_msg_id=turn_id)
    return "\n".join(m["content"] if isinstance(m["content"], str) else "" for m in payload.messages)


@pytest.mark.asyncio
async def test_boundary_passes_a_consumed_correction_and_keeps_it(small_keep):
    from db import models as db

    sid, root = _start(db, "corr")
    _rounds(db, sid, root, 0, 10)
    corr = _correction(db, sid, root)
    _rounds(db, sid, root, 10, 10)

    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    meta = _markers(db, sid)[-1]
    assert meta["compacted_up_to"] > corr
    assert meta["coverage"]["kept_ids"] == [root, corr]
    assert meta["coverage"]["kept_root_id"] == root
    sent = _sent(small_keep)
    assert f"[user #{corr}] (kept verbatim in the context, not summarized)" in sent
    assert CORR_TEXT not in sent and ROOT_TEXT not in sent
    text = _window(sid, root)
    assert ROOT_TEXT in text and CORR_TEXT in text
    assert text.index(ROOT_TEXT) < text.index(CORR_TEXT)


@pytest.mark.asyncio
async def test_second_compaction_with_the_root_folded_does_not_refuse(small_keep):
    from db import models as db

    sid, root = _start(db, "root folded")
    _rounds(db, sid, root, 0, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    first = _markers(db, sid)[-1]
    assert first["compacted_up_to"] > root  # the root is folded and carried

    corr = _correction(db, sid, root)
    _rounds(db, sid, root, 10, 10)
    outcome = CompactionOutcome()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root, outcome=outcome) is True
    assert outcome.in_turn is True
    latest = _markers(db, sid)[-1]
    assert latest["compacted_up_to"] > corr > first["compacted_up_to"]
    assert latest["coverage"]["kept_ids"] == [root, corr]
    text = _window(sid, root)
    assert ROOT_TEXT in text and CORR_TEXT in text


@pytest.mark.asyncio
async def test_a_pending_correction_still_stops_the_boundary(small_keep):
    from db import models as db

    sid, root = _start(db, "pending")
    _rounds(db, sid, root, 0, 10)
    corr = _correction(db, sid, root, status="pending")
    _rounds(db, sid, root, 10, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    meta = _markers(db, sid)[-1]
    assert meta["compacted_up_to"] < corr
    assert meta["coverage"].get("kept_ids", []) == [root]


@pytest.mark.asyncio
async def test_root_folded_then_a_pending_correction_still_stops_it(small_keep):
    from db import models as db

    sid, root = _start(db, "pending first")
    _rounds(db, sid, root, 0, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    corr = _correction(db, sid, root, status="pending")
    _rounds(db, sid, root, 10, 10)
    outcome = CompactionOutcome()
    folded = await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root, outcome=outcome)
    # Whatever it folds (the rounds left before the correction), never the
    # correction or anything after it.
    assert _markers(db, sid)[-1]["compacted_up_to"] < corr
    if not folded:
        assert outcome.reason == NOTHING_TO_SUMMARIZE


@pytest.mark.asyncio
async def test_next_turn_refolds_every_kept_row(small_keep):
    from db import models as db

    sid, root = _start(db, "next turn")
    _rounds(db, sid, root, 0, 10)
    corr = _correction(db, sid, root)
    _rounds(db, sid, root, 10, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True

    turn2 = db.add_message(sid, "user", "second turn ask")
    for r in range(4):
        db.add_message(sid, "assistant", f"reply part {r} " * 300, metadata=json.dumps({"parent_user_msg_id": turn2}))
    small_keep.calls.clear()
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=turn2) is True
    latest = _markers(db, sid)[-1]
    assert root not in latest["coverage"].get("kept_ids", []) and corr not in latest["coverage"].get("kept_ids", [])
    sent = _sent(small_keep)
    # Nothing lost: both are summarized now, with their text.
    assert f"[user #{root}] {ROOT_TEXT}" in sent
    assert f"[user #{corr}] {CORR_TEXT}" in sent


@pytest.mark.asyncio
async def test_old_marker_with_only_kept_root_id_compiles_as_before(small_keep):
    from db import models as db

    sid, root = _start(db, "old marker")
    _rounds(db, sid, root, 0, 4)
    last = db.get_messages(sid)[-1]["id"]
    db.add_compaction(
        sid, "earlier summary " * 5, compacted_up_to=last, original_count=10, coverage={"kept_root_id": root}
    )
    nxt = db.add_message(sid, "user", "a later question")
    text = _window(sid, nxt)
    assert ROOT_TEXT in text and "round 0 output" not in text


@pytest.mark.asyncio
async def test_many_corrections_fold_the_oldest_in_full(small_keep):
    from db import models as db

    sid, root = _start(db, "many")
    corrs = []
    for k in range(10):
        _rounds(db, sid, root, k * 2, 2)
        corrs.append(_correction(db, sid, root, text=f"CORR-{k} " + "detail " * 30))
    _rounds(db, sid, root, 40, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root) is True
    kept = _markers(db, sid)[-1]["coverage"]["kept_ids"]
    assert root in kept
    assert len([k for k in kept if k != root]) <= 8
    sent = _sent(small_keep)
    # The two oldest were folded with their whole text, the rest kept.
    assert f"[user #{corrs[0]}] CORR-0 " in sent and f"[user #{corrs[1]}] CORR-1 " in sent
    assert set(corrs[2:]) <= set(kept)


@pytest.mark.asyncio
async def test_a_refolded_row_no_chunk_covered_stays_kept(small_keep):
    """Next turn: the big old root alone fills the refold; the kept
    correction after it is not covered and must stay listed as kept."""
    from db import models as db

    sid = db.create_session(title="partial refold")
    root1 = db.add_message(sid, "user", "ROOT1-DOC " + "word " * 6000)
    db.add_message(sid, "assistant", "ok", metadata=json.dumps({"parent_user_msg_id": root1}))
    corr = _correction(db, sid, root1, text="CORR-OLD never touch prod")
    last = db.add_message(sid, "assistant", "done", metadata=json.dumps({"parent_user_msg_id": root1}))
    db.add_compaction(
        sid,
        "old summary of stuff",
        compacted_up_to=last,
        original_count=4,
        coverage={"kept_root_id": root1, "kept_ids": [root1, corr]},
    )
    root2 = db.add_message(sid, "user", "ROOT2 next ask")
    db.add_message(sid, "assistant", "working", metadata=json.dumps({"parent_user_msg_id": root2}))
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root2) is True
    kept = _markers(db, sid)[-1]["coverage"].get("kept_ids", [])
    assert "CORR-OLD" in _sent(small_keep) or corr in kept
    assert "CORR-OLD" in _sent(small_keep) or "CORR-OLD" in _window(sid, root2)


@pytest.mark.asyncio
async def test_an_earlier_turns_correction_is_folded_not_kept(small_keep):
    from db import models as db

    sid = db.create_session(title="earlier turn correction")
    root1 = db.add_message(sid, "user", "ROOT1 ask")
    _rounds(db, sid, root1, 0, 3)
    corr = _correction(db, sid, root1, text="CORR-OLD stop doing that")
    _rounds(db, sid, root1, 3, 3)
    db.add_message(sid, "assistant", "final", metadata=json.dumps({"parent_user_msg_id": root1}))
    root2 = db.add_message(sid, "user", "ROOT2 ask")
    _rounds(db, sid, root2, 10, 10)
    assert await compact_with_llm(sid, [], history_budget=4_000, turn_user_msg_id=root2) is True
    assert corr not in (_markers(db, sid)[-1]["coverage"].get("kept_ids") or [])
    assert "CORR-OLD" in _sent(small_keep)
