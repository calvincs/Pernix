"""Only the newest rows echo their thinking, cut in whole steps (2026-12-06).

A long tool-driven run is one turn, so the turn echo scope still re-sent
every earlier round's thinking on every round: the prompt grew by the whole
reasoning history. Now only the newest `thinking_echo_keep_rows` rows that
carry thinking echo it, with the cut moving in steps of that many rows, and
a char cap moves the cut forward by further whole steps. The cut depends
only on the stored rows, so consecutive compiles share their prefix except
at a step.
"""

from __future__ import annotations

import json

import pytest

from config import settings

MODEL = "reasoning-model"


@pytest.fixture
def echo_on(monkeypatch):
    monkeypatch.setattr("core.llm.reasoning.echo_enabled", lambda m: m == MODEL)
    monkeypatch.setattr("core.context.compiler.model_factor", lambda m: 1.0)
    monkeypatch.setattr(settings, "thinking_echo_scope", "turn", raising=False)
    monkeypatch.setattr(settings, "thinking_echo_keep_rows", 4, raising=False)
    monkeypatch.setattr(settings, "thinking_echo_max_chars", 0, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", False, raising=False)


def _rows(n: int, size: int = 10) -> list[dict]:
    return [{"id": i + 1, "role": "assistant", "reasoning": "t" * size} for i in range(n)]


def _window(rows):
    from core.context.compaction import reasoning_echo_window

    return reasoning_echo_window(rows, lambda r: bool(r.get("reasoning")))


@pytest.mark.parametrize(
    "n, echoed",
    [(1, 1), (4, 4), (7, 7), (8, 4), (11, 7), (12, 4), (13, 5)],
)
def test_the_window_holds_n_to_2n_minus_1_rows(echo_on, n, echoed):
    ids = _window(_rows(n))
    assert len(ids) == echoed
    # Always the newest ones.
    assert ids == set(range(n - echoed + 1, n + 1))


def test_zero_keeps_every_row(echo_on, monkeypatch):
    monkeypatch.setattr(settings, "thinking_echo_keep_rows", 0, raising=False)
    assert _window(_rows(50)) is None


def test_the_char_cap_moves_the_cut_by_whole_steps(echo_on, monkeypatch):
    monkeypatch.setattr(settings, "thinking_echo_max_chars", 50_000, raising=False)
    # 11 rows of 10k: the step window is the newest 7 (70k), over the cap;
    # one more step leaves 3 (30k).
    assert _window(_rows(11, 10_000)) == {9, 10, 11}
    # The newest step stays even when it alone is over the cap.
    assert _window(_rows(3, 40_000)) == {1, 2, 3}


def test_rows_without_thinking_do_not_count(echo_on):
    from core.context.compaction import reasoning_echo_window

    rows = _rows(8)
    rows.insert(6, {"id": 100, "role": "assistant", "reasoning": ""})
    # Nine rows, eight with thinking: one whole step is cut, not nine rows' worth.
    assert reasoning_echo_window(rows, lambda r: bool(r.get("reasoning"))) == {5, 6, 7, 8}


def _round(db, sid, root, i):
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": f"c{i}", "name": "bash", "arguments": json.dumps({"cmd": f"echo {i}"})}]),
        metadata=json.dumps({"model": MODEL, "reasoning_model": MODEL, "parent_user_msg_id": root}),
        reasoning=f"round {i} thinking " + "ponder " * 50,
    )
    db.add_message(sid, "tool", f"output {i}", tool_call_id=f"c{i}", metadata=json.dumps({"parent_user_msg_id": root}))


def _compile(sid, root):
    from core.context.compiler import compile_context

    return compile_context(sid, model_name=MODEL, turn_user_msg_id=root, context_budget=400_000, max_output_tokens=1000)


def _sent(payload) -> list[str]:
    return [json.dumps(m, sort_keys=True) for m in payload.messages[:-1]]


def test_consecutive_compiles_break_the_prefix_once_per_step(echo_on):
    from db import models as db

    sid = db.create_session(title="long run")
    root = db.add_message(sid, "user", "do the long job")
    compiles = []
    for i in range(1, 25):
        _round(db, sid, root, i)
        compiles.append(_compile(sid, root))
    breaks = []
    for k in range(1, len(compiles)):
        prev, cur = _sent(compiles[k - 1]), _sent(compiles[k])
        if cur[: len(prev)] != prev:
            breaks.append(k + 1)
    # The cut steps when the row count reaches 8, 12, 16, 20, 24.
    assert breaks == [8, 12, 16, 20, 24]
    last = compiles[-1]
    echoed = [m for m in last.messages if m["role"] == "assistant" and m.get("reasoning")]
    assert len(echoed) == 4
    assert echoed[-1]["reasoning"].startswith("round 24 ")
    # Same rows, same output.
    assert _sent(_compile(sid, root)) == _sent(last)
