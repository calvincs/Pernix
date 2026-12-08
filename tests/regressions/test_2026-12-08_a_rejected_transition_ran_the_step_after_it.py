"""Regression — 2026-12-08: a rejected transition ran the step after it.

``sv2.transition`` returns False for an edge the graph does not declare, and
none of the 41 calls in the session manager read it. A rejected turn start
still ran the scout and the agent; a rejected ``scout-done`` ran the agent
outside PROCESSING; a rejected re-park still stamped the park time; a
rejected pause left the pause gate closed; the cancel endpoint said
"cancelled" when nothing was.

Pinned here: every manager transition goes through ``_go``, which returns
the bool, and each site that depends on the move skips the next step when
it is refused. Expected races (reaper, boot reconcile, cancel against a turn
that already ended) are not attempted and are not counted as rejections.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from config import settings
from core.scout.report import ScoutReport
from sessions import state_v2 as sv2
from sessions.manager import SessionManager, TurnExecution, _go

S = sv2.SessionStateV2


@pytest.fixture
def manager(monkeypatch):
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: mgr)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr(mgr, "_run_post_hooks", AsyncMock())
    sv2.reset_rejected_transitions()
    yield mgr
    sv2.reset_rejected_transitions()


def _refuse(monkeypatch, *reasons: str) -> None:
    """Make transition() refuse these reasons, as it does an undeclared edge."""
    real = sv2.transition

    def fake(session, to, reason, **kw):
        if reason in reasons:
            return False
        return real(session, to, reason, **kw)

    monkeypatch.setattr(sv2, "transition", fake)


def _session(mgr, *hops):
    sid = mgr.create_session(title="go")
    session = mgr.get(sid)
    for to, reason in hops:
        assert sv2.transition(session, to, reason)
    return session


# --- the helper ------------------------------------------------------------


def test_go_returns_the_result_and_swallows_a_failed_write(manager, monkeypatch):
    session = _session(manager)
    assert _go(session, S.SCOUTING, "prompt-arrived") is True

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(sv2, "transition", boom)
    assert _go(session, S.PROCESSING, "scout-done") is False


def test_a_refused_edge_warns(manager, caplog):
    session = _session(manager)
    with caplog.at_level(logging.WARNING, logger="pernix.sessions"):
        assert _go(session, S.AWAITING_USER, "no-such-reason") is False
    assert any("step after it is skipped" in r.getMessage() for r in caplog.records)


def test_an_expected_race_is_neither_attempted_nor_counted(manager, caplog):
    session = _session(manager)  # IDLE_READY: cancel-complete is not declared here
    with caplog.at_level(logging.WARNING):
        assert _go(session, S.IDLE_READY, "cancel-complete", expect_reject=True) is False
    assert sv2.rejected_transition_stats()["total"] == 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# --- hand-treated sites ----------------------------------------------------


async def test_a_refused_pause_reopens_the_gate(manager, monkeypatch):
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.PROCESSING, "scout-done"))
    session.task = asyncio.get_running_loop().create_future()
    _refuse(monkeypatch, "pause-requested")

    out = manager.control_session(session.session_id, "pause")

    assert out["status"] == "rejected"
    assert session.pause_event.is_set(), "the loop must not block on a pause that never happened"
    assert sv2._current_state(session) is S.PROCESSING
    session.task.cancel()


async def test_a_refused_resume_keeps_the_gate_closed(manager, monkeypatch):
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.PROCESSING, "scout-done"))
    session.task = asyncio.get_running_loop().create_future()
    assert manager.control_session(session.session_id, "pause")["status"] == "pause_requested"
    _refuse(monkeypatch, "resume")

    out = manager.control_session(session.session_id, "resume")

    assert out["status"] == "rejected"
    assert not session.pause_event.is_set()
    assert sv2._current_state(session) is S.PAUSE_REQUESTED
    session.task.cancel()


async def test_a_refused_turn_start_runs_no_scout_and_no_finalize(manager, monkeypatch):
    session = _session(manager)
    pipeline = AsyncMock()
    finalize = AsyncMock()
    monkeypatch.setattr(manager, "_run_scout_and_process", pipeline)
    monkeypatch.setattr(manager, "_finalize_turn", finalize)
    _refuse(monkeypatch, "prompt-arrived")

    execution = TurnExecution(session.session_id)
    await manager._run_agent_safe(session, "hello", "", execution=execution)

    pipeline.assert_not_awaited()
    finalize.assert_not_awaited()
    assert sv2._current_state(session) is S.IDLE_READY


async def test_a_refused_scout_done_runs_no_agent(manager, monkeypatch):
    session = _session(manager, (S.SCOUTING, "prompt-arrived"))
    session.last_scout_report = ScoutReport()
    runner = AsyncMock()
    manager.set_agent_runner(runner)
    _refuse(monkeypatch, "scout-done")

    with pytest.raises(RuntimeError):
        await manager._run_scout_and_process(session, "hi", reuse_scout=True)

    runner.assert_not_awaited()
    assert sv2._current_state(session) is S.SCOUTING


async def test_scout_done_after_a_cancel_won_the_race_just_stops(manager, monkeypatch):
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.CANCELLING, "cancel-requested"))
    session.last_scout_report = ScoutReport()
    runner = AsyncMock()
    manager.set_agent_runner(runner)

    await manager._run_scout_and_process(session, "hi", reuse_scout=True)

    runner.assert_not_awaited()
    assert sv2._current_state(session) is S.CANCELLING


async def test_a_refused_retry_runs_no_scout(manager, monkeypatch):
    session = _session(
        manager,
        (S.SCOUTING, "prompt-arrived"),
        (S.PROCESSING, "scout-done"),
        (S.FINALIZING, "loop-complete"),
    )
    pipeline = AsyncMock()
    monkeypatch.setattr(manager, "_run_scout_and_process", pipeline)
    _refuse(monkeypatch, "reflect-retry")

    await manager._run_agent_retry(session, "hi", "")

    pipeline.assert_not_awaited()
    assert sv2._current_state(session) is S.FINALIZING


async def test_a_refused_repark_does_not_stamp_the_park(manager, monkeypatch):
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.PROCESSING, "scout-done"))
    session.termination_reason = "complete"
    session._awaiting_workers_since = None
    monkeypatch.setattr(manager, "_should_repark", lambda s: True)
    _refuse(monkeypatch, "workers-still-pending")

    await manager._finalize_turn(session, "hi", "", False)

    assert session._awaiting_workers_since is None
    assert sv2._current_state(session) is S.IDLE_READY, "the turn still closes"


async def test_the_cancel_endpoint_does_not_report_a_refused_cancel(manager, monkeypatch):
    from api.routers import sessions as route

    monkeypatch.setattr(route, "get_manager", lambda: manager)
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.PROCESSING, "scout-done"))
    assert sv2.transition(session, S.AWAITING_USER, "ask-user")
    session.task = None
    _refuse(monkeypatch, "cancel-requested")

    await route.cancel_session(session.session_id)

    assert not any(e.get("type") == "session.cancelled" for e in session.events)
    assert sv2._current_state(session) is S.AWAITING_USER


async def test_the_cancel_endpoint_still_cancels_a_waiting_question(manager, monkeypatch):
    from api.routers import sessions as route

    monkeypatch.setattr(route, "get_manager", lambda: manager)
    session = _session(manager, (S.SCOUTING, "prompt-arrived"), (S.PROCESSING, "scout-done"))
    assert sv2.transition(session, S.AWAITING_USER, "ask-user")
    session.task = None

    await route.cancel_session(session.session_id)

    assert any(e.get("type") == "session.cancelled" for e in session.events)
    assert sv2._current_state(session) is S.IDLE_READY
    await asyncio.sleep(0)
