"""2026-12-08: a turn that could not start marked its message as delivered.

When the session had moved to a busy state between a queued message being
popped and its turn starting, the turn returned early (correct: it must not
run on top of another one) but the message was still settled as delivered
and its handle as failed. The user saw an error and the prompt was never
answered. The message now goes back to the head of the queue, undelivered,
with its handle, and runs when the session is ready again.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager, TurnExecution
from sessions.state import PendingMessage

S = sv2.SessionStateV2


@pytest.fixture
def manager(monkeypatch):
    mgr = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", mgr)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: mgr)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr(mgr, "_run_post_hooks", AsyncMock())
    monkeypatch.setattr(mgr, "_run_scout_and_process", AsyncMock())
    monkeypatch.setattr(mgr, "_finalize_turn", AsyncMock())
    sv2.reset_rejected_transitions()
    yield mgr
    sv2.reset_rejected_transitions()


async def test_a_message_refused_from_a_busy_state_goes_back_on_the_queue(manager, monkeypatch):
    sid = manager.create_session(title="busy")
    session = manager.get(sid)
    msg_id = db.add_message(sid, "user", "please answer me")
    session.current_turn_user_msg_id = msg_id
    # Another turn got there first: the session is mid-turn.
    assert sv2.transition(session, S.SCOUTING, "prompt-arrived")
    settled = []
    monkeypatch.setattr(db, "set_message_delivery", lambda s, ids, state: settled.append((ids, state)))

    execution = TurnExecution(sid)
    await manager._run_agent_safe(session, "please answer me", "", pre_saved=True, execution=execution)

    manager._run_scout_and_process.assert_not_awaited()
    manager._finalize_turn.assert_not_awaited()
    head = PendingMessage.coerce(session.pending_messages[0])
    assert head.msg_id == msg_id and head.message == "please answer me" and head.pre_saved
    assert settled == []  # not marked delivered
    assert not execution.settled  # the handle waits with its message
    assert manager._pending_execs[sid][msg_id] is execution
    assert session.error is None
    assert sv2._current_state(session) is S.SCOUTING


async def test_a_refusal_from_a_ready_state_fails_the_turn_and_does_not_spin(manager, monkeypatch):
    sid = manager.create_session(title="ready")
    session = manager.get(sid)
    real = sv2.transition
    monkeypatch.setattr(
        sv2,
        "transition",
        lambda s, to, reason, **kw: False if reason == "prompt-arrived" else real(s, to, reason, **kw),
    )

    execution = TurnExecution(sid)
    await manager._run_agent_safe(session, "hello", "", execution=execution)

    assert not session.pending_messages
    assert execution.settled
    assert "turn start rejected" in (session.error or "")
