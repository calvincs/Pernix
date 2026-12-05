"""View pruning sheds in whole steps so the prompt prefix holds (2026-12-06).

Under pressure, view pruning stubbed every large tool result outside the
newest `view_prune_keep_recent` rows. The window slid one round every round,
so a new stub appeared each round and the prompt changed from that row on:
the prefix cache missed nearly every round of a long turn. Now the amount
shed is a whole number of steps, so earlier rows stay byte-identical until
the history grows by another step. The live round is never stubbed.
"""

from __future__ import annotations

import json

import pytest

from config import settings

BUDGET = 40_000  # pressure line = 40k x 4 x 0.5 = 80k chars
RESULT_CHARS = 8_000  # crosses the line at about round 10


@pytest.fixture
def prune_cfg(monkeypatch):
    monkeypatch.setattr("core.context.compiler.model_factor", lambda m: 1.0)
    monkeypatch.setattr(settings, "view_prune_keep_recent", 6, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 1_000, raising=False)
    monkeypatch.setattr(settings, "view_prune_pressure", 0.5, raising=False)


def _round(db, sid, root, i, width=1):
    calls = [
        {"id": f"c{i}_{j}", "name": "bash", "arguments": json.dumps({"cmd": f"step {i}.{j}"})} for j in range(width)
    ]
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps(calls),
        metadata=json.dumps({"parent_user_msg_id": root}),
    )
    for j in range(width):
        db.add_message(
            sid,
            "tool",
            f"output {i}.{j} " + "word " * (RESULT_CHARS // 5),
            tool_call_id=f"c{i}_{j}",
            metadata=json.dumps({"parent_user_msg_id": root}),
        )


def _compile(sid, root):
    from core.context.compiler import compile_context

    return compile_context(sid, turn_user_msg_id=root, context_budget=BUDGET, max_output_tokens=1000)


def _rows(payload) -> list[str]:
    return [json.dumps(m, sort_keys=True) for m in payload.messages[:-1]]


def _run(db, rounds=40):
    sid = db.create_session(title="long turn")
    root = db.add_message(sid, "user", "do the long job")
    compiles = []
    for i in range(1, rounds + 1):
        _round(db, sid, root, i)
        compiles.append(_compile(sid, root))
    return compiles


def _breaks(compiles, start=1) -> int:
    """Rounds in which a row the previous compile sent changed."""
    n = 0
    for k in range(start, len(compiles)):
        prev, cur = _rows(compiles[k - 1]), _rows(compiles[k])
        if cur[: len(prev)] != prev:
            n += 1
    return n


def _first_pruned_round(compiles) -> int:
    return next(k for k, c in enumerate(compiles) if any("[pruned" in str(m["content"]) for m in c.messages))


def test_the_prefix_breaks_in_a_few_steps_not_every_round(prune_cfg):
    from db import models as db

    compiles = _run(db)
    assert all(c.metadata.messages_trimmed == 0 for c in compiles)
    start = _first_pruned_round(compiles)
    assert start <= 12
    past = len(compiles) - start - 1
    assert past >= 27
    # A step is 0.35 x 80k = 28k chars, about 3.5 rounds of growth.
    assert _breaks(compiles, start + 1) <= past // 3


def test_the_old_rule_broke_the_prefix_every_round(prune_cfg, monkeypatch):
    from db import models as db

    monkeypatch.setattr(settings, "view_prune_step", 0, raising=False)
    compiles = _run(db)
    start = _first_pruned_round(compiles)
    assert _breaks(compiles, start + 1) >= len(compiles) - start - 2


def test_the_same_rows_give_the_same_stubs(prune_cfg):
    from db import models as db

    sid = db.create_session(title="repeat")
    root = db.add_message(sid, "user", "do the long job")
    for i in range(1, 21):
        _round(db, sid, root, i)
    first = _compile(sid, root)
    assert any("[pruned" in str(m["content"]) for m in first.messages)
    assert _rows(_compile(sid, root)) == _rows(first)


def test_the_live_round_and_the_ask_are_never_stubbed(prune_cfg):
    from db import models as db

    sid = db.create_session(title="wide round")
    root = db.add_message(sid, "user", "the ask " + "q" * 5_000)
    for i in range(1, 9):
        _round(db, sid, root, i)
    # A newest round wider than the keep window, well past the pressure line.
    _round(db, sid, root, 99, width=12)
    payload = _compile(sid, root)
    contents = [str(m["content"]) for m in payload.messages]
    assert any(c.startswith("[pruned") for c in contents)
    live = [c for c in contents if c.startswith("output 99.")]
    assert len(live) == 12
    assert any(m["role"] == "user" and str(m["content"]).startswith("the ask") for m in payload.messages)


def test_an_expiring_system_notice_does_not_move_the_cut(prune_cfg):
    from core.context.compiler import _stepwise_view_prune

    hist = [{"id": 1, "role": "user", "content": "go"}]
    for i in range(10):
        hist.append({"id": 2 * i + 2, "role": "assistant", "content": "", "tool_calls": "[]"})
        hist.append({"id": 2 * i + 3, "role": "tool", "content": "word " * 2_000})
    notice = {"id": 99, "role": "system", "content": "a one-round notice"}
    # With the notice: 22 rows; without it: 21. A plain row count put the
    # block boundary at 16 vs 14 here, un-stubbing a round for one compile.
    with_notice = hist[:12] + [notice] + hist[12:]

    def pruned(rows):
        out = _stepwise_view_prune(rows, 10**9, 10.0)
        return {m["id"] for m in out if m.get("_view_pruned")}

    assert pruned(with_notice) == pruned(hist)
    assert pruned(hist)
