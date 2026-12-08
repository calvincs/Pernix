"""Regression — 2026-12-08: deleted sessions kept their job rows and logs.

Outside the incognito path nothing removed a deleted session's job rows or
its `.jobs/<id>/` log folders, so both piled up for ever.

Pinned here:
- A delete removes the log folder at once and keeps the row, `killed`, as a
  short-lived record; the readers answer plainly about the missing log.
- The retention sweep removes those rows after a day, and never a recent
  one, a running one, or one whose session exists (archived included).
- The one-time cleanup at start removes the backlog: orphan final rows and
  orphan folders, keeps the rest, logs a summary the first time, and a
  second run changes nothing.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config import settings
from core import retention, upgrade_cleanup
from core.tools.builtin import jobs_tool
from db import models as db
from sessions.manager import SessionManager


def _start(session_id: str) -> str:
    out = jobs_tool.job_start("sleep 30", _context={"session_id": session_id})
    assert out.startswith("Job started: "), out
    time.sleep(0.3)
    return out.split()[2]


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


def _row(session_id: str, state: str = "done", finished_hours_ago: float | None = 48, created_hours_ago=50) -> str:
    """A job row with a real log folder, without a process."""
    job_id = f"{abs(hash((session_id, state, finished_hours_ago, time.time_ns()))):012x}"[:12]
    folder = Path(settings.workspace_dir) / ".jobs" / job_id
    folder.mkdir(parents=True)
    (folder / "output.log").write_text("out\n")
    db.create_job(job_id, session_id, "", "true", 0, str(folder / "output.log"), 0)
    finished = _ago(finished_hours_ago) if finished_hours_ago is not None else None
    with db.connect_sessions() as conn:
        conn.execute(
            "UPDATE jobs SET state = ?, finished_at = ?, created_at = ? WHERE id = ?",
            (state, finished, _ago(created_hours_ago), job_id),
        )
    return job_id


def _folder(job_id: str) -> Path:
    return Path(settings.workspace_dir) / ".jobs" / job_id


def test_delete_removes_the_folder_and_keeps_a_killed_record():
    mgr = SessionManager()
    sid = mgr.create_session(title="D")
    job_id = _start(sid)
    folder = Path(db.get_job(job_id)["log_path"]).parent
    try:
        mgr.delete_session(sid)
        row = db.get_job(job_id)
        assert row["state"] == "killed" and row["finished_at"]
        assert not folder.exists()
        # The readers say so instead of failing or claiming "no output yet".
        assert "removed with its deleted session" in jobs_tool.job_tail(job_id)
        assert "removed with its deleted session" in jobs_tool._format_job(row, verbose=True)
        assert jobs_tool.take_finished_unnotified(sid) == []
    finally:
        row = db.get_job(job_id)
        if jobs_tool._live_members(jobs_tool._read_containment(row)):
            jobs_tool._terminate_containment(jobs_tool._read_containment(row))


def test_direct_delete_helper_removes_the_folder_too():
    sid = db.create_session(title="H")
    job_id = _row(sid, finished_hours_ago=1)
    jobs_tool.delete_session_and_jobs(sid)
    assert db.get_job(job_id) is not None
    assert not _folder(job_id).exists()


def test_the_sweep_removes_only_old_orphan_records():
    gone = db.create_session(title="gone")
    live = db.create_session(title="live")
    archived = db.create_session(title="archived")
    old = _row(gone, "killed", finished_hours_ago=30)
    old_no_finish = _row(gone, "lost", finished_hours_ago=None, created_hours_ago=30)
    recent = _row(gone, "killed", finished_hours_ago=2)
    running = _row(gone, "running", finished_hours_ago=None, created_hours_ago=72)
    of_live = _row(live, "done", finished_hours_ago=72)
    of_archived = _row(archived, "done", finished_hours_ago=72)
    db.update_session(archived, archived_at=_ago(100))
    with db.connect_sessions() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (gone,))

    counts = retention.prune_cron()

    assert counts["job_tombstones"] == 2
    assert db.get_job(old) is None and db.get_job(old_no_finish) is None
    assert not _folder(old).exists() and not _folder(old_no_finish).exists()
    for keep in (recent, running, of_live, of_archived):
        assert db.get_job(keep) is not None, keep
    for keep in (running, of_live, of_archived):
        assert _folder(keep).exists(), keep


def test_boot_cleanup_removes_the_backlog_once(caplog):
    gone = db.create_session(title="gone")
    live = db.create_session(title="live")
    orphan = _row(gone, "lost", finished_hours_ago=None, created_hours_ago=1)
    running = _row(gone, "running", finished_hours_ago=None)
    of_live = _row(live, "done")
    with db.connect_sessions() as conn:
        conn.execute("DELETE FROM sessions WHERE id = ?", (gone,))
    stray = _folder("0123456789ab")
    stray.mkdir(parents=True)
    (stray / "output.log").write_text("x")

    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        first = upgrade_cleanup.remove_orphan_jobs()
    assert first["first_run"] and first["rows"] >= 1 and first["folders"] >= 2
    assert db.get_job(orphan) is None and not _folder(orphan).exists()
    assert not stray.exists()
    assert db.get_job(running) and _folder(running).exists()
    assert db.get_job(of_live) and _folder(of_live).exists()
    assert any("Upgrade cleanup: orphan jobs:" in r.getMessage() for r in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        second = upgrade_cleanup.remove_orphan_jobs()
    assert second == {"rows": 0, "folders": 0, "first_run": False}
    assert not caplog.records


def test_boot_cleanup_logs_its_summary_even_when_nothing_is_left(caplog, tmp_path):
    db.set_snooze_state(upgrade_cleanup.ORPHAN_JOBS_MARKER, "")
    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        out = upgrade_cleanup.remove_orphan_jobs(workspace=tmp_path / "absent")
    assert out["first_run"]
    assert any("orphan jobs:" in r.getMessage() for r in caplog.records)
