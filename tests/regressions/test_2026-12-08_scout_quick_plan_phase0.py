"""2026-12-08 scout review, Phase 0: the quick plan on later turns.

A replay of real later turns found the quick plan's memory block was noise
or repetition most of the time: no score floor ("how are you" injected 0.1
hits), a bare "yes" pulled a 11.4-score security entry, 17 of 28 hits came
from the session's own writes, pitfalls repeated a memory hit, recall and
lessons ran one after the other, entries were cut mid-sentence at 1800
chars, the search counted as a memory hit and ignored the session's space,
a dead tool list rode along, and the previous verdict appeared twice (turn
ledger and [APPROACH]). Nothing recorded what was shown.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from core.memory.format import MemoryEntry
from core.memory.search import SearchResult
from core.scout import runner
from core.scout.report import ScoutReport, SessionBrief
from db import models as db


class _Store:
    """Memory store stub: fixed search results, records its calls."""

    def __init__(self, results=None, lessons=None, delay=0.0):
        self.results = results or []
        self.lessons = lessons or []
        self.calls: list[dict] = []
        self.delay = delay

    def search(self, query, mode="hybrid", limit=10, after_epoch=None, _track_hits=True, **kw):
        self.calls.append({"query": query, "limit": limit, "_track_hits": _track_hits, **kw})
        if self.delay:
            time.sleep(self.delay)
        return list(self.results)[:limit]

    def search_lessons(self, query, limit=5, _track_hits=True):
        if self.delay:
            time.sleep(self.delay)
        return list(self.lessons)[:limit]

    def recall(self, query, top=5, min_score=0.0):
        return ""


def _hit(file_name, epoch, score, content):
    return SearchResult(
        entry=MemoryEntry(file_name=file_name, content=content, epoch=epoch), score=score, source="bm25"
    )


@pytest.fixture
def store(monkeypatch):
    s = _Store()
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: s)
    monkeypatch.setattr("config.settings.scout_first_turn_only", True)
    return s


def _scouted_session() -> str:
    """A session whose one LLM scout already ran (later turns plan without it)."""
    sid = db.create_session()
    db.add_message(sid, "scout", '{"type": "scout.done", "from_fallback": false}')
    return sid


def _quick(message, sid, session_type="normal"):
    return runner._build_fallback_report(
        message, SessionBrief(session_id=sid, turn_count=3, session_type=session_type), reason="no_llm", session_id=sid
    )


# 0.1 ---------------------------------------------------------------------


def test_hits_under_the_floor_are_not_shown(store):
    sid = db.create_session()
    store.results = [_hit("pernix.notes", 1, 0.4, "weak noise entry"), _hit("pernix.notes", 2, 2.5, "a real fact")]
    report = _quick("tell me about the deploy", sid)
    assert "a real fact" in report.memory_context
    assert "weak noise entry" not in report.memory_context


# 0.2 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "yes",
        "ok thanks!",
        "Sounds good, go ahead.",
        "[Worker abc12345 notification]\nall done",
        "[Watched workers have completed] collect them",
        "[view_image] two pictures",
        "[User answered your question]\nblue",
        "[goal continuation 2/5] The goal is still active",
    ],
)
def test_harness_text_and_bare_acks_get_no_recall_or_lessons(store, message):
    sid = _scouted_session()
    store.results = [_hit("pernix.security", 1, 11.4, "security entry")]
    store.lessons = [_hit("pernix.lessons", 9, 3.0, "a lesson")]
    report = asyncio.run(runner.run_scout(sid, message, SessionBrief(session_id=sid, turn_count=3)))
    assert report.memory_context == ""
    assert "a lesson" not in report.known_pitfalls
    assert store.calls == []


def test_a_short_real_question_still_gets_recall(store):
    assert not runner.skip_quick_recall("yes, and what port does the box use?")


# 0.3 ---------------------------------------------------------------------


def test_entries_this_session_wrote_are_skipped(store):
    sid = db.create_session()
    store.results = [
        _hit("pernix.projects", 1, 4.1, f"table picks\n[Provenance: session {sid}, msgs 3 — tool-verified]"),
        _hit("pernix.notes", 2, 3.0, "saved by hand here"),
        _hit("pernix.notes", 3, 2.0, "from another session"),
    ]
    db.set_snooze_state(f"manual_save:{sid}", "1")
    db.add_message(sid, "tool", "SAVED file=pernix.notes epoch=2 VERIFY=OK")
    report = _quick("what did we pick", sid)
    assert "table picks" not in report.memory_context
    assert "saved by hand here" not in report.memory_context
    assert "from another session" in report.memory_context


def test_an_entry_already_shown_comes_back_as_a_reference(store):
    sid = db.create_session()
    store.results = [_hit("pernix.notes", 5, 3.0, "the full text of the entry")]
    first = _quick("first ask", sid)
    db.log_scout_deliveries(sid, 1, first.delivered)
    second = _quick("second ask", sid)
    assert "the full text of the entry" not in second.memory_context
    assert "pernix.notes@5" in second.memory_context
    assert [d["channel"] for d in second.delivered] == ["memory_ref"]


# 0.4 / 0.5 ----------------------------------------------------------------


def test_a_pitfall_that_is_a_memory_hit_is_dropped(store, monkeypatch):
    monkeypatch.setattr("core.lessons.capability_line", lambda: "")
    sid = _scouted_session()
    shared = _hit("pernix.lessons", 7, 3.0, "never run the migration twice")
    store.results = [shared]
    store.lessons = [shared, _hit("pernix.lessons", 8, 2.0, "check the port first")]
    report = asyncio.run(runner.run_scout(sid, "run the migration", SessionBrief(session_id=sid, turn_count=3)))
    assert "never run the migration twice" in report.memory_context
    assert "never run the migration twice" not in report.known_pitfalls
    assert "check the port first" in report.known_pitfalls
    channels = sorted(d["channel"] for d in report.delivered)
    assert channels == ["memory", "pitfalls"]


def test_recall_and_lessons_run_side_by_side(store):
    sid = _scouted_session()
    store.delay = 0.3
    store.results = [_hit("pernix.notes", 1, 2.0, "x fact")]
    store.lessons = [_hit("pernix.lessons", 2, 2.0, "y lesson")]
    t0 = time.monotonic()
    asyncio.run(runner.run_scout(sid, "what about the thing", SessionBrief(session_id=sid, turn_count=3)))
    # Sequential would be >= 0.6 s.
    assert time.monotonic() - t0 < 0.55


# 0.6 / 0.7 ----------------------------------------------------------------


def test_whole_entries_at_most_two_and_no_hit_counting(store, monkeypatch):
    sid = db.create_session()
    monkeypatch.setattr("core.spaces.space_slug_for_session", lambda s: "alpha")
    long_text = "word " * 600  # 3000 chars, past the old 1800 cut
    store.results = [
        _hit("pernix.a", 1, 5.0, long_text + "END-A"),
        _hit("pernix.b", 2, 4.0, "second"),
        _hit("pernix.c", 3, 3.0, "third"),
    ]
    report = _quick("long question", sid)
    assert "END-A" in report.memory_context
    assert "second" in report.memory_context
    assert "third" not in report.memory_context
    assert store.calls[0]["_track_hits"] is False
    assert store.calls[0]["space_slug"] == "alpha"


# 0.8 ----------------------------------------------------------------------


def test_the_quick_plan_carries_no_tool_list(store):
    sid = db.create_session()
    report = _quick("anything", sid)
    assert report.recommended_tools == []
    assert report.tool_rationale == ""


def test_the_ui_copes_with_an_empty_tool_list():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "static/js/app.js").read_text()
    assert "const what = count ? `${count} tools${cache}` : (source || 'no tools');" in js
    assert "`scout — ${ms}ms${cache}`" in js


# 0.9 ----------------------------------------------------------------------


def test_approach_dropped_where_the_ledger_carries_the_verdict(store, monkeypatch):
    monkeypatch.setattr(runner, "_prior_turn_verdict_block", lambda sid: "[PRIOR] strategy: x")
    monkeypatch.setattr("config.settings.turn_ledger_enabled", True)
    sid = db.create_session()
    assert _quick("q", sid, "normal").approach_guidance == ""
    assert _quick("q", sid, "cron").approach_guidance == ""
    assert "strategy: x" in _quick("q", sid, "worker").approach_guidance
    monkeypatch.setattr("config.settings.turn_ledger_enabled", False)
    assert "strategy: x" in _quick("q", sid, "normal").approach_guidance


# 0.10 ---------------------------------------------------------------------


def test_delivery_rows_are_logged_and_marked_at_turn_close(store):
    from core.turn_close import mark_delivery_use

    sid = db.create_session()
    uid = db.add_message(sid, "user", "what port")
    db.log_scout_deliveries(
        sid,
        uid,
        [
            {
                "entry_key": "pernix.infra@1",
                "score": 3.2,
                "channel": "memory",
                "content": "gateway listens on port 8090 behind nginx",
            },
            {
                "entry_key": "pernix.misc@2",
                "score": 1.5,
                "channel": "memory",
                "content": "unrelated gardening schedule tomatoes",
            },
        ],
    )
    db.add_message(sid, "assistant", "The gateway listens on 8090 behind nginx.")
    assert mark_delivery_use(sid, uid) == 2
    rows = {r["entry_key"]: r for r in db.scout_deliveries_for_turn(sid, uid)}
    assert rows["pernix.infra@1"]["used"] == 1 and rows["pernix.infra@1"]["overlap"] > 0.5
    assert rows["pernix.misc@2"]["used"] == 0


def test_the_manager_logs_what_the_briefing_showed(store):
    from sessions.manager import _log_scout_deliveries
    from sessions.state import AgentSession

    sid = db.create_session()
    session = AgentSession(session_id=sid)
    session.current_turn_user_msg_id = 42
    report = ScoutReport(delivered=[{"entry_key": "f@1", "score": 2.0, "channel": "memory", "content": "c"}])
    _log_scout_deliveries(session, report)
    assert [r["entry_key"] for r in db.scout_deliveries_for_turn(sid, 42)] == ["f@1"]


def test_delivery_and_gate_rows_go_with_the_session():
    sid = db.create_session()
    db.log_scout_deliveries(sid, 1, [{"entry_key": "f@1", "score": 1.0, "channel": "memory", "content": "c"}])
    db.log_scout_gate_shadow(sid, 1, status="ok", mode="none")
    db.delete_session(sid)
    assert db.scout_deliveries_for_turn(sid, 1) == []
    assert db.scout_gate_shadow_rows(sid) == []

    sid2 = db.create_session()
    db.log_scout_deliveries(sid2, 1, [{"entry_key": "f@1", "score": 1.0, "channel": "memory", "content": "c"}])
    db.log_scout_gate_shadow(sid2, 1, status="ok", mode="none")
    removed = db.purge_session_rows([sid2])
    assert removed.get("scout_deliveries") == 1 and removed.get("scout_gate_shadow") == 1


def test_migration_55_is_last_and_ascending():
    from db import database

    versions = [m[0] for m in database.MIGRATIONS]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)
    assert versions[-1] == 55


# 0.11 ---------------------------------------------------------------------


def test_the_agent_logs_cold_tokens_on_the_first_round():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "core/agent.py").read_text()
    assert "agent.turn_cold session=%s cold_tokens=%d" in src
    assert src.count("_turn_cold_logged = True") == 1
