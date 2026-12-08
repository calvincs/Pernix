"""Regression — 2026-12-07: a purged worker's callback asked for a second resume.

A worker reads as settled a moment before its own completion callback runs.
In that moment three places may purge it from the parent's watch set as
"already done": an interjection deciding whether to park again, the reaper,
and a sibling worker's callback. Each fires the resume when the set empties.
The worker's callback then found itself unwatched with an idle parent
watching nothing, took the route meant for workers that were never watched,
and asked for the resume again: two resume turns for one batch.

Pinned here: a completion a purge already counted asks for nothing, and a
worker that really was never watched still resumes an idle parent.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, SessionManager
from sessions.state_v2 import _set_state

S = sv2.SessionStateV2


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)

    async def runner(*args, **kwargs):
        return None

    fresh.set_agent_runner(runner)
    return fresh


class _Seen(list):
    during: list


def _parked(mgr, n: int):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    wids = []
    for _ in range(n):
        wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
        w = mgr.get(wid)
        w._turn_id = 1
        _set_state(w, S.PROCESSING)
        wids.append(wid)
    parent.worker_ids = list(wids)
    parent._watched_worker_ids = set(wids)
    _set_state(parent, S.AWAITING_WORKERS)
    return pid, parent, wids


def _settle(mgr, wid):
    """The worker reads as settled; its callback has not run yet."""
    w = mgr.get(wid)
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    return w


async def _drain(mgr, parent):
    for _ in range(400):
        await asyncio.sleep(0.01)
        task = parent.task
        if (task is None or task.done()) and not mgr._detached_tasks and not parent.pending_messages:
            return


def _resumes(seen):
    return [m for m in seen if m.startswith(_WORKER_RESUME_PREFIX)]


@pytest.fixture
def seen_list(mgr, monkeypatch):
    out = _Seen()
    out.during = []

    async def one_leg(session, message, **kwargs):
        out.append(message)
        sv2.transition(session, S.PROCESSING, "scout-done")
        db.add_message(session.session_id, "assistant", "Answered.")
        for fn in list(out.during):
            await fn(session)
        session.termination_reason = "complete"

    monkeypatch.setattr(mgr, "_run_scout_and_process", one_leg)
    return out


async def test_an_interjection_purge_then_the_callback_gives_one_resume(mgr, seen_list):
    pid, parent, wids = _parked(mgr, 1)
    settled: list = []

    async def settle_during_the_interjection(session):
        if len(seen_list) == 1:
            settled.append(_settle(mgr, wids[0]))

    seen_list.during.append(settle_during_the_interjection)
    await mgr.prompt(pid, "status?")
    await parent.task  # the interjection ended; _should_repark purged the worker
    assert not parent._watched_worker_ids
    # The same completion, arriving second, from the worker's own finalize.
    await mgr._on_watched_worker_done(settled[0])
    await _drain(mgr, parent)

    assert seen_list[0] == "status?"
    assert len(_resumes(seen_list)) == 1, seen_list
    assert sv2._current_state(parent) is S.IDLE_READY


async def test_a_reaper_purge_then_the_callback_gives_one_resume(mgr, seen_list):
    pid, parent, wids = _parked(mgr, 1)
    parent.last_activity_time = time.time() - 10
    w = _settle(mgr, wids[0])

    mgr.reap_idle_sessions(max_idle=1000)
    assert not parent._watched_worker_ids
    await mgr._on_watched_worker_done(w)
    await _drain(mgr, parent)

    assert len(_resumes(seen_list)) == 1, seen_list


async def test_a_sibling_purge_then_the_callback_gives_one_resume(mgr, seen_list):
    pid, parent, wids = _parked(mgr, 2)
    first = _settle(mgr, wids[0])
    second = _settle(mgr, wids[1])

    # The first callback purges the second worker as already settled.
    await mgr._on_watched_worker_done(first)
    await mgr._on_watched_worker_done(second)
    await _drain(mgr, parent)

    assert len(_resumes(seen_list)) == 1, seen_list


async def test_a_worker_that_was_never_watched_still_resumes_an_idle_parent(mgr, seen_list):
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
    w = mgr.get(wid)
    w._turn_id = 1
    parent.worker_ids = [wid]
    _settle(mgr, wid)

    await mgr._on_watched_worker_done(w)
    await _drain(mgr, parent)

    assert len(_resumes(seen_list)) == 1, seen_list


async def test_a_claim_is_used_once_and_expires(mgr, monkeypatch):
    from sessions import manager as m

    pid, parent, wids = _parked(mgr, 1)
    w = mgr.get(wids[0])
    m._mark_purged_watch(parent, [w])
    assert m._purge_claimed(parent, wids[0]) is True
    assert m._purge_claimed(parent, wids[0]) is False
    m._mark_purged_watch(parent, [w])
    parent._purged_watch_at[wids[0]] -= m._PURGED_WATCH_TTL_S + 1
    assert m._purge_claimed(parent, wids[0]) is False
