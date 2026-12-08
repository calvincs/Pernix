"""Regression — 2026-12-08: the per-session queue limit was a setting.

``max_pending_messages`` (default 10) capped how many prompts a busy session
queued. Nothing needs to tune it per install, and ten was low for a person
sending several follow-ups during a long turn.

Pinned here: the limit is the module constant ``MAX_PENDING_MESSAGES`` (50),
read at call time, and the old setting no longer changes it.
"""

from __future__ import annotations

import time

import sessions.manager as manager_mod
from config import settings
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state import PendingMessage


def _busy_session(mgr: SessionManager, queued: int):
    sid = mgr.create_session(title="Q")
    session = mgr.get(sid)
    for i in range(queued):
        session.pending_messages.append(PendingMessage(f"m{i}", ""))
    session._state_v2 = sv2.SessionStateV2.PROCESSING
    session.last_user_msg_at = time.monotonic() - 10
    return sid, session


def _full(session, before) -> bool:
    return any(e.get("type") == "session.queue_full" for e in list(session.events)[before:])


def test_the_limit_is_fifty():
    assert manager_mod.MAX_PENDING_MESSAGES == 50


async def test_the_old_setting_no_longer_limits_the_queue(monkeypatch):
    monkeypatch.setattr(settings, "max_pending_messages", 1, raising=False)
    mgr = SessionManager()
    sid, session = _busy_session(mgr, 5)
    before = len(session.events)

    await mgr.prompt(sid, "another")

    assert not _full(session, before)


async def test_the_constant_limits_the_queue(monkeypatch):
    monkeypatch.setattr(manager_mod, "MAX_PENDING_MESSAGES", 5)
    mgr = SessionManager()
    sid, session = _busy_session(mgr, 5)
    before = len(session.events)

    await mgr.prompt(sid, "overflow")

    assert _full(session, before)
    full = [e for e in session.events if e.get("type") == "session.queue_full"][-1]
    assert full["max"] == 5
