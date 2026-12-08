"""Regression — 2026-12-08: a cancel during a retry left no notice.

Cancel completion was written out twice in turn finalization. The primary
branch wrote a "[turn cancelled — ...]" notice row and cleared the turn's
user-message id; the branch for a cancel that lands during a verification
retry did neither, so the transcript showed the turn simply stopping and
the stale id scoped the next read to the cancelled turn.

Pinned here: both go through ``_complete_cancel``. A cancel during the retry
loop reaches IDLE_READY through cancel-complete, writes the notice row,
clears the id and emits turn.complete; a worker still notifies its parent.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager, _cancel_edge

S = sv2.SessionStateV2


@pytest.fixture
def manager(monkeypatch):
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: mgr)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr(mgr, "_run_post_hooks", AsyncMock())
    return mgr


def _retrying(mgr, monkeypatch, **create):
    sid = mgr.create_session(title="retry", **create)
    session = mgr.get(sid)
    sv2.transition(session, S.SCOUTING, "prompt-arrived")
    sv2.transition(session, S.PROCESSING, "scout-done")
    session.termination_reason = "complete"
    session.current_turn_user_msg_id = 123
    session.turn.reflect_retry_requested = True

    async def cancelled_retry(session, message, system_prompt):
        sv2.transition(session, S.SCOUTING, "reflect-retry")
        sv2.transition(session, S.CANCELLING, "cancel-requested", termination_reason=sv2.TerminationReason.CANCELLED)
        raise asyncio.CancelledError

    monkeypatch.setattr(mgr, "_run_agent_retry", cancelled_retry)
    return session


async def test_a_cancel_during_the_retry_writes_the_notice(manager, monkeypatch):
    session = _retrying(manager, monkeypatch)

    await manager._finalize_turn(session, "hi", "", False)

    assert sv2._current_state(session) is S.IDLE_READY
    log = db.get_state_log(session.session_id)
    assert (log[-1]["from_state"], log[-1]["reason"]) == ("cancelling", "cancel-complete")
    notices = [m["content"] for m in db.get_messages(session.session_id) if m["role"] == "notice"]
    assert "[turn cancelled — cancel-complete]" in notices
    assert session.current_turn_user_msg_id is None
    assert session.cancel_requested is False
    assert any(e.get("type") == "turn.complete" for e in session.events)


async def test_a_worker_cancelled_during_its_retry_tells_its_parent(manager, monkeypatch):
    parent_id = manager.create_session(title="parent")
    session = _retrying(manager, monkeypatch, session_type="worker", parent_session_id=parent_id)
    watcher = AsyncMock()
    monkeypatch.setattr(manager, "_on_watched_worker_done", watcher)
    monkeypatch.setattr(manager, "_stamp_cancelled_worker", AsyncMock())

    await manager._finalize_turn(session, "hi", "", False)

    watcher.assert_awaited_once_with(session)
    assert any(e.get("type") == "worker.done" for e in manager.get(parent_id).events)


def test_the_edge_choice(manager):
    sid = manager.create_session(title="edge")
    session = manager.get(sid)
    assert _cancel_edge(session) is None
    sv2.transition(session, S.SCOUTING, "prompt-arrived")
    assert _cancel_edge(session) == "cancel-timeout"
    sv2.transition(session, S.CANCELLING, "cancel-requested")
    assert _cancel_edge(session) == "cancel-complete"
