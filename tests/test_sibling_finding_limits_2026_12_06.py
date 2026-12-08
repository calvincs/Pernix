"""Sibling findings (cross_pollinate) stay inside one spawn batch, skip thin
stamped replies, drop the stamp header, and are capped per receiving run.

Field case: a worker running a long sleep received an unrelated one-line
"A done" from a sibling, header and all; and two new workers got four sibling
messages 15 s after spawn, mostly stamp headers from an older batch.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.extensions.orchestration as orch
from core.extensions.orchestration import report
from db import models as db
from sessions.manager import SessionManager

LONG = "Found the root cause: the parser drops the trailing field when the row ends in a delimiter. " * 3


@pytest.fixture
def env(monkeypatch):
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    status: dict[str, str] = {}
    results: dict[str, str] = {}

    monkeypatch.setattr(mgr, "get_status", lambda wid: {"status": status.get(wid, "unknown")})
    monkeypatch.setattr(orch, "_worker_has_output", lambda wid: True)
    monkeypatch.setattr(report, "run_scoped_reflect", lambda wid: ({"verdict": "pass"}, None, 1))
    monkeypatch.setattr(orch, "get_worker_result", lambda wid, _context=None, **_kw: results[wid])

    def add(state: str, batch: str | None, result: str = "") -> str:
        wid = mgr.create_session(title=f"W{len(status)}", session_type="worker", parent_session_id=parent_id)
        report.begin_run(wid, workspace_home=None, reason="spawn", batch=batch)
        parent.worker_ids.append(wid)
        status[wid] = state
        results[wid] = result
        return wid

    def run() -> str:
        return orch.cross_pollinate(_context={"session_id": parent_id})

    return add, run


def _findings(wid: str) -> list[str]:
    return [
        m["content"] for m in db.get_messages(wid) if m["role"] == "system" and "Sibling worker finding" in m["content"]
    ]


def test_shared_inside_one_batch(env):
    add, run = env
    add("idle", "b1", LONG)
    same = add("processing", "b1")
    assert "Cross-pollinated 1" in run()
    assert len(_findings(same)) == 1


def test_not_shared_across_batches(env):
    add, run = env
    add("idle", "old", LONG)
    other = add("processing", "new")
    run()
    assert _findings(other) == []


def test_worker_without_a_batch_gets_nothing(env):
    add, run = env
    add("idle", "b1", LONG)
    legacy = add("processing", None)
    run()
    assert _findings(legacy) == []


@pytest.mark.parametrize(
    "header",
    [
        "# AUTO-STAMPED (reflect=pass; worker did not write an explicit summary)\n",
        report.stamp_header("checks passed"),
    ],
)
def test_short_stamped_reply_is_skipped(env, header):
    add, run = env
    add("idle", "b1", header + "A done")
    sib = add("processing", "b1")
    run()
    assert _findings(sib) == []


def test_header_only_is_skipped(env):
    add, run = env
    add("idle", "b1", report.stamp_header("no grade"))
    sib = add("processing", "b1")
    run()
    assert _findings(sib) == []


def test_recorded_stamp_without_header_line_is_still_a_stamp(real_env):
    """A stamp the harness recorded counts as a stamp whatever its first line."""
    add, run = real_env
    done = add("idle", "b1")
    path = Path(report.load_run(done)["report_path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("A done\n")
    report.record_stamp(done, artifact=path, header="")
    sib = add("processing", "b1")
    run()
    assert _findings(sib) == []


def test_short_written_report_is_still_shared(env):
    """The length floor applies to stamped last replies, not to real reports."""
    add, run = env
    add("idle", "b1", "Port is 8123.")
    sib = add("processing", "b1")
    run()
    assert len(_findings(sib)) == 1


def test_long_stamped_reply_is_shared_without_its_header(env):
    add, run = env
    add("idle", "b1", "# AUTO-STAMPED (reflect=pass; worker did not write an explicit summary)\n" + LONG)
    sib = add("processing", "b1")
    run()
    (msg,) = _findings(sib)
    assert "AUTO-STAMPED" not in msg
    assert "# Worker result (" not in msg
    assert "root cause" in msg


def test_at_most_two_per_receiving_run(env):
    add, run = env
    for _ in range(4):
        add("idle", "b1", LONG)
    sib = add("processing", "b1")
    run()
    assert len(_findings(sib)) == orch._SIBLING_MAX_PER_RUN == 2
    run()
    assert len(_findings(sib)) == 2, "a later check must not top the count back up"


def test_cap_resets_with_a_new_run(env):
    add, run = env
    for _ in range(3):
        add("idle", "b1", LONG)
    sib = add("processing", "b1")
    run()
    assert len(_findings(sib)) == 2
    report.begin_run(sib, workspace_home=None, reason="resume_worker")
    run()
    assert len(_findings(sib)) == 3


@pytest.fixture
def real_env(monkeypatch):
    """No mocked result reader: stamps are real files with a stamp record."""
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    status: dict[str, str] = {}
    monkeypatch.setattr(mgr, "get_status", lambda wid: {"status": status.get(wid, "unknown")})
    monkeypatch.setattr(orch, "_worker_has_output", lambda wid: True)
    monkeypatch.setattr(report, "run_scoped_reflect", lambda wid: ({"verdict": "pass"}, None, 1))

    def add(state: str, batch: str, stamp_body: str | None = None) -> str:
        wid = mgr.create_session(title=f"W{len(status)}", session_type="worker", parent_session_id=parent_id)
        db.add_message(wid, "user", "go")
        run = report.begin_run(wid, workspace_home=None, reason="spawn", batch=batch)
        if stamp_body is not None:
            db.add_message(wid, "assistant", stamp_body)
            path = Path(run["report_path"])
            path.parent.mkdir(parents=True, exist_ok=True)
            header = report.stamp_header("checks passed")
            files = "Files this worker wrote:\n- out/a.csv\n- out/b.csv\n- out/c.csv\n"
            path.write_text(header + stamp_body + "\n\n" + files)
            report.record_stamp(wid, artifact=path, header=header)
        parent.worker_ids.append(wid)
        status[wid] = state
        if state == "idle":
            mgr.get(wid)._turn_id = 1  # it ran; a never-started worker has no result
        return wid

    def run() -> str:
        return orch.cross_pollinate(_context={"session_id": parent_id})

    return add, run


def _consumed(wid: str) -> bool:
    return bool((db.get_session(wid) or {}).get("result_consumed_at"))


def test_real_short_stamp_with_files_block_is_skipped(real_env):
    """The served result pads "A done" past 200 chars with a files block; the
    floor measures the reply itself."""
    add, run = real_env
    done = add("idle", "b1", "A done")
    assert len(orch.get_worker_result(done, _mark_consumed=False)) >= 120
    sib = add("processing", "b1")
    run()
    assert _findings(sib) == []
    assert not _consumed(done)


def test_real_long_stamp_preview_has_no_boilerplate(real_env):
    add, run = real_env
    done = add("idle", "b1", LONG)
    sib = add("processing", "b1")
    run()
    (msg,) = _findings(sib)
    assert "root cause" in msg
    assert "Worker result (" not in msg
    assert "Files this worker wrote" not in msg
    assert not _consumed(done), "a sibling share is not the parent reading the result"


def test_non_consuming_read_leaves_consumption_unset(real_env):
    add, _run = real_env
    wid = add("idle", "b1", LONG)
    orch.get_worker_result(wid, _mark_consumed=False)
    assert not _consumed(wid)
    orch.get_worker_result(wid)
    assert _consumed(wid)


def test_deleted_parent_batches_are_pruned():
    pid = db.create_session(title="gone")
    orch._current_batch(pid, None)
    assert pid in orch._open_batches
    db.delete_session(pid)
    orch._current_batch("parent-y", None)
    assert pid not in orch._open_batches
    orch._close_batch("parent-y")


def test_batch_token_lifecycle():
    class P:
        _turn_id = 4

    p = P()
    a = orch._current_batch("parent-x", p)
    assert orch._current_batch("parent-x", p) == a, "same turn, no await: same batch"
    orch._close_batch("parent-x")
    b = orch._current_batch("parent-x", p)
    assert b != a, "await_workers ends the batch"
    p._turn_id = 5
    assert orch._current_batch("parent-x", p) != b, "a new parent turn starts a new batch"
    orch._close_batch("parent-x")


def test_begin_run_carries_the_batch_forward(env):
    add, _run = env
    wid = add("idle", "b7")
    report.begin_run(wid, workspace_home=None, reason="message_worker")
    assert report.load_run(wid)["batch"] == "b7"
    report.begin_run(wid, workspace_home=None, reason="resume_worker", batch="b8")
    assert report.load_run(wid)["batch"] == "b8"
