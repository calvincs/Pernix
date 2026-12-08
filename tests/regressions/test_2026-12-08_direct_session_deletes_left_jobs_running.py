"""Regression — 2026-12-08: direct session deletes left jobs running.

Five callers deleted a session row with db.delete_session and stopped no
jobs: the worker transcript prune, the RLM run prune (its sidebar session),
the dream journal prune, the cron session prune, and session creation when
the incognito fields fail. A worker or cron session runs tools, so its job
(or a sub-worker's, which the cascade takes along) ran on with nobody to
read it, and its row read `running` until the reconcile called it lost.

Pinned here: each caller goes through jobs_tool.delete_session_and_jobs, and
a session with a running job ends with the process gone and the row
`killed`. The job step never stops the row delete.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest

from core.tools.builtin import jobs_tool
from db import models as db


def _start(session_id: str) -> str:
    out = jobs_tool.job_start("sleep 30", _context={"session_id": session_id})
    assert out.startswith("Job started: "), out
    time.sleep(0.3)
    return out.split()[2]


def _alive(job_id: str) -> bool:
    row = db.get_job(job_id)
    return bool(row) and bool(jobs_tool._live_members(jobs_tool._read_containment(row)))


def _assert_stopped(*job_ids: str) -> None:
    try:
        for job_id in job_ids:
            row = db.get_job(job_id)
            assert row["state"] == "killed", row
            assert not _alive(job_id)
    finally:
        for job_id in job_ids:
            if _alive(job_id):
                jobs_tool._terminate_containment(jobs_tool._read_containment(db.get_job(job_id)))


def _old(days: int = 400) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def _age(sid: str, days: int = 400) -> None:
    with db.connect_sessions() as conn:
        conn.execute("UPDATE sessions SET created_at = ?, updated_at = ? WHERE id = ?", (_old(days), _old(days), sid))


def test_helper_stops_the_family_and_deletes_the_row(caplog):
    parent = db.create_session(title="P")
    child = db.create_session(title="C", session_type="worker", parent_session_id=parent)
    jobs = [_start(parent), _start(child)]
    with caplog.at_level(logging.INFO, logger="pernix.tools.jobs"):
        jobs_tool.delete_session_and_jobs(parent)
    assert db.get_session(parent) is None and db.get_session(child) is None
    _assert_stopped(*jobs)
    assert sum("had 1 job(s): 1 stopped" in r.getMessage() for r in caplog.records) == 2


def test_helper_deletes_the_row_when_the_job_step_fails(monkeypatch):
    sid = db.create_session(title="X")

    def _boom(_sid):
        raise RuntimeError("lookup down")

    monkeypatch.setattr(db, "descendant_ids", _boom)
    jobs_tool.delete_session_and_jobs(sid)
    assert db.get_session(sid) is None


async def test_worker_transcript_prune(monkeypatch):
    from core import retention

    parent = db.create_session(title="P")
    worker = db.create_session(title="W", session_type="worker", parent_session_id=parent)
    sub = db.create_session(title="S", session_type="worker", parent_session_id=worker)
    jobs = [_start(worker), _start(sub)]
    monkeypatch.setattr(db, "list_prunable_worker_ids", lambda *a: [worker, sub])
    monkeypatch.setattr(retention, "_worker_result_manifest", lambda sid, ws: {"worker_id": sid})
    monkeypatch.setattr(db, "upsert_worker_manifest", lambda m: None)
    assert await retention.prune_worker_sessions() >= 1
    assert db.get_session(worker) is None
    _assert_stopped(*jobs)


async def test_rlm_run_prune_takes_its_view_session(monkeypatch, tmp_path):
    from core import retention

    view = db.create_session(title="R", session_type="rlm")
    job_id = _start(view)
    run = {"run_id": "r1", "run_dir": "no-such-run-dir", "ui_session_id": view, "status": "done"}
    monkeypatch.setattr(db, "list_rlm_runs_before", lambda *a, **k: [run])
    monkeypatch.setattr(retention, "_digest_pruned", lambda *a: None)
    monkeypatch.setattr(db, "delete_rlm_run", lambda rid: None)
    assert await retention.prune_rlm_runs() == 1
    assert db.get_session(view) is None
    _assert_stopped(job_id)


def test_dream_journal_prune(monkeypatch):
    from config import settings
    from core.dream import journal

    monkeypatch.setattr(settings, "dream_journal_retention_days", 2)
    sid = db.create_session(title="Dream journal — 2000-01-01", session_type="snooze")
    _age(sid)
    job_id = _start(sid)
    assert journal.prune_old_journals_sync() >= 1
    assert db.get_session(sid) is None
    _assert_stopped(job_id)


def test_cron_session_prune():
    from core import retention

    sid = db.create_session(title="Cron: nightly", session_type="cron")
    worker = db.create_session(title="W", session_type="worker", parent_session_id=sid)
    _age(sid)
    jobs = [_start(sid), _start(worker)]
    counts = retention.prune_cron()
    assert counts["sessions"] >= 1
    assert db.get_session(sid) is None and db.get_session(worker) is None
    _assert_stopped(*jobs)


def test_failed_incognito_setup_deletes_through_the_helper(monkeypatch):
    from sessions import manager as mgr_mod

    seen: list[str] = []
    real = jobs_tool.delete_session_and_jobs
    monkeypatch.setattr(jobs_tool, "delete_session_and_jobs", lambda sid: (seen.append(sid), real(sid)))

    def _fail(session, root):
        raise OSError("no folder")

    monkeypatch.setattr(mgr_mod, "_apply_incognito_fields", _fail)
    with pytest.raises(OSError):
        mgr_mod.SessionManager().create_session(title="I", incognito=True)
    assert len(seen) == 1 and db.get_session(seen[0]) is None


def test_the_rlm_prune_does_not_block_the_loop_on_the_kill():
    """The helper waits on signals; retention must call it off the loop."""
    import inspect

    from core import retention

    src = inspect.getsource(retention.prune_rlm_runs)
    assert "to_thread(delete_session_and_jobs" in src
    assert "db.delete_session(" not in src
    assert asyncio.iscoroutinefunction(retention.prune_rlm_runs)
