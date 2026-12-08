"""Regression — 2026-12-08: a job stopped by a session delete kept a `running` row.

The delete signalled the job's processes but wrote no row. The row read
`running` until the reconcile found the process gone and called it `lost`,
with no finish time. A job with no time limit shares its wrapper's process
group, so the wrapper died too and no exit code was ever written.

Pinned here: the delete records every job it stops as `killed`, with a finish
time and the notified marker; a row already final keeps its state; a repeat
call writes nothing; the incognito purge still leaves no row.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

from core import incognito
from core.tools.builtin import jobs_tool
from db import models as db
from sessions.manager import SessionManager, get_manager


def _start(session_id: str, wall_seconds: int = 0, context: dict | None = None) -> str:
    ctx = {"session_id": session_id, **(context or {})}
    out = jobs_tool.job_start("sleep 30", wall_seconds=wall_seconds, _context=ctx)
    assert out.startswith("Job started: "), out
    time.sleep(0.3)
    return out.split()[2]


def _alive(job_id: str) -> bool:
    row = db.get_job(job_id)
    return bool(row) and bool(jobs_tool._live_members(jobs_tool._read_containment(row)))


def _cleanup(*job_ids: str) -> None:
    for job_id in job_ids:
        row = db.get_job(job_id)
        if row and _alive(job_id):
            jobs_tool._terminate_containment(jobs_tool._read_containment(row))


def _assert_killed(job_id: str) -> dict:
    row = db.get_job(job_id)
    assert row["state"] == "killed", row
    assert row["finished_at"]
    assert not _alive(job_id)
    return row


def test_delete_records_a_no_limit_job_and_an_unloaded_workers_job_as_killed():
    mgr = SessionManager()
    parent = mgr.create_session(title="P")
    worker = db.create_session(title="W", session_type="worker", parent_session_id=parent)
    jobs = [_start(parent), _start(worker)]
    try:
        mgr.delete_session(parent)
        for job_id in jobs:
            _assert_killed(job_id)
    finally:
        _cleanup(*jobs)


def test_notified_marker_is_written(monkeypatch):
    monkeypatch.setattr(jobs_tool, "_remove_job_dir", lambda job: False, raising=False)
    sid = SessionManager().create_session(title="N")
    job_id = _start(sid)
    try:
        jobs_tool.kill_for_sessions([sid])
        row = _assert_killed(job_id)
        assert (Path(row["log_path"]).parent / "notified").exists()
    finally:
        _cleanup(job_id)


def test_a_job_with_a_limit_ends_killed_not_failed():
    sid = SessionManager().create_session(title="L")
    job_id = _start(sid, wall_seconds=600)
    try:
        jobs_tool.kill_for_sessions([sid])
        row = _assert_killed(job_id)
        assert row["state"] != "failed"
    finally:
        _cleanup(job_id)


def test_a_second_call_changes_nothing():
    sid = SessionManager().create_session(title="R")
    job_id = _start(sid)
    try:
        jobs_tool.kill_for_sessions([sid])
        first = _assert_killed(job_id)
        time.sleep(0.05)
        assert jobs_tool.kill_for_sessions([sid]) == 0
        assert db.get_job(job_id) == first
    finally:
        _cleanup(job_id)


def test_a_final_row_keeps_its_state_code_and_time():
    sid = SessionManager().create_session(title="F")
    done, failed = _start(sid), _start(sid)
    _cleanup(done, failed)
    db.update_job(done, state="done", exit_code=0, finished_at="2026-01-01T00:00:00+00:00")
    db.update_job(failed, state="failed", exit_code=3, finished_at="2026-01-01T00:00:01+00:00")
    before = {j: db.get_job(j) for j in (done, failed)}
    jobs_tool.kill_for_sessions([sid])
    for j, row in before.items():
        assert db.get_job(j) == row


def test_an_exit_recorded_just_before_the_delete_reads_done():
    sid = SessionManager().create_session(title="D")
    job_id = _start(sid)
    try:
        folder = Path(db.get_job(job_id)["log_path"]).parent
        _cleanup(job_id)
        db.update_job(job_id, state="running")  # the reconcile has not run yet
        (folder / "exit_code").write_text("0\n")
        jobs_tool.kill_for_sessions([sid])
        assert db.get_job(job_id)["state"] == "done"
        # And a reconcile leaves a killed row alone.
        other = _start(sid)
        jobs_tool.kill_for_sessions([sid])
        killed = db.get_job(other)
        assert killed["state"] == "killed"
        jobs_tool.reconcile_running_jobs()
        assert db.get_job(other) == killed
    finally:
        _cleanup(job_id)


def test_incognito_purge_leaves_no_job_row():
    sid = get_manager().create_session(title="I", incognito=True)
    ws = str(incognito.workspace_dir(sid))
    job_id = _start(sid, context={"workspace_override": ws})
    try:
        get_manager().delete_session(sid)
        assert db.get_job(job_id) is None
    finally:
        _cleanup(job_id)


def test_a_running_row_with_a_dead_pid_and_no_session_becomes_final(tmp_path):
    proc = subprocess.Popen(["true"])
    proc.wait()
    folder = tmp_path / ".jobs" / "deadbeef0001"
    folder.mkdir(parents=True)
    db.create_job("deadbeef0001", "no-such-session", "", "true", proc.pid, str(folder / "output.log"), 0)
    db.set_snooze_state("detached_job_cursor", "")
    jobs_tool.reconcile_running_jobs()
    assert db.get_job("deadbeef0001")["state"] != "running"


def test_job_kill_does_not_overwrite_a_state_written_meanwhile(monkeypatch):
    """job_kill's writes are guarded on `running`: a reconcile that finalised
    the row while the kill ran keeps its state, and the reply says so."""
    sid = SessionManager().create_session(title="K")
    job_id = _start(sid)
    real = jobs_tool._terminate_containment

    def _racing(rec):
        out = real(rec)
        db.update_job(
            job_id, expected_state="running", state="done", exit_code=0, finished_at="2026-01-01T00:00:00+00:00"
        )
        return out

    monkeypatch.setattr(jobs_tool, "_terminate_containment", _racing)
    try:
        out = jobs_tool.job_kill(job_id, _context={"session_id": sid})
        row = db.get_job(job_id)
        assert row["state"] == "done" and row["exit_code"] == 0, row
        assert "ended as done" in out, out
    finally:
        _cleanup(job_id)
