"""A follow-up turn no longer starts with every step of the finished run (2026-12-06).

The run boundary already drops the finished run's thinking, so the prompt
cache is cold there anyway, yet every old tool result and call body was
sent again on every round of the next turn. Rows before the live turn's
root are now stubbed regardless of pressure, except the newest
`view_prune_keep_recent` rows, user rows, pinned and kept rows, and each
finished turn's last assistant row.
"""

from __future__ import annotations

import json

import pytest

from config import settings
from core.context.compaction import PRUNED_MARKER

BIG = "result line\n" * 400  # ~4.8k chars
BODY = "<p>" + "y" * 5_000 + "</p>"


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr("core.context.compiler.model_factor", lambda m: 1.0)
    monkeypatch.setattr(settings, "view_prune_keep_recent", 4, raising=False)
    monkeypatch.setattr(settings, "view_prune_min_chars", 1_000, raising=False)
    monkeypatch.setattr(settings, "view_prune_step", 0.5, raising=False)
    monkeypatch.setattr(settings, "view_prune_prior_turns", True, raising=False)


def _tool_round(db, sid, root, tag, args=None):
    args = args or {"cmd": f"run {tag}"}
    name = "file_write" if "content" in args else "bash"
    db.add_message(
        sid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": f"c{tag}", "name": name, "arguments": json.dumps(args)}]),
        metadata=json.dumps({"parent_user_msg_id": root}),
    )
    db.add_message(
        sid, "tool", f"out {tag}\n" + BIG, tool_call_id=f"c{tag}", metadata=json.dumps({"parent_user_msg_id": root})
    )


def _finished_turn(db, sid, ask, tag, final_args=None):
    root = db.add_message(sid, "user", ask)
    _tool_round(db, sid, root, f"{tag}a")
    _tool_round(db, sid, root, f"{tag}b", {"path": "page.html", "content": BODY})
    if final_args:
        # The run stopped on a call: that call is the turn's last assistant row.
        _tool_round(db, sid, root, f"{tag}z", final_args)
    else:
        db.add_message(
            sid, "assistant", f"{tag} done: " + "summary " * 300, metadata=json.dumps({"parent_user_msg_id": root})
        )
    return root


def _compile(sid, root=None):
    from core.context.compiler import compile_context

    return compile_context(sid, turn_user_msg_id=root, context_budget=1_000_000, max_output_tokens=1000)


def _tool(payload, tag):
    return next(m for m in payload.messages if m.get("tool_call_id") == f"c{tag}")


def _call_args(payload, tag):
    for m in payload.messages:
        for tc in m.get("tool_calls") or []:
            if tc["id"] == f"c{tag}":
                return tc["function"]["arguments"]
    raise AssertionError(tag)


def test_finished_turns_lose_their_bulk_without_pressure(cfg):
    from db import models as db

    sid = db.create_session()
    _finished_turn(db, sid, "first ask", "t1")
    _finished_turn(db, sid, "second ask", "t2", final_args={"path": "last.html", "content": BODY})
    root = db.add_message(sid, "user", "third ask")
    for i in range(3):
        _tool_round(db, sid, root, f"live{i}")
    p = _compile(sid, root)
    # Far below any pressure line, yet the old turns are stubbed.
    assert _tool(p, "t1a")["content"].startswith("[pruned")
    assert PRUNED_MARKER in _call_args(p, "t1b")
    # The newest keep_recent rows of the finished turns (block-aligned) stay
    # whole: 13 rows before the root, keep 4 in blocks of 2, cut at row 8.
    assert not _tool(p, "t2a")["content"].startswith("[pruned")
    # A finished turn's last assistant row stays whole: the reply, or the
    # call the run stopped on.
    assert any(str(m["content"]).startswith("t1 done:") and len(m["content"]) > 1_000 for m in p.messages)
    assert PRUNED_MARKER not in _call_args(p, "t2z")
    # User rows and the live turn stay whole.
    assert [m["content"] for m in p.messages if m["role"] == "user"][:3] == ["first ask", "second ask", "third ask"]
    for i in range(3):
        assert not _tool(p, f"live{i}")["content"].startswith("[pruned")
    # Every call keeps its result.
    call_ids = {tc["id"] for m in p.messages for tc in (m.get("tool_calls") or [])}
    assert call_ids == {m["tool_call_id"] for m in p.messages if m["role"] == "tool"}


def test_the_newest_finished_rows_stay_whole(cfg):
    """A goal continuation right after a run keeps that run's recent results.

    The window counts the rows before the live root (2026-12-07), so the
    live turn's own rows do not push it."""
    from db import models as db

    sid = db.create_session()
    _finished_turn(db, sid, "first ask", "t1")
    root = db.add_message(sid, "user", "continue")
    for i in range(4):
        _tool_round(db, sid, root, f"live{i}")
    p = _compile(sid, root)
    # 6 rows before the root; keep 4 in blocks of 2: the cut is at row 2
    # (the t1a result), so the whole finished run stays whole.
    assert not _tool(p, "t1a")["content"].startswith("[pruned")
    assert not _tool(p, "t1b")["content"].startswith("[pruned")


def test_off_switch(cfg, monkeypatch):
    from db import models as db

    monkeypatch.setattr(settings, "view_prune_prior_turns", False, raising=False)
    sid = db.create_session()
    _finished_turn(db, sid, "first ask", "t1")
    root = db.add_message(sid, "user", "second ask")
    for i in range(4):
        _tool_round(db, sid, root, f"live{i}")
    p = _compile(sid, root)
    assert not any(str(m["content"]).startswith("[pruned") for m in p.messages)


def test_an_injected_correction_is_not_a_turn_boundary(cfg):
    from db import models as db

    sid = db.create_session()
    root = db.add_message(sid, "user", "the ask")
    for i in range(3):
        _tool_round(db, sid, root, f"r{i}")
    db.add_message(sid, "user", "a correction", metadata=json.dumps({"injected": True, "parent_user_msg_id": root}))
    for i in range(3, 6):
        _tool_round(db, sid, root, f"r{i}")
    # No known root: the last real user row opens the live turn.
    p = _compile(sid)
    assert not any(str(m["content"]).startswith("[pruned") for m in p.messages)


def test_rounds_of_the_live_turn_move_the_prior_stubs_only_in_blocks(cfg):
    from db import models as db

    sid = db.create_session()
    _finished_turn(db, sid, "first ask", "t1")
    _finished_turn(db, sid, "second ask", "t2")
    root = db.add_message(sid, "user", "third ask")
    prev = None
    changes = 0
    for i in range(12):
        _tool_round(db, sid, root, f"live{i}")
        p = _compile(sid, root)
        cur = [json.dumps(m, sort_keys=True) for m in p.messages[:-1]]
        if prev is not None and cur[: len(prev)] != prev:
            changes += 1
        prev = cur
        assert _rows_equal(p, _compile(sid, root))
    # The prior turns sit wholly below the protected window after a round
    # or two; from then on nothing earlier changes.
    assert changes <= 1


def _rows_equal(a, b) -> bool:
    return json.dumps(a.messages[:-1], sort_keys=True) == json.dumps(b.messages[:-1], sort_keys=True)
