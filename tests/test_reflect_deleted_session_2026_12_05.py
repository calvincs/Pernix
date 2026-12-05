"""A deferred grade for a session deleted while it waited (2026-12-05).

The grade sleeps through a quiet period before it runs. A session deleted
in that window was still graded: the reflect call was paid for, and then
every write failed on the session's foreign key and was logged as a
warning. The grade now checks that the session still exists and skips
quietly when it does not.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from db import models as db
from sessions import hooks
from sessions.hooks import _await_deferred_grade, _deferred_reflect_task, _DeferredGrade
from sessions.manager import SessionManager


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


def _snap(session_obj) -> _DeferredGrade:
    return _DeferredGrade(
        session_id=session_obj.session_id,
        ticket=1,
        turn_id=getattr(session_obj, "_turn_id", 0),
        turn_user_msg_id=None,
        attempt=1,
    )


async def test_a_deleted_session_is_not_graded(mgr, monkeypatch, caplog):
    monkeypatch.setattr("config.settings.reflect_defer_idle_s", 0)
    calls = []

    async def _reflect(*a, **kw):
        calls.append(a)
        raise AssertionError("graded a deleted session")

    monkeypatch.setattr("core.reflect.reflect_on_session", _reflect)
    sid = mgr.create_session(title="Doomed")
    db.add_message(sid, "user", "do the thing")
    db.add_message(sid, "assistant", "done")
    session_obj = mgr.get(sid)
    session_obj._deferred_reflect_seq = 1
    snap = _snap(session_obj)

    mgr.delete_session(sid)
    with caplog.at_level(logging.DEBUG, logger=hooks.logger.name):
        await _deferred_reflect_task(session_obj, snap)

    assert calls == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert db.get_session(sid) is None


async def test_the_wait_ends_when_the_session_is_unloaded(mgr, monkeypatch):
    monkeypatch.setattr("config.settings.reflect_next_turn_grading", True)
    monkeypatch.setattr("config.settings.reflect_defer_idle_s", 3600)
    monkeypatch.setattr(hooks, "_GRADE_POLL_S", 0.01)
    sid = mgr.create_session(title="Doomed")
    session_obj = mgr.get(sid)
    snap = _snap(session_obj)
    mgr.delete_session(sid)

    await asyncio.wait_for(_await_deferred_grade(session_obj, snap), timeout=2)
