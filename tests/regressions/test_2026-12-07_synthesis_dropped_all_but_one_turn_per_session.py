"""Regression — 2026-12-07, synthesis treated a session's turns as retries.

run() grouped unsynthesized post-mortems by session alone and attributed
only the highest attempt, so with one record per turn every other turn of
a session in the batch was marked superseded and logged as "N retry
attempts". Rows now group by (session, turn_user_msg_id); only attempts of
the same turn collapse. Unanchored turn-close rows stand alone, and older
unanchored rows keep the per-session dedupe.
"""

from __future__ import annotations

import json

from core import synthesis
from db import models as db


def _pm(sid: str, *, attempt: int = 1, tool: str, turn: int | None = None, mode: str = "turn_close") -> str:
    payload: dict = {"tool_summary": {tool: {"calls": 1, "failures": 0}}, "reflect_mode": mode}
    if turn is not None:
        payload["turn_user_msg_id"] = turn
    return db.add_post_mortem(
        session_id=sid,
        attempt=attempt,
        verdict="unchecked",
        failure_cause="none",
        confidence=0.5,
        reflect_model="",
        reflect_latency_ms=0,
        scout_viability=None,
        execution_mode=None,
        payload_json=json.dumps(payload),
        outcome_source="gate",
    )


def test_four_turns_of_one_session_are_all_attributed():
    synthesis.run()
    sid = db.create_session(title="t")
    db.delete_signal("tool", "turns-tool")
    ids = [_pm(sid, tool="turns-tool", turn=t) for t in (11, 22, 33, 44)]

    stats = synthesis.run()
    assert stats.processed == 4
    assert stats.superseded == 0
    assert db.get_signal("tool", "turns-tool")["successes"] == 4
    assert all(db.get_post_mortem(i)["synthesized_at"] for i in ids)


def test_attempts_of_one_turn_still_collapse():
    synthesis.run()
    sid = db.create_session(title="t")
    a = _pm(sid, attempt=1, tool="retry-tool", turn=7)
    b = _pm(sid, attempt=2, tool="retry-tool", turn=7)

    stats = synthesis.run()
    assert stats.processed == 1
    assert stats.superseded == 1
    assert db.get_post_mortem(a)["synthesized_at"] and db.get_post_mortem(b)["synthesized_at"]


def test_unanchored_rows():
    synthesis.run()
    old = db.create_session(title="t")
    _pm(old, attempt=1, tool="old-tool", mode="sync")
    _pm(old, attempt=2, tool="old-tool", mode="sync")
    stats = synthesis.run()
    assert (stats.processed, stats.superseded) == (1, 1)

    new = db.create_session(title="t")
    _pm(new, tool="new-tool")
    _pm(new, tool="new-tool")
    stats = synthesis.run()
    assert (stats.processed, stats.superseded) == (2, 0)


def test_a_zero_call_tool_entry_is_ignored():
    row = {"payload_json": json.dumps({"tool_summary": {"x": {"calls": 0, "failures": 0, "rejected": 2}}})}
    assert synthesis.attribute(row) == []
