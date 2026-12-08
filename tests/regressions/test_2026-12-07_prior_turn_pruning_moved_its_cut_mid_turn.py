"""Regression — 2026-12-07, prior-turn pruning moved its cut mid-turn.

_prior_turn_prune protected the newest keep_recent rows of the WHOLE
history, block-aligned. As the live turn grew, the block cut moved and
stubbed ten more early rows each time, changing the prompt near its start
(first_changed_msg far from the end, cache_read 0). The cut is now taken
from the rows before the live root, so the stub set is fixed for the turn.
"""

from __future__ import annotations

from config import settings
from core.context.compiler import _prior_turn_prune

BIG = "result line\n" * 400


def _finished(n_rows: int) -> list[dict]:
    rows: list[dict] = [{"id": 1, "role": "user", "content": "first ask"}]
    i = 2
    while len(rows) < n_rows - 1:
        rows.append({"id": i, "role": "assistant", "content": "", "tool_calls": []})
        rows.append({"id": i + 1, "role": "tool", "content": f"out {i}\n" + BIG, "tool_call_id": f"c{i}"})
        i += 2
    rows.append({"id": i, "role": "assistant", "content": "done"})
    return rows


def _stubbed(view: list[dict], before: int) -> set:
    return {m["id"] for m in view[:before] if str(m.get("content", "")).startswith("[pruned")}


def _first_change(a: list[dict], b: list[dict]) -> int:
    for k, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return k
    return -1


def test_the_cut_stays_put_while_the_live_turn_grows(monkeypatch):
    monkeypatch.setattr(settings, "view_prune_keep_recent", 30, raising=False)
    monkeypatch.setattr(settings, "view_prune_step", 0.35, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 1_000, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", True, raising=False)

    finished = _finished(40)
    root = {"id": 1000, "role": "user", "content": "next ask"}
    base = finished + [root]
    n_before = len(finished)

    first = None
    prev = None
    for k in range(1, 41):
        live = [{"id": 1001 + j, "role": "tool" if j % 2 else "assistant", "content": "x" * 3000} for j in range(k)]
        view = _prior_turn_prune(base + live, 1000, set(), lambda m: False)
        stubs = _stubbed(view, n_before)
        if first is None:
            first = stubs
            assert first, "the oldest finished rows are stubbed"
        assert stubs == first
        if prev is not None:
            fc = _first_change(prev, view)
            assert fc == -1 or fc >= len(prev)
        prev = view


def test_a_new_root_recomputes_the_cut(monkeypatch):
    monkeypatch.setattr(settings, "view_prune_keep_recent", 30, raising=False)
    monkeypatch.setattr(settings, "view_prune_step", 0.35, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 1_000, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", True, raising=False)

    hist = _finished(40) + [{"id": 1000, "role": "user", "content": "second"}]
    hist += [{"id": 1001 + j, "role": "tool", "content": "y" * 3000, "tool_call_id": f"d{j}"} for j in range(30)]
    hist += [{"id": 2000, "role": "assistant", "content": "second done"}]
    one = _stubbed(_prior_turn_prune(hist[:41], 1000, set(), lambda m: False), 40)
    hist2 = hist + [{"id": 3000, "role": "user", "content": "third"}]
    two = _stubbed(_prior_turn_prune(hist2, 3000, set(), lambda m: False), len(hist))
    assert one < two
