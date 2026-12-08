"""Regression — 2026-12-07, a burst of spawns let one worker past the cap.

Two causes. A worker just created sits in IDLE_READY ("idle") until its
first prompt runs, and the active count skipped "idle". And the new id
reaches parent.worker_ids only through a call queued on the event loop, so
the next spawn in the same round did not see it at all. Five spawn_worker
calls in one round with max_concurrent_workers=4 gave five workers.

Pinned here: spawned-but-unstarted workers are reserved under the spawn
lock and count; a worker parked on a user answer counts; a finished or a
reaped worker does not.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import core.extensions.orchestration as orch
from sessions import state_v2 as sv2
from sessions.manager import SessionManager

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("config.settings.max_concurrent_workers", 4)
    monkeypatch.setattr("core.llm.client._get_semaphore_stats", lambda: {"capacity": 99})
    monkeypatch.setattr(fresh, "prompt", AsyncMock())
    monkeypatch.setattr(orch, "_reserved", {})
    return fresh


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()
    asyncio.set_event_loop(None)


def _spawn(parent_id, loop, n):
    return orch.spawn_worker(f"task {n}", title=f"W{n}", _context={"session_id": parent_id, "_loop": loop})


def test_a_fifth_spawn_in_one_round_is_refused(mgr, loop):
    parent_id = mgr.create_session(title="Parent")
    parent = mgr.get(parent_id)
    parent._state_v2 = S.PROCESSING

    # The loop is not running: every _start and worker_ids.append is held back.
    outs = [_spawn(parent_id, loop, n) for n in range(5)]
    assert all(o.startswith("Worker spawned:") for o in outs[:4]), outs
    assert outs[4].startswith("Error: Max active workers (4)"), outs[4]

    # Let the starts run; the fake prompt leaves them unstarted, so mark one
    # as finished the way a settled turn would.
    loop.run_until_complete(asyncio.sleep(0))
    loop.run_until_complete(asyncio.sleep(0))
    assert not orch._reserved.get(parent_id)
    assert len(parent.worker_ids) == 4
    for wid in parent.worker_ids:
        mgr.get(wid)._state_v2 = S.PROCESSING
    done = mgr.get(parent.worker_ids[0])
    done._state_v2 = S.IDLE_READY
    done._turn_id = 1
    done.termination_reason = "complete"

    assert _spawn(parent_id, loop, 6).startswith("Worker spawned:")


def test_parked_counts_finished_and_reaped_do_not(mgr):
    parent_id = mgr.create_session(title="Parent")
    parent = mgr.get(parent_id)

    def worker(state, turn_id=1, reason=None):
        wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
        w = mgr.get(wid)
        w._state_v2 = state
        w._turn_id = turn_id
        w.termination_reason = reason
        parent.worker_ids.append(wid)
        return wid

    worker(S.AWAITING_USER)
    worker(S.AWAITING_WORKERS)
    worker(S.IDLE_READY, reason="complete")
    reaped = worker(S.IDLE_READY, reason="complete")
    mgr._sessions.pop(reaped)
    parent.worker_ids.append("never-resident")

    assert orch._count_active_workers(mgr, parent) == 2
