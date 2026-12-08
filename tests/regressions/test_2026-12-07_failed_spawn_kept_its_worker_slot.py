"""Regression — 2026-12-07, a spawn that raised kept its worker slot.

spawn_worker reserves a slot under the spawn lock and the worker's first
prompt releases it. Between the two it writes the report run, the charter and
the session row. An exception there (a full disk, a locked database) left the
reservation behind, and a reserved id counts as an active worker for as long
as the parent lives: enough failed spawns and the parent could spawn nothing.

Pinned here: whatever raises before the start is handed to the loop releases
the reservation, and the next spawn is accepted.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import core.extensions.orchestration as orch
from sessions import state_v2 as sv2
from sessions.manager import SessionManager


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("config.settings.max_concurrent_workers", 1)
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


def _parent(mgr) -> str:
    parent_id = mgr.create_session(title="Parent")
    mgr.get(parent_id)._state_v2 = sv2.SessionStateV2.PROCESSING
    return parent_id


def _spawn(parent_id, loop):
    return orch.spawn_worker("task", title="W", _context={"session_id": parent_id, "_loop": loop})


@pytest.mark.parametrize("where", ["report", "row", "schedule"])
def test_a_spawn_that_raises_gives_its_slot_back(mgr, loop, monkeypatch, where):
    parent_id = _parent(mgr)

    def _boom(*a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        if where == "report":
            m.setattr("core.extensions.orchestration.report.begin_run", _boom)
        elif where == "row":
            m.setattr(orch.db, "update_session", _boom)
        else:
            m.setattr(orch.asyncio, "run_coroutine_threadsafe", _boom)
        with pytest.raises(OSError):
            _spawn(parent_id, loop)

    assert not orch._reserved.get(parent_id), "the failed spawn still holds a slot"
    # With a cap of 1, a leaked reservation would refuse this one.
    assert _spawn(parent_id, loop).startswith("Worker spawned:")


def test_a_successful_spawn_keeps_its_reservation_until_the_worker_starts(mgr, loop):
    parent_id = _parent(mgr)
    assert _spawn(parent_id, loop).startswith("Worker spawned:")
    # The loop has not run: _start is pending and the slot is still reserved.
    assert len(orch._reserved.get(parent_id, ())) == 1
    assert _spawn(parent_id, loop).startswith("Error: Max active workers (1)")
