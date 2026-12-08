"""A background job ended and nothing told the agent (2026-12-06).

Three long media sessions never used job_start: the tool read as "heavy
compute" only, and a job's end had to be polled for. Agents blocked in bash
for 3-5 minute media jobs instead. Now:

- take_finished_unnotified() hands the agent loop each finished job once,
  marked by a `notified` file beside exit_code;
- job_status / job_tail that show a final state mark it too, so a job the
  agent already looked at is not announced again;
- job_status(job_id, wait_s=N) waits for the end, and gives way to a user
  message or a cancel;
- job_start says to use it for anything over about a minute.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import settings
from core.tools.builtin import jobs_tool
from core.tools.registry import resolve_timeout
from db import models as db


def _ctx():
    return {"session_id": db.create_session(title="job notice")}


def _start(cmd, ctx, **kw):
    out = jobs_tool.job_start(cmd, _context=ctx, **kw)
    assert out.startswith("Job started: "), out
    return out.split()[2]


def _wait_final(job_id, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = jobs_tool._refresh(db.get_job(job_id))
        if job["state"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never ended")


def _marker(job_id) -> Path:
    return Path(db.get_job(job_id)["log_path"]).parent / "notified"


def test_no_jobs_means_no_notice():
    assert jobs_tool.take_finished_unnotified(_ctx()["session_id"]) == []
    assert jobs_tool.take_finished_unnotified("") == []


def test_a_finished_job_is_announced_once_with_its_details():
    ctx = _ctx()
    job_id = _start("echo first; echo last line", ctx, name="render")
    deadline = time.time() + 15
    found = []
    while time.time() < deadline and not found:
        found = jobs_tool.take_finished_unnotified(ctx["session_id"])
        time.sleep(0.05)
    assert len(found) == 1
    row = found[0]
    assert row["id"] == job_id and row["name"] == "render"
    assert row["state"] == "done" and row["exit_code"] == 0
    for key in ("started_at", "finished_at", "log_path", "elapsed"):
        assert key in row
    assert row["last_lines"][-1] == "last line"
    assert _marker(job_id).exists()
    assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []


def test_a_running_job_is_not_announced():
    ctx = _ctx()
    job_id = _start("sleep 30", ctx)
    try:
        assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []
        assert not _marker(job_id).exists()
    finally:
        jobs_tool.job_kill(job_id, _context=ctx)


def test_a_job_the_agent_already_checked_is_not_announced():
    ctx = _ctx()
    seen = _start("echo a", ctx)
    tailed = _start("echo b", ctx)
    _wait_final(seen)
    _wait_final(tailed)
    assert "state=done" in jobs_tool.job_status(seen, _context=ctx)
    assert "state=done" in jobs_tool.job_tail(tailed, _context=ctx)
    assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []


def test_a_killed_job_is_not_announced():
    ctx = _ctx()
    job_id = _start("sleep 30", ctx)
    time.sleep(0.3)
    jobs_tool.job_kill(job_id, _context=ctx)
    assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []


def test_an_old_job_is_marked_silently(monkeypatch):
    ctx = _ctx()
    job_id = _start("true", ctx)
    _wait_final(job_id)
    monkeypatch.setattr(jobs_tool, "_NOTICE_MAX_AGE_S", -1)
    assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []
    assert _marker(job_id).exists()


def test_the_notice_can_be_switched_off(monkeypatch):
    ctx = _ctx()
    job_id = _start("true", ctx)
    _wait_final(job_id)
    monkeypatch.setattr(settings, "jobs_finish_notice", False)
    assert jobs_tool.take_finished_unnotified(ctx["session_id"]) == []
    assert not _marker(job_id).exists()


# --- job_status(wait_s) ---------------------------------------------------------


def test_wait_returns_when_the_job_ends(monkeypatch):
    monkeypatch.setattr(jobs_tool, "_WAIT_POLL_S", 0.1)
    ctx = _ctx()
    job_id = _start("sleep 1; echo finished", ctx)
    t0 = time.monotonic()
    out = jobs_tool.job_status(job_id, wait_s=30, _context=ctx)
    assert time.monotonic() - t0 < 10
    assert "state=done" in out and "finished" in out
    assert _marker(job_id).exists()


def test_wait_gives_up_at_wait_s(monkeypatch):
    monkeypatch.setattr(jobs_tool, "_WAIT_POLL_S", 0.1)
    ctx = _ctx()
    job_id = _start("sleep 30", ctx)
    try:
        out = jobs_tool.job_status(job_id, wait_s=1, _context=ctx)
        assert "state=running" in out and "still running after waiting 1s" in out
        assert not _marker(job_id).exists()
    finally:
        jobs_tool.job_kill(job_id, _context=ctx)


def test_wait_is_capped_by_the_constant(monkeypatch):
    monkeypatch.setattr(jobs_tool, "_WAIT_POLL_S", 0.1)
    monkeypatch.setattr(jobs_tool, "JOBS_STATUS_MAX_WAIT_S", 1)
    ctx = _ctx()
    job_id = _start("sleep 30", ctx)
    try:
        t0 = time.monotonic()
        out = jobs_tool.job_status(job_id, wait_s=600, _context=ctx)
        assert time.monotonic() - t0 < 5 and "waiting 1s" in out
    finally:
        jobs_tool.job_kill(job_id, _context=ctx)


@pytest.mark.parametrize("what", ["user_message", "cancel"])
def test_wait_gives_way_to_the_user_and_to_cancel(monkeypatch, what):
    monkeypatch.setattr(jobs_tool, "_WAIT_POLL_S", 0.1)
    ctx = _ctx()
    session = SimpleNamespace(user_steer_seq=0, cancel_requested=False)

    class _Mgr:
        def get(self, sid):
            return session if sid == ctx["session_id"] else None

    monkeypatch.setattr("sessions.manager.get_manager", lambda: _Mgr())
    job_id = _start("sleep 30", ctx)
    try:

        def _poke():
            if what == "cancel":
                session.cancel_requested = True
            else:
                session.user_steer_seq += 1

        threading.Timer(0.5, _poke).start()
        t0 = time.monotonic()
        out = jobs_tool.job_status(job_id, wait_s=60, _context=ctx)
        assert time.monotonic() - t0 < 10
        assert "stopped waiting" in out
        assert ("user message" in out) if what == "user_message" else ("cancelled" in out)
    finally:
        jobs_tool.job_kill(job_id, _context=ctx)


def test_registration_covers_the_longest_wait_and_keeps_order():
    from unittest.mock import MagicMock

    reg = MagicMock()
    jobs_tool.register(reg)
    calls = [c.kwargs for c in reg.register.call_args_list]
    assert [c["name"] for c in calls] == ["job_start", "job_status", "job_tail", "job_kill"]
    status = calls[1]
    assert resolve_timeout(status["timeout"]) > jobs_tool.JOBS_STATUS_MAX_WAIT_S
    assert "wait_s" in status["parameters"]["properties"]
    start = calls[0]["description"]
    assert "over about a minute" in start and "start of your next round after it ends" in start


def test_job_start_result_says_a_notice_comes():
    ctx = _ctx()
    out = jobs_tool.job_start("true", _context=ctx)
    assert "start of your next round after it ends" in out and "wait_s" in out
