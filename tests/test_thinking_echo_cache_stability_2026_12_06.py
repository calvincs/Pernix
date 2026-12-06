"""Echoed thinking no longer breaks the prompt cache every round (2026-12-06).

Stored reasoning was attached to every earlier assistant row of the same
model, and trim shed it oldest-first only until the history fit. Each compile
starts again from the DB, so the cut moved forward a row or two every round
and the prompt changed from that row on: a prefix-cache miss nearly every
round of a long turn. Now only the live turn echoes thinking, and trim sheds
it in whole steps, so the cut stays put for many rounds.
"""

from __future__ import annotations

import json

import pytest

from config import settings

MODEL = "reasoning-model"
THOUGHT_WORDS = 3000  # about 3k tokens of thinking per round


@pytest.fixture
def echo_on(monkeypatch):
    monkeypatch.setattr("core.llm.reasoning.echo_enabled", lambda m: m == MODEL)
    monkeypatch.setattr("core.context.compiler.model_factor", lambda m: 1.0)
    monkeypatch.setattr(settings, "thinking_echo_scope", "turn", raising=False)
    monkeypatch.setattr(settings, "thinking_shed_step", 0.35, raising=False)
    # These tests pin the scope and the trim shedding; the row window has its
    # own tests (thinking echo window).
    monkeypatch.setattr(settings, "thinking_echo_keep_rows", 0, raising=False)


def _thought(i: int) -> str:
    return f"round {i} " + "ponder " * THOUGHT_WORDS


def _round(db, sid, root, i):
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": f"c{i}", "name": "bash", "arguments": json.dumps({"cmd": f"echo {i}"})}]),
        metadata=json.dumps({"model": MODEL, "reasoning_model": MODEL, "parent_user_msg_id": root}),
        reasoning=_thought(i),
    )
    db.add_message(
        sid,
        "tool",
        f"output of step {i}",
        tool_call_id=f"c{i}",
        metadata=json.dumps({"parent_user_msg_id": root}),
    )


def _rows(payload) -> list[str]:
    # Everything but the volatile tail, as it would be serialized.
    return [json.dumps(m, sort_keys=True) for m in payload.messages[:-1]]


def _compile(sid, root, budget):
    from core.context.compiler import compile_context

    return compile_context(sid, model_name=MODEL, turn_user_msg_id=root, context_budget=budget, max_output_tokens=1000)


def _budget_overflowing_at(db, sid, root, rounds: int) -> int:
    """A context budget whose history share fills up at about `rounds` rounds."""
    from core.context.tokens import get_estimator

    est = get_estimator()
    big = 10_000_000
    probe = _compile(sid, root, big)
    fixed = big - probe.history_budget
    per_round = est.count(_thought(1)) + 60
    return fixed + per_round * rounds


def _run(db, rounds=40, overflow_at=15):
    sid = db.create_session(title="long turn")
    db.add_message(sid, "user", "an earlier ask")
    db.add_message(
        sid, "assistant", "earlier answer", metadata=json.dumps({"model": MODEL}), reasoning="earlier thinking"
    )
    root = db.add_message(sid, "user", "do the long job")
    budget = _budget_overflowing_at(db, sid, root, overflow_at)
    compiles = []
    for i in range(1, rounds + 1):
        _round(db, sid, root, i)
        compiles.append(_compile(sid, root, budget))
    return compiles


def _breaks(compiles, start: int) -> int:
    """Rounds (1-based, from `start`) in which a row the previous compile sent changed."""
    n = 0
    for k in range(start, len(compiles)):
        prev, cur = _rows(compiles[k - 1]), _rows(compiles[k])
        common = 0
        for a, b in zip(prev, cur):
            if a != b:
                break
            common += 1
        if common < len(prev):
            n += 1
    return n


def test_earlier_turn_rows_carry_no_thinking_live_turn_rows_do(echo_on):
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", "first")
    db.add_message(sid, "assistant", "a1", metadata=json.dumps({"model": MODEL}), reasoning="old thought")
    root = db.add_message(sid, "user", "second")
    _round(db, sid, root, 1)
    db.add_message(sid, "assistant", "done", metadata=json.dumps({"model": MODEL}), reasoning="new thought")
    payload = _compile(sid, root, 200_000)
    assistants = [m for m in payload.messages if m["role"] == "assistant"]
    assert "reasoning" not in assistants[0]
    assert assistants[1]["reasoning"] == _thought(1)
    assert assistants[2]["reasoning"] == "new thought"


def test_without_a_known_root_the_last_real_user_row_opens_the_scope(echo_on):
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", "first")
    db.add_message(sid, "assistant", "a1", metadata=json.dumps({"model": MODEL}), reasoning="old thought")
    db.add_message(sid, "user", "second")
    db.add_message(sid, "assistant", "a2", metadata=json.dumps({"model": MODEL}), reasoning="new thought")
    payload = compile_context(sid, model_name=MODEL, context_budget=200_000, max_output_tokens=1000)
    assert [m.get("reasoning") for m in payload.messages if m["role"] == "assistant"] == [None, "new thought"]


def test_scope_all_restores_the_old_attachment(echo_on, monkeypatch):
    from db import models as db

    monkeypatch.setattr(settings, "thinking_echo_scope", "all", raising=False)
    sid = db.create_session()
    db.add_message(sid, "user", "first")
    db.add_message(sid, "assistant", "a1", metadata=json.dumps({"model": MODEL}), reasoning="old thought")
    root = db.add_message(sid, "user", "second")
    payload = _compile(sid, root, 200_000)
    assert [m.get("reasoning") for m in payload.messages if m["role"] == "assistant"] == ["old thought"]


def test_consecutive_compiles_keep_a_stable_prefix_near_the_budget(echo_on):
    from db import models as db

    compiles = _run(db)
    # Nothing was dropped: shedding thinking was enough.
    assert all(c.metadata.messages_trimmed == 0 for c in compiles)
    last = compiles[-1]
    assistants = [m for m in last.messages if m["role"] == "assistant"]
    # Shedding happened, oldest first, and the newest row keeps its thinking.
    assert "reasoning" not in assistants[1]
    assert assistants[-1]["reasoning"] == _thought(40)
    # 25 rounds past the overflow. One step (0.35 x budget) of growth per
    # break: about five breaks, not one every round.
    assert _breaks(compiles, 15) <= 6
    # Between breaks, rows before the shed point are byte-identical.
    stable_rounds = 0
    for k in range(15, len(compiles)):
        prev, cur = _rows(compiles[k - 1]), _rows(compiles[k])
        if cur[: len(prev)] == prev:
            stable_rounds += 1
    assert stable_rounds >= 25 - 6


def test_old_rule_broke_the_prefix_nearly_every_round(echo_on, monkeypatch):
    from db import models as db

    monkeypatch.setattr(settings, "thinking_shed_step", 0, raising=False)
    compiles = _run(db)
    assert _breaks(compiles, 15) >= 15


def test_pressure_test_leaves_echoed_thinking_out(echo_on, monkeypatch):
    """Revised 2026-12-06: the stub set follows content and tool calls only.

    Echoed thinking moves with the echo window, so a pressure sum that
    counted it stubbed and un-stubbed rows as the window stepped. The echo
    window and its char cap bound the thinking instead.
    """
    from db import models as db

    monkeypatch.setattr(settings, "view_prune_keep_recent", 2, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 100, raising=False)
    monkeypatch.setattr(settings, "view_prune_pressure", 0.5, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", False, raising=False)
    sid = db.create_session()
    root = db.add_message(sid, "user", "go")
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": "c1", "name": "bash", "arguments": "{}"}]),
        metadata=json.dumps({"model": MODEL}),
        reasoning="ponder " * 6000,  # ~42k chars of thinking
    )
    db.add_message(sid, "tool", "x" * 500, tool_call_id="c1")
    db.add_message(sid, "assistant", "a", metadata=json.dumps({"model": MODEL}))
    db.add_message(sid, "assistant", "b", metadata=json.dumps({"model": MODEL}))
    # 20k budget -> 40k pressure chars: content alone (~0.5k) is far below it.
    payload = _compile(sid, root, 20_000)
    tool = next(m for m in payload.messages if m["role"] == "tool")
    assert tool["content"] == "x" * 500

    monkeypatch.setattr("core.llm.reasoning.echo_enabled", lambda m: False)
    payload = _compile(sid, root, 20_000)
    tool = next(m for m in payload.messages if m["role"] == "tool")
    assert tool["content"] == "x" * 500


async def _compact_boundary(db, mock_llm_client, monkeypatch) -> tuple[int, int]:
    from core.context.compaction import compact_with_llm
    from core.llm.types import ChatResponse, TokenUsage

    monkeypatch.setattr(settings, "compaction_keep_tokens", 8_000)
    monkeypatch.setattr(settings, "context_auto", False)
    monkeypatch.setattr(settings, "llm_model", MODEL)
    sid = db.create_session()
    for i in range(6):
        db.add_message(sid, "user", f"old question {i} " * 200)
        db.add_message(sid, "assistant", f"old answer {i} " * 200)
    root = db.add_message(sid, "user", "the long job")
    for i in range(1, 9):
        db.add_message(
            sid,
            "assistant",
            "",
            tool_calls=json.dumps([{"id": f"c{i}", "name": "bash", "arguments": "{}"}]),
            metadata=json.dumps({"model": MODEL, "reasoning_model": MODEL}),
            reasoning="ponder " * 1500,
        )
        db.add_message(sid, "tool", f"out {i} " * 40, tool_call_id=f"c{i}")
    mock_llm_client.responses = [
        ChatResponse(
            content='```json\n{"goal": "g", "progress": ["did several things in order"]}\n```\n'
            "The agent did several things in order and reported each result back.",
            tool_calls=None,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=10, total_tokens=20),
            model=MODEL,
            provider="fake",
            finish_reason="stop",
        )
    ] * 4
    assert await compact_with_llm(sid, [], history_budget=200_000, turn_user_msg_id=root) is True
    marker = [m for m in db.get_messages(sid) if m["role"] == "compaction"][-1]
    return json.loads(marker["metadata"])["compacted_up_to"], root


@pytest.mark.asyncio
async def test_keep_boundary_weighs_echoed_thinking(mock_llm_client, monkeypatch):
    from db import models as db

    monkeypatch.setattr("core.llm.reasoning.echo_enabled", lambda m: False)
    without, root_a = await _compact_boundary(db, mock_llm_client, monkeypatch)
    monkeypatch.setattr("core.llm.reasoning.echo_enabled", lambda m: m == MODEL)
    with_echo, root_b = await _compact_boundary(db, mock_llm_client, monkeypatch)
    # Without echo the live turn is light and the cut lands in the earlier
    # turns; its thinking makes the kept tail heavier, so the cut moves into
    # the live turn and fewer rows are kept.
    assert without < root_a
    assert with_echo > root_b
