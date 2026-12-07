"""scripts/dream_reflect_metrics.py: a read-only, counts-only report."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from config import settings
from db import models as db
from db.database import connect_sessions
from scripts import dream_reflect_metrics as m

STAMP = "\n\nNote: this document was written on 2026-07-01 (159 days ago); it describes the past. Probe live state before stating it as current."


def _hyp(kind: str, status: str, key: str, *, method: str = "", promoted_ref: str | None = None) -> str:
    hid = db.add_dream_hypothesis(kind, f"{status} statement", "[]", evidence_key=key)
    fields = {"status": status}
    if method:
        fields["validation_json"] = json.dumps({"method": method})
    if promoted_ref:
        fields["promoted_ref"] = promoted_ref
    db.update_dream_hypothesis(hid, **fields)
    return hid


def _seed() -> str:
    sid = db.create_session(title="metrics")
    _hyp("contradiction", "promoted", "a@1#x|b@2#y", method="structured_judge", promoted_ref="archived:a@1")
    _hyp("contradiction", "refuted", "c@3#z", method="structured_judge")
    _hyp("memory_stale", "expired", "c@3#z", method="memory_resolve")
    _hyp("contradiction", "pending", "d@4#w")
    for tool, text in (("file_read", "doc body" + STAMP), ("bash", "cat output" + STAMP), ("recall", "hits" + STAMP)):
        db.add_message(sid, "tool", text, metadata=json.dumps({"tool": tool}))
    db.add_message(sid, "tool", "plain result", metadata=json.dumps({"tool": "file_read"}))
    db.add_message(sid, "reflect", json.dumps({"verdict": "pass", "reflect_mode": "checks"}))
    db.add_post_mortem(
        session_id=sid,
        attempt=1,
        verdict="unchecked",
        failure_cause="none",
        confidence=0.0,
        reflect_model="",
        reflect_latency_ms=0,
        scout_viability=None,
        execution_mode=None,
        payload_json=json.dumps({"reflect_mode": "turn_close"}),
        outcome_source="gate",
    )
    return sid


def _collect(since: str) -> dict:
    conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True)
    try:
        return m.collect(conn, since)
    finally:
        conn.close()


def test_the_report_counts_what_the_week_one_review_asks_for():
    _seed()
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    r = _collect(since)

    assert r["dream_judge"] == {"judge_calls": 2, "ended_in_applied_archive": 1}
    assert r["dream_statuses"] == {"expired": 1, "pending": 1, "promoted": 1, "refuted": 1}
    assert r["evidence_keys"] == {"repeated_keys": 1, "rows_sharing_a_key": 2}
    assert r["open_question_rows_created"] == 0
    assert r["turn_outcomes"] == {"unchecked": 1}
    assert r["turn_outcome_sources"] == {"gate": 1}
    assert r["reflect_grades"] == {
        "post_mortems_from_a_model": 0,
        "grader_latency_ms": 0,
        "reflect_rows_not_from_worker_checks": 0,
    }
    stamps = r["source_stamps"]
    assert (stamps["total"], stamps["file_read"], stamps["shell_read"], stamps["recall"]) == (3, 1, 1, 1)
    assert stamps["tool_results_in_window"] == 4


def test_a_model_grade_and_an_open_question_are_counted_when_present():
    sid = _seed()
    _hyp("open_question", "pending", "")
    db.add_message(sid, "reflect", json.dumps({"verdict": "retry", "reflect_mode": "deferred"}))
    db.add_post_mortem(
        session_id=sid,
        attempt=1,
        verdict="retry",
        failure_cause="agent",
        confidence=0.7,
        reflect_model="some-model",
        reflect_latency_ms=1200,
        scout_viability=None,
        execution_mode=None,
        payload_json=json.dumps({"reflect_mode": "deferred"}),
        outcome_source="llm",
    )
    r = _collect((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    assert r["open_question_rows_created"] == 1
    assert r["reflect_grades"] == {
        "post_mortems_from_a_model": 1,
        "grader_latency_ms": 1200,
        "reflect_rows_not_from_worker_checks": 1,
    }


def test_rows_before_the_window_are_left_out_and_nothing_is_written(capsys):
    _seed()
    with connect_sessions() as conn:
        before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    assert m.main(["--since", future, "--db", settings.db_path]) == 0
    out = capsys.readouterr().out
    assert "source_stamps: total=0" in out and "judge_calls=0" in out
    assert "statement" not in out, "counts only, never row text"
    with connect_sessions() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == before
