"""Regression — 2026-12-07: the resume message listed running workers as completed.

_build_resume_message listed a worker when it was in the finished set or its
result was unread. "Unread" had no check that the worker had settled, so a
worker still mid-turn appeared under "[Watched workers have completed" with
status "unknown", and an empty listing fell back to the whole inventory.

Pinned here: only settled workers are listed, running workers are counted and
named as not ready, a worker read after it finished is not listed again, and
an empty listing says so instead of re-listing everything.
"""

from __future__ import annotations

import time

import pytest

from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, SessionManager, _mark_finished_watch
from sessions.state_v2 import _set_state


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)
    return fresh


def _worker(mgr, parent_id: str, *, done: bool) -> str:
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    mgr.get(parent_id).worker_ids.append(wid)
    w = mgr.get(wid)
    w._turn_id = 1
    db.add_message(wid, "assistant", "result")
    _set_state(w, sv2.S.IDLE_READY if done else sv2.S.PROCESSING)
    if done:
        w.termination_reason = "complete"
    return wid


def _listed(text: str, wid: str) -> bool:
    return any(line.strip().startswith(f"- {wid}") for line in text.splitlines())


def test_a_running_worker_is_counted_not_listed(mgr):
    parent_id = mgr.create_session(title="P")
    ready = _worker(mgr, parent_id, done=True)
    busy = _worker(mgr, parent_id, done=False)
    read = _worker(mgr, parent_id, done=True)
    db.mark_worker_result_consumed(read)

    text = mgr._build_resume_message(mgr.get(parent_id))

    assert text.startswith(f"{_WORKER_RESUME_PREFIX} — 1 to read, 1 still running, 3 total]")
    assert _listed(text, ready)
    assert not _listed(text, busy) and not _listed(text, read)
    assert f"still running and are not listed: {busy}" in text
    assert "unknown" not in text


def test_a_worker_read_after_it_finished_is_not_listed(mgr):
    parent_id = mgr.create_session(title="P")
    wid = _worker(mgr, parent_id, done=True)
    parent = mgr.get(parent_id)
    _mark_finished_watch(parent, (wid,))
    parent._finished_watch_at[wid] = time.time() - 60
    db.mark_worker_result_consumed(wid)

    text = mgr._build_resume_message(parent)

    assert not _listed(text, wid)
    assert "No finished worker has an unread result." in text


def test_a_worker_that_finished_again_after_its_read_is_listed(mgr):
    parent_id = mgr.create_session(title="P")
    wid = _worker(mgr, parent_id, done=True)
    db.mark_worker_result_consumed(wid)
    parent = mgr.get(parent_id)
    _mark_finished_watch(parent, (wid,))
    parent._finished_watch_at[wid] = time.time() + 60

    assert _listed(mgr._build_resume_message(parent), wid)


def test_an_empty_listing_does_not_fall_back_to_the_inventory(mgr):
    parent_id = mgr.create_session(title="P")
    busy = _worker(mgr, parent_id, done=False)

    text = mgr._build_resume_message(mgr.get(parent_id))

    assert not _listed(text, busy)
    assert "0 to read, 1 still running" in text
