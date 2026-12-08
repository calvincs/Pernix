"""Regression — 2026-12-07, check_workers reported the wrong activity.

tool.call events land only when a whole round returns, so in a round of
[grep, rlm_process] the status line named the first unresolved start:
"running grep for 214s" while rlm_process did the work. A worker queued
for an LLM slot read "idle Ns", and the same line then told the parent to
cancel it as a SLOW MODEL.

Pinned here: a parallel round names every tool still running; a queued
worker reads "waiting for an LLM slot", gets no SLOW MODEL advice and
does not count as idle for the stall test; a one-tool round is unchanged.
"""

from __future__ import annotations

import time

import pytest

import core.extensions.orchestration as orch
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


def _running_worker(mgr, tools: list[str], model: str = ""):
    parent = mgr.create_session(title="P")
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent)
    w = mgr.get(wid)
    w._state_v2 = S.PROCESSING
    w._turn_id = 1
    w.model_override = model
    now = time.time() - 214
    w.events.append({"type": "stream.done", "timestamp": now - 5})
    for name in tools:
        w.events.append({"type": "tool.start", "name": name, "timestamp": now})
    return wid, w


def test_a_parallel_round_names_every_running_tool(mgr):
    wid, w = _running_worker(mgr, ["grep", "rlm_process"])
    text = " | ".join(orch._turn_progress(wid, w))
    assert "round of 2 tools running" in text
    assert "grep, rlm_process" in text
    assert "running grep for" not in text


def test_a_parallel_round_with_rlm_shows_the_run(mgr):
    wid, w = _running_worker(mgr, ["grep", "rlm_process"])
    db.create_rlm_run(
        run_id="runabc",
        session_id=wid,
        task="t",
        source_desc="s",
        root_model="m",
        sub_model="m",
        input_chars=10,
        run_dir="rlm/runabc",
    )
    text = " | ".join(orch._turn_progress(wid, w))
    assert "rlm_process run runabc" in text


def test_a_one_tool_round_is_unchanged(mgr):
    wid, w = _running_worker(mgr, ["bash"])
    text = " | ".join(orch._turn_progress(wid, w))
    assert "running bash for 21" in text
    assert "round of" not in text


def test_a_worker_queued_for_a_slot_is_not_a_slow_model(mgr, monkeypatch):
    monkeypatch.setattr(orch, "_slot_wait_seconds", lambda sid: 200.0)
    wid, w = _running_worker(mgr, [], model="some/slow-model")
    row = db.get_session(wid)
    text = " | ".join(orch._model_progress(wid, w, row, idle=600))
    assert "waiting for an LLM slot for 200s" in text
    assert "SLOW MODEL" not in text and "no reply from the model" not in text
    assert orch._worker_idle_seconds(w) == 0

    mgr.get(row["parent_session_id"]).worker_ids = [wid]
    out = orch.check_workers(_context={"session_id": row["parent_session_id"]})
    assert "waiting for an LLM slot for 200s" in out and "idle " not in out
