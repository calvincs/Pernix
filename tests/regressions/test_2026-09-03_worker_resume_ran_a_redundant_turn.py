"""The worker resume ran a turn the parent had already run — and stole its grade.

Field case, session 3dc5a307d751 (2026-09-03). The parent spawned workers,
called get_worker_result for every one of them inside its own turn, wrote its
answer and went idle. The Gap-1 resume then injected "[Watched workers have
completed …]" anyway. The agent re-read the same results and re-answered, and
because that synthetic turn advanced the turn counter and scheduled its own
deferred grade, the real turn's pending grade was dropped as "superseded".

Three guards: the Gap-1 resume is skipped when every listed worker's result
was already collected; a worker-resume turn is tagged synthetic and never
schedules a deferred grade of its own; and an intervening synthetic turn is
not supersession for a grade already in flight.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, SessionManager


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


def _parent_with_worker(mgr, *, collected: bool):
    parent_id = mgr.create_session(title="Orchestrator")
    worker_id = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    parent = mgr.get(parent_id)
    parent.worker_ids = [worker_id]
    parent._watched_worker_ids = {worker_id}

    db.add_message(parent_id, "user", "delegate the audit and summarize")
    if collected:
        db.add_message(
            parent_id,
            "assistant",
            "",
            tool_calls=json.dumps(
                [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "get_worker_result", "arguments": json.dumps({"worker_id": worker_id})},
                    }
                ]
            ),
        )
        db.add_message(parent_id, "tool", "worker summary text", tool_call_id="c1")
    db.add_message(parent_id, "assistant", "Here is the synthesis.")
    return parent, worker_id


def _capture_turns(mgr, monkeypatch) -> list:
    started: list = []

    async def _fake_run(session, message, system_prompt, **kwargs):
        started.append(message)

    monkeypatch.setattr(mgr, "_run_agent_safe", _fake_run)
    return started


async def test_resume_is_skipped_when_the_results_are_already_in_hand(mgr, monkeypatch):
    parent, worker_id = _parent_with_worker(mgr, collected=True)
    started = _capture_turns(mgr, monkeypatch)
    assert sv2._current_state(parent) is sv2.SessionStateV2.IDLE_READY

    await mgr._resume_from_workers(parent)
    await asyncio.sleep(0)

    assert started == [], "no redundant synthesis turn"
    assert not parent.pending_messages
    assert parent._watched_worker_ids == set()


async def test_resume_still_fires_when_a_result_was_never_read(mgr, monkeypatch):
    parent, worker_id = _parent_with_worker(mgr, collected=False)
    started = _capture_turns(mgr, monkeypatch)

    await mgr._resume_from_workers(parent)
    await asyncio.sleep(0)

    assert len(started) == 1
    assert started[0].startswith(_WORKER_RESUME_PREFIX)


async def test_a_parked_parent_is_never_skipped(mgr, monkeypatch):
    """AWAITING_WORKERS means the parent suspended precisely because it had
    not collected them — the skip must not reach that path."""
    parent, worker_id = _parent_with_worker(mgr, collected=True)
    sv2.transition(parent, sv2.SessionStateV2.SCOUTING, "prompt-arrived")
    sv2.transition(parent, sv2.SessionStateV2.PROCESSING, "scout-done")
    sv2.transition(parent, sv2.SessionStateV2.AWAITING_WORKERS, "workers-dispatched")

    started = _capture_turns(mgr, monkeypatch)
    await mgr._resume_from_workers(parent)
    await asyncio.sleep(0)

    assert started and started[0].startswith(_WORKER_RESUME_PREFIX)


def test_the_collection_check_is_scoped_to_the_current_turn(mgr):
    """A get_worker_result from an EARLIER turn must not count — otherwise a
    second batch of workers would never resume."""
    parent, worker_id = _parent_with_worker(mgr, collected=True)
    assert mgr._worker_results_already_collected(parent) is True

    db.add_message(parent.session_id, "user", "now spawn a second batch")
    assert mgr._worker_results_already_collected(parent) is False


# --- the grade the synthetic turn used to steal --------------------------------
