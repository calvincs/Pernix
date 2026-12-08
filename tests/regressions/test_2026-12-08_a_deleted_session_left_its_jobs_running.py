"""Regression — 2026-12-08: a deleted session left its jobs running.

A detached job outlives its turn by design. Only the delete of an incognito
session stopped a session's jobs; an ordinary delete left them running with
nobody to read them, for as long as the command ran.

Pinned here: deleting a session stops its jobs and its workers' jobs, also
for a worker that is not loaded in memory. Archiving does not.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from core.tools.builtin import jobs_tool
from db import models as db
from sessions.manager import SessionManager


def _start(session_id: str) -> str:
    out = jobs_tool.job_start("sleep 30", _context={"session_id": session_id})
    assert out.startswith("Job started: "), out
    return out.split()[2]


def _alive(job_id: str) -> bool:
    rec = jobs_tool._read_containment(db.get_job(job_id))
    return bool(jobs_tool._live_members(rec))


def _gone(job_id: str, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while _alive(job_id):
        if time.time() >= deadline:
            return False
        time.sleep(0.05)
    return True


def test_delete_stops_the_session_and_worker_jobs():
    mgr = SessionManager()
    parent = mgr.create_session(title="P")
    loaded = mgr.create_session(title="W1", session_type="worker", parent_session_id=parent)
    mgr.get(parent).worker_ids = [loaded]
    # A worker that exists only in the database (evicted from memory).
    unloaded = db.create_session(title="W2", session_type="worker", parent_session_id=parent)
    jobs = [_start(parent), _start(loaded), _start(unloaded)]
    time.sleep(0.3)
    try:
        assert all(_alive(j) for j in jobs)
        mgr.delete_session(parent)
        for job_id in jobs:
            assert _gone(job_id), job_id
    finally:
        for job_id in jobs:
            if _alive(job_id):
                jobs_tool._terminate_containment(jobs_tool._read_containment(db.get_job(job_id)))


def test_archive_keeps_the_jobs_running():
    mgr = SessionManager()
    sid = mgr.create_session(title="A")
    job_id = _start(sid)
    try:
        db.update_session(sid, archived_at=datetime.now(UTC).isoformat())
        time.sleep(0.3)
        assert _alive(job_id)
    finally:
        jobs_tool.job_kill(job_id, _context={"session_id": sid})
