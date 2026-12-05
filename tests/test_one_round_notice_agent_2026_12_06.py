"""Stuck and repeat notices are one-round, marked as harness notes, and name
the exact call. Signal 3 lets the first retry after a "[transient]" failure
go free.

This file holds the agent half. The compiler half (dropping a row once its
rounds are spent) lives with the compiler and is tested there.
"""

import json

from core.agent import StuckDetector, _call_label, _handle_stuck_signals, _hash_args
from core.tools.registry import ToolRegistry

PREFIX = "Harness note (not from the user): "


def _rows(db, sid):
    return [m for m in db.get_messages(sid) if m["role"] == "system"]


async def test_a_repeat_notice_carries_both_stamps_and_names_one_call():
    from db import models as db

    sid = db.create_session(title="repeat notice")
    root = db.add_message(sid, "user", "fix it")
    calls = [
        {"name": "bash", "arguments": json.dumps({"command": "pytest -q tests/test_parser.py " + "x" * 200})},
        {"name": "file_read", "arguments": json.dumps({"path": "README.md"})},
    ]
    stuck = StuckDetector()
    stuck.matched_call = calls[0]

    action, _ = await _handle_stuck_signals(
        session_id=sid,
        score=0.4,
        repeats=1,
        tool_calls=calls,
        active_tools=["bash", "file_read"],
        nudges_used=0,
        nudge_limit=3,
        turn_user_msg_id=root,
        stuck=stuck,
    )

    assert action == "proceed"
    (row,) = _rows(db, sid)
    assert row["content"].startswith(PREFIX)
    assert "repeating tool calls" in row["content"]
    assert "bash(" in row["content"] and "pytest -q" in row["content"]
    assert "file_read" not in row["content"], "only the call that matched is named"
    meta = json.loads(row["metadata"])
    assert meta["ephemeral_turn"] == root
    # Written before this round's own assistant row, so it needs two
    # assistant rows after it to have been seen by the next call.
    assert meta["ephemeral_rounds"] == 2


async def test_a_stuck_nudge_is_one_round_and_prefixed():
    from db import models as db

    sid = db.create_session(title="stuck nudge")
    root = db.add_message(sid, "user", "fix it")
    call = {"name": "search_web", "arguments": json.dumps({"query": "same thing"})}
    stuck = StuckDetector()

    action, used = await _handle_stuck_signals(
        session_id=sid,
        score=0.9,
        repeats=3,
        tool_calls=[call],
        active_tools=["search_web"],
        nudges_used=0,
        nudge_limit=3,
        turn_user_msg_id=root,
        stuck=stuck,
    )

    assert action == "nudge-and-retry" and used == 1
    (row,) = _rows(db, sid)
    assert row["content"].startswith(PREFIX)
    assert "stuck in a loop" in row["content"]
    assert 'search_web({"query": "same thing"})' in row["content"]
    meta = json.loads(row["metadata"])
    assert meta == {"ephemeral_rounds": 1, "ephemeral_turn": root}


def test_call_label_clips_arguments_at_80_chars():
    label = _call_label({"name": "bash", "arguments": "a" * 200})
    assert label == "bash(" + "a" * 80 + "...)"


def test_a_transient_failure_gets_one_free_identical_retry():
    """The real sequence: call, transient failure, identical retry (free),
    failure again, identical retry (scored by signals 2 and 3)."""
    registry = ToolRegistry()
    registry.exists = lambda name: True
    args = json.dumps({"model": "some/model", "prompt": "hi"})
    call = {"name": "call_model", "arguments": args}
    failures: dict = {}
    stuck = StuckDetector()

    def _fail():
        failures.setdefault("call_model", []).append(_hash_args(args))
        stuck.note_failure_text("call_model", args, "[transient] provider timed out")
        stuck.mark_failure(tool_name="call_model")

    stuck.evaluate("", [call], failures, registry)
    _fail()

    score, repeats = stuck.evaluate("", [call], failures, registry)
    assert score <= 0.3, "the first retry after a transient failure must not read as a repeat"
    assert repeats == 0
    assert not {"tool_cycle", "error_loop"} & stuck.behavioral_flags
    _fail()

    score, repeats = stuck.evaluate("", [call], failures, registry)
    assert {"tool_cycle", "error_loop"} <= stuck.behavioral_flags
    assert score >= 0.8 and repeats == 1


def test_signal_3_still_scores_a_retry_after_a_plain_failure():
    registry = ToolRegistry()
    args = json.dumps({"path": "missing.txt"})
    call = {"name": "file_read", "arguments": args}
    stuck = StuckDetector()
    stuck.note_failure_text("file_read", args, "Error: file not found")

    stuck.evaluate("", [call], {"file_read": [_hash_args(args)]}, registry)
    assert "error_loop" in stuck.behavioral_flags
