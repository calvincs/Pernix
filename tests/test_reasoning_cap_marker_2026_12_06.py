"""A worker that ends on reasoning_cap must read as unfinished to its parent.

The agent loop ends a turn with termination_reason "reasoning_cap" when the
model spends its whole output budget on reasoning twice and writes nothing.
The parent's resume manifest, get_worker_result's header and the v2 state log
all have to call that INCOMPLETE, not complete.
"""

from __future__ import annotations

import json
import logging

import pytest

import core.extensions.orchestration as orch
from config import settings
from core.extensions.orchestration import report as _report
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import TERMINATION_ROUTED_STATES, SessionManager, _map_termination_to_v2_reason


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    return fresh


def _capped_worker(mgr) -> tuple[str, str]:
    parent_id = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids.append(wid)
    _report.begin_run(wid, workspace_home=None, reason="spawn")
    db.add_message(wid, "user", "go")
    db.add_message(
        wid,
        "assistant",
        "",
        tool_calls=json.dumps([{"id": "c1", "name": "file_write", "arguments": json.dumps({"path": "notes.md"})}]),
    )
    db.add_message(wid, "tool", "Wrote", tool_call_id="c1")
    db.add_message(wid, "assistant", "(no answer: the output budget was used up by reasoning twice, 8192 tokens each)")
    mgr.get(wid).termination_reason = "reasoning_cap"
    return parent_id, wid


def test_the_finalizing_edge_is_declared_and_quiet(caplog):
    with caplog.at_level(logging.WARNING, logger="pernix.sessions"):
        reason, term = _map_termination_to_v2_reason("reasoning_cap")
    assert "Unknown termination_reason" not in caplog.text
    assert term is not sv2.TerminationReason.COMPLETE
    for state in TERMINATION_ROUTED_STATES:
        assert (state, reason) in sv2.TRANSITIONS


def test_the_resume_manifest_says_incomplete(mgr):
    parent_id, wid = _capped_worker(mgr)
    text = mgr._build_resume_message(mgr.get(parent_id))
    line = next(x for x in text.splitlines() if wid in x)
    assert "INCOMPLETE (reasoning_cap" in line, line
    assert "Inspect transcripts" in text


def test_get_worker_result_marks_it_and_lists_files(mgr):
    parent_id, wid = _capped_worker(mgr)
    out = orch.get_worker_result(wid, {"session_id": parent_id})
    assert out.startswith("# INCOMPLETE (worker terminated: reasoning_cap"), out
    assert "- notes.md" in out


async def test_the_stamp_is_marked_incomplete(mgr):
    from pathlib import Path

    _parent_id, wid = _capped_worker(mgr)
    await mgr._finalize_worker(mgr.get(wid))
    text = Path(_report.load_run(wid)["report_path"]).read_text()
    assert text.startswith("# INCOMPLETE (worker terminated: reasoning_cap")
    assert "- notes.md" in text
