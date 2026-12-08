"""Regression — 2026-12-07: parked legs lost their tools, or counted them twice.

A leg that parks (ask_user, await_workers with suspend) writes no outcome
row; _next_turn_state carried its tool_summary into the next turn only when
the session still READ as parked at that moment. The worker timeout moves
the parent to IDLE_READY before the note's turn starts, so that turn started
clean and the parked leg's tools never reached a row. The carry also could
not tell a continuation from another turn: a user interjection would have
taken the parked tools, and the later resume taken them again.

Pinned here: the parked record lives on the session and moves only into the
leg that continues the task, once.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from config import settings
from db import models as db
from sessions import hooks
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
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


def _payloads(sid):
    return [json.loads(p["payload_json"]) for p in db.list_post_mortems(session_id=sid)]


def _new_worker(mgr, pid):
    wid = mgr.create_session(title="W", session_type="worker", parent_session_id=pid)
    w = mgr.get(wid)
    w._turn_id = 1
    _set_state(w, S.PROCESSING)
    mgr.get(pid).worker_ids.append(wid)
    return wid


class Script:
    """Each leg runs one tool, then parks on a new worker or finishes."""

    def __init__(self, mgr, plan):
        self.mgr, self.plan, self.legs, self.workers = mgr, list(plan), [], []

    async def __call__(self, session, message, **kwargs):
        tool, action = self.plan[len(self.legs)]
        self.legs.append((message, session.turn.legs))
        sv2.transition(session, S.PROCESSING, "scout-done")
        entry = session.turn.tool_summary.setdefault(tool, {"calls": 0, "failures": 0, "errors": []})
        entry["calls"] += 1
        db.add_message(session.session_id, "assistant", "ok")
        if action == "park":
            wid = _new_worker(self.mgr, session.session_id)
            self.workers.append(wid)
            session._watched_worker_ids = {wid}
            sv2.transition(session, S.AWAITING_WORKERS, "workers-dispatched")
            return
        session.termination_reason = "complete"


async def _settle(mgr, session):
    for _ in range(300):
        await asyncio.sleep(0.01)
        task = session.task
        if (task is None or task.done()) and not mgr._detached_tasks and not session.pending_messages:
            return


async def _finish(mgr, wid):
    w = mgr.get(wid)
    _set_state(w, S.IDLE_READY)
    w.termination_reason = "complete"
    await asyncio.create_task(mgr._on_watched_worker_done(w))


async def test_a_timed_out_wait_carries_the_parked_leg_into_the_note_turn(mgr, monkeypatch):
    script = Script(mgr, [("spawn_worker", "park"), ("check_workers", "finish")])
    monkeypatch.setattr(mgr, "_run_scout_and_process", script)
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)

    await mgr.prompt(pid, "do the big job")
    await _settle(mgr, parent)
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    assert _payloads(pid) == []

    w = mgr.get(script.workers[0])
    w.last_activity_time = time.time() - 10_000
    w.task = asyncio.get_running_loop().create_future()
    mgr.reap_idle_sessions(max_idle=100)
    await _settle(mgr, parent)
    w.task.cancel()

    rows = _payloads(pid)
    assert len(rows) == 1
    assert set(rows[0]["tool_summary"]) == {"spawn_worker", "check_workers"}
    assert script.legs[-1][1] == 2


async def test_park_resume_park_resume_counts_each_leg_once(mgr, monkeypatch):
    script = Script(mgr, [("spawn_worker", "park"), ("spawn_worker", "park"), ("get_worker_result", "finish")])
    monkeypatch.setattr(mgr, "_run_scout_and_process", script)
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)

    await mgr.prompt(pid, "do the big job")
    await _settle(mgr, parent)
    await _finish(mgr, script.workers[0])
    await _settle(mgr, parent)
    assert sv2._current_state(parent) is S.AWAITING_WORKERS
    await _finish(mgr, script.workers[1])
    await _settle(mgr, parent)

    rows = _payloads(pid)
    assert len(rows) == 1
    assert rows[0]["tool_summary"]["spawn_worker"]["calls"] == 2
    assert rows[0]["tool_summary"]["get_worker_result"]["calls"] == 1
    assert script.legs[-1][1] == 3


async def test_an_interjection_neither_takes_nor_duplicates_the_parked_tools(mgr, monkeypatch):
    script = Script(mgr, [("spawn_worker", "park"), ("check_workers", "finish"), ("get_worker_result", "finish")])
    monkeypatch.setattr(mgr, "_run_scout_and_process", script)
    pid = mgr.create_session(title="Named")
    parent = mgr.get(pid)

    await mgr.prompt(pid, "do the big job")
    await _settle(mgr, parent)
    await mgr.prompt(pid, "status?")
    await _settle(mgr, parent)
    assert sv2._current_state(parent) is S.AWAITING_WORKERS, "re-parked"
    await _finish(mgr, script.workers[0])
    await _settle(mgr, parent)

    rows = _payloads(pid)
    assert len(rows) == 2
    interjection = next(r for r in rows if "check_workers" in r["tool_summary"])
    resume = next(r for r in rows if r is not interjection)
    assert set(interjection["tool_summary"]) == {"check_workers"}, "the interjection's own tools only"
    assert set(resume["tool_summary"]) == {"spawn_worker", "get_worker_result"}
    assert resume["tool_summary"]["spawn_worker"]["calls"] == 1
    assert [legs for _m, legs in script.legs] == [1, 1, 2]
