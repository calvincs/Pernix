"""Three harness misfires from one session (c8152c896a11, 2026-11-05).

1. Grading a half-done turn. The turn ended with a status line while workers
   ran; a worker-resume turn then did the rest. At the 300s quiet mark the
   pending grade judged the partial turn "retry" — a false bell notification —
   and the resume turn that wrote the real answer was never graded (resume
   turns are skipped so they cannot cancel this grade). The grade now waits
   for the resume chain to settle and stretches its window over it. (The LLM
   grade is gone since the reflect overhaul; its tests went with it.)
2. A false "stalled" worker. A 6.5-minute rlm_process never touched the
   worker session, so await_workers reported it idle > 120s and gave up.
3. "Finished with no output". check_workers printed 8-char ids and every
   lookup was exact, so the short id matched nothing.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


# --- 2. RLM progress is worker activity -----------------------------------


def test_rlm_progress_touches_the_running_session(mgr):
    from core.extensions.rlm import _make_progress_fn

    s = mgr.get(mgr.create_session(title="W"))
    s.last_activity_time = time.time() - 400
    progress = _make_progress_fn("run-x", None, s.session_id)

    progress({"type": "heartbeat", "iteration": 1, "subcalls": 0})

    assert s.idle_seconds < 5


# --- 3. worker ids --------------------------------------------------------


def _parent_and_worker(mgr):
    parent_id = mgr.create_session(title="P")
    worker_id = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids = [worker_id]
    mgr.get(worker_id)._turn_id = 1  # it ran; a never-started worker has no result
    return parent_id, worker_id


def test_a_unique_prefix_resolves_to_the_full_id(mgr):
    from core.extensions.orchestration import _resolve_worker_id

    parent_id, worker_id = _parent_and_worker(mgr)
    assert _resolve_worker_id(worker_id[:8], {"session_id": parent_id}) == (worker_id, "")


def test_an_exact_id_passes_through(mgr):
    from core.extensions.orchestration import _resolve_worker_id

    parent_id, worker_id = _parent_and_worker(mgr)
    assert _resolve_worker_id(worker_id, {"session_id": parent_id}) == (worker_id, "")
    # Any session id is exact — the generic /resume route depends on it.
    assert _resolve_worker_id(parent_id, None) == (parent_id, "")


def test_an_unknown_id_is_an_error_not_no_output(mgr):
    from core.extensions.orchestration import _resolve_worker_id, get_worker_result

    parent_id, _ = _parent_and_worker(mgr)
    _, err = _resolve_worker_id("zzzzzzzz", {"session_id": parent_id})
    assert err.startswith("Error: no worker")
    out = get_worker_result("zzzzzzzz", _context={"session_id": parent_id})
    assert "no output" not in out and out.startswith("Error:")


def test_get_worker_result_accepts_the_short_id(mgr):
    from core.extensions.orchestration import get_worker_result

    parent_id, worker_id = _parent_and_worker(mgr)
    db.add_message(worker_id, "assistant", "Wrote yt_summaries/x_summary.md")
    out = get_worker_result(worker_id[:8], _context={"session_id": parent_id})
    assert "Wrote yt_summaries/x_summary.md" in out


def test_check_workers_prints_full_ids(mgr):
    from core.extensions.orchestration import check_workers

    parent_id, worker_id = _parent_and_worker(mgr)
    assert f"- {worker_id} " in check_workers(_context={"session_id": parent_id})
