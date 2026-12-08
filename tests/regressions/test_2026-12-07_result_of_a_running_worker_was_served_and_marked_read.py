"""Regression — 2026-12-07, get_worker_result on a running worker.

The still-running check came after the report-file branch and the
last-assistant-message fallback. A parent that asked for a running
worker's result got an earlier run's report or a mid-run message, and the
call stamped result_consumed_at, so retention treated a result nobody had
read as collected.

Pinned here: a running, a parked or a not-yet-started worker gets a "no
result yet" answer that consumes nothing; a settled worker is served and
stamped; a worker whose spawn failed still gets the FAILED line.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.extensions.orchestration as orch
from core.extensions.orchestration import report
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


def _consumed(wid: str) -> bool:
    return bool((db.get_session(wid) or {}).get("result_consumed_at"))


def _worker(mgr):
    parent = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent)
    return wid, mgr.get(wid)


def test_a_running_worker_is_not_served_and_not_consumed(mgr):
    wid, w = _worker(mgr)
    run = report.begin_run(wid, workspace_home=None, reason="spawn")
    path = Path(run["report_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Earlier report\nOLD_REPORT_SENTINEL\n")
    db.add_message(wid, "user", "go")
    db.add_message(wid, "assistant", "MIDRUN_SENTINEL halfway there")
    w._turn_id = 2
    w._state_v2 = S.PROCESSING

    out = orch.get_worker_result(wid)
    assert "still running" in out
    assert "MIDRUN_SENTINEL" not in out and "OLD_REPORT_SENTINEL" not in out
    assert "get_worker_transcript" in out
    assert not _consumed(wid)

    w._state_v2 = S.IDLE_READY
    w.termination_reason = "complete"
    out = orch.get_worker_result(wid)
    assert "OLD_REPORT_SENTINEL" in out
    assert _consumed(wid)


def test_a_worker_waiting_on_the_user_has_no_result(mgr):
    wid, w = _worker(mgr)
    db.add_message(wid, "assistant", "Which file do you mean?")
    w._turn_id = 1
    w._state_v2 = S.AWAITING_USER
    out = orch.get_worker_result(wid)
    assert "waiting on a user answer" in out and "Which file" not in out
    assert not _consumed(wid)


def test_a_worker_not_yet_started_is_still_running(mgr):
    wid, _w = _worker(mgr)
    out = orch.get_worker_result(wid)
    assert "still running" in out
    assert not _consumed(wid)


def test_a_spawn_failure_reads_as_failed(mgr):
    wid, w = _worker(mgr)
    w.error = "boom at start"
    out = orch.get_worker_result(wid)
    assert "FAILED" in out and "boom at start" in out
