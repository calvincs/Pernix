"""A worker's stamp and status said too little about what it had done.

The stamp was the last assistant text only: a worker that wrote its files and
ended on a tool call was stamped "(no assistant output)", and a cancelled
worker got no stamp at all, so its parent redid work that was on disk.
check_workers said "processing | idle 40s" without the round or the tool the
worker was sitting in.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import core.extensions.orchestration as orch
from config import settings
from core.extensions.orchestration import report as _report
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state_v2 import _set_state


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    return fresh


def _call(cid: str, tool: str, **args) -> dict:
    return {"id": cid, "name": tool, "arguments": json.dumps(args)}


def _worker(mgr) -> tuple[str, str]:
    parent_id = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids.append(wid)
    return parent_id, wid


def _write_calls(wid: str) -> None:
    """Three writes this run: two succeed, one fails."""
    ws = settings.workspace_dir
    db.add_message(
        wid,
        "assistant",
        "",
        tool_calls=json.dumps(
            [
                _call("c1", "file_write", path=f"{ws}/out/a.py", content="x"),
                _call("c2", "file_edit", path="out/b.py", old_string="a", new_string="b"),
                _call("c3", "file_write", path="out/broken.py", content="y"),
            ]
        ),
    )
    db.add_message(wid, "tool", "Wrote 1 bytes", tool_call_id="c1")
    db.add_message(wid, "tool", "Edited out/b.py", tool_call_id="c2")
    db.add_message(wid, "tool", "Error: permission denied", tool_call_id="c3")
    db.add_message(
        wid,
        "assistant",
        "",
        tool_calls=json.dumps([_call("c4", "use_tool", name="multiedit", arguments={"path": "out/c.md", "edits": []})]),
    )
    db.add_message(wid, "tool", "Applied 0 edits", tool_call_id="c4")


def _stamp_path(wid: str) -> Path:
    return Path(_report.load_run(wid)["report_path"])


async def test_the_stamp_lists_the_files_this_run_wrote(mgr):
    _parent, wid = _worker(mgr)
    # An earlier run wrote a file; it is not this run's work.
    db.add_message(wid, "user", "first task")
    db.add_message(wid, "assistant", "", tool_calls=json.dumps([_call("old", "file_write", path="old.txt")]))
    db.add_message(wid, "tool", "Wrote", tool_call_id="old")
    _report.begin_run(wid, workspace_home=None, reason="resume_worker")
    db.add_message(wid, "user", "go")
    _write_calls(wid)
    w = mgr.get(wid)
    w.termination_reason = "complete"

    await mgr._finalize_worker(w)

    text = _stamp_path(wid).read_text()
    assert "Files this worker wrote:" in text
    assert "- out/a.py" in text  # absolute path shown relative to the workspace
    assert "- out/b.py" in text
    assert "- out/c.md" in text  # through use_tool
    assert "broken.py" not in text  # the write failed
    assert "old.txt" not in text  # an earlier run's file


async def test_a_cancelled_worker_gets_a_stamp_with_its_files(mgr):
    parent_id, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    _write_calls(wid)
    db.add_message(wid, "assistant", "Stage 1 done, starting stage 2")
    w = mgr.get(wid)
    _set_state(w, sv2.S.CANCELLING)

    await mgr._finalize_turn(w, "go", "", was_cancelled=True)

    text = _stamp_path(wid).read_text()
    assert text.startswith("# CANCELLED")
    assert "Stage 1 done, starting stage 2" in text
    assert "- out/a.py" in text
    # And get_worker_result serves it.
    out = orch.get_worker_result(wid, {"session_id": parent_id})
    assert "- out/b.py" in out


async def test_a_report_the_worker_wrote_is_left_alone(mgr):
    _parent, wid = _worker(mgr)
    run = _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    _write_calls(wid)
    own = Path(run["report_path"])
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("my own report")
    w = mgr.get(wid)
    _set_state(w, sv2.S.CANCELLING)

    await mgr._finalize_turn(w, "go", "", was_cancelled=True)

    assert own.read_text() == "my own report"


async def test_no_stamp_lands_in_a_run_opened_after_the_cancel(mgr, monkeypatch):
    """resume_worker can open run N+1 while run N's cancel stamp is being
    built; the stamp must not land at run N+1's report path."""
    _parent, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    db.add_message(wid, "assistant", "partial")
    w = mgr.get(wid)
    w.termination_reason = "cancelled"

    real_block = orch.written_files_block

    def block_then_resume(worker_id):
        _report.begin_run(worker_id, workspace_home=None, reason="resume_worker")
        return real_block(worker_id)

    monkeypatch.setattr(orch, "written_files_block", block_then_resume)
    await mgr._finalize_worker(w)

    assert not _stamp_path(wid).exists()


def test_get_worker_result_names_the_files_of_a_cancelled_run_without_a_stamp(mgr):
    parent_id, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    _write_calls(wid)
    db.add_message(wid, "assistant", "working on it")
    mgr.get(wid).termination_reason = "cancelled"

    out = orch.get_worker_result(wid, {"session_id": parent_id})

    assert "working on it" in out
    assert "Files this worker wrote:" in out
    assert "- out/a.py" in out


def test_check_workers_shows_round_running_tool_and_last_timeout(mgr):
    parent_id, wid = _worker(mgr)
    w = mgr.get(wid)
    _set_state(w, sv2.S.PROCESSING)
    w._turn_id = 1
    w.current_turn_user_msg_id = db.add_message(wid, "user", "go")
    for _ in range(3):
        db.add_message(wid, "assistant", "step")
    now = time.time()
    w.emit_event({"type": "stream.done"})
    w.emit_event({"type": "tool.start", "name": "repl"})
    w.emit_event({"type": "tool.call", "name": "repl", "result": "Error: Tool 'repl' timed out after 120s"})
    w.emit_event({"type": "stream.done"})
    w.emit_event({"type": "tool.start", "name": "bash", "timestamp": now - 42})

    out = orch.check_workers({"session_id": parent_id})

    line = next(x for x in out.splitlines() if wid in x)
    assert f"round 3/{settings.max_tool_rounds}" in line, line
    assert "running bash for 4" in line, line
    assert "last tool timeout: 'repl' timed out after 120s" in line, line


def test_a_finished_tool_is_not_reported_as_running(mgr):
    parent_id, wid = _worker(mgr)
    w = mgr.get(wid)
    _set_state(w, sv2.S.PROCESSING)
    w._turn_id = 1
    w.emit_event({"type": "stream.done"})
    w.emit_event({"type": "tool.start", "name": "bash"})
    w.emit_event({"type": "tool.call", "name": "bash", "result": "ok"})

    out = orch.check_workers({"session_id": parent_id})

    assert "running bash" not in out


# ---------------------------------------------------------------------------
# A worker being deleted or purged is never stamped
# ---------------------------------------------------------------------------


def _mark_incognito_purging(root_id: str, wid: str) -> None:
    from db.database import connect_sessions

    with connect_sessions() as conn:
        conn.execute("UPDATE sessions SET incognito_root = ? WHERE id IN (?, ?)", (root_id, root_id, wid))
    db.mark_purging(root_id)


async def test_a_worker_cancelled_by_its_delete_is_not_stamped(mgr):
    _parent, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    db.add_message(wid, "assistant", "private last words")
    w = mgr.get(wid)
    _set_state(w, sv2.S.CANCELLING)
    stamp = _stamp_path(wid)

    mgr._delete_session_phase1(wid)  # pops the session, as delete does
    await mgr._finalize_turn(w, "go", "", was_cancelled=True)

    assert not stamp.exists()


async def test_a_worker_in_a_purging_incognito_family_is_not_stamped(mgr):
    parent_id, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    db.add_message(wid, "assistant", "private last words")
    _mark_incognito_purging(parent_id, wid)
    w = mgr.get(wid)
    _set_state(w, sv2.S.CANCELLING)

    await mgr._finalize_turn(w, "go", "", was_cancelled=True)

    assert not _stamp_path(wid).exists()


async def test_a_purge_that_starts_while_the_stamp_is_built_stops_the_write(mgr, monkeypatch):
    parent_id, wid = _worker(mgr)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    db.add_message(wid, "assistant", "private last words")
    w = mgr.get(wid)
    w.termination_reason = "cancelled"

    real_block = orch.written_files_block

    def block_then_purge(worker_id):
        _mark_incognito_purging(parent_id, worker_id)
        return real_block(worker_id)

    monkeypatch.setattr(orch, "written_files_block", block_then_purge)
    await mgr._finalize_worker(w)

    assert not _stamp_path(wid).exists()
