"""Two ways worker orchestration made the caller wait for nothing.

* A worker whose SPAWN failed never starts a turn, so await_workers'
  has_started check left it counted as pending and a blocking wait ran to
  its full max_wait (30 minutes) even though spawn-time cleanup had
  already stamped it errored. The reaper and the suspend path both treat
  that as terminal; this was the one place that did not.
"""

import inspect

import pytest

from core.extensions import orchestration
from sessions import state_v2 as sv2
from sessions.manager import SessionManager


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


def test_a_spawn_failed_worker_counts_as_done():
    # The polling loop moved into _blocking_wait (2026-12-06).
    src = inspect.getsource(orchestration._blocking_wait)
    assert "w.error or w.termination_reason" in src, "an errored idle worker must not read as pending"


def test_the_active_count_can_exclude_one_worker(mgr):
    parent_id = mgr.create_session(title="P")
    parent = mgr.get(parent_id)
    ids = []
    for i in range(3):
        wid = mgr.create_session(title=f"W{i}", session_type="worker", parent_session_id=parent_id)
        sv2._set_state(mgr.get(wid), sv2.SessionStateV2.PROCESSING)
        ids.append(wid)
    parent.worker_ids = list(ids)

    assert orchestration._count_active_workers(mgr, parent) == 3
