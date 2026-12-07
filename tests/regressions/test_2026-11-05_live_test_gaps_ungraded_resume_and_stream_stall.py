"""Three gaps found by live-testing the 2026-11-05 resume-chain fixes.

1. A suspended turn left the task ungraded (session 2bf19276665e). The turn
   that called await_workers(suspend=True) never reaches post-hooks, so it
   schedules no grade; the resume turn then skipped its own grade because it
   is synthetic. A resume turn now grades the task when no grade is waiting,
   against the user's real request.
2. A queued resume suppressed the real turn's hooks (session 810bc5142b05).
   The parent blocked in await_workers while watching the same workers; the
   resume was queued, `pending_messages` was non-empty, and _run_post_hooks
   returned early (no grade, no distill). Then the redundant resume ran.
3. LLM streaming read as a stall (session 0e6c653fae70). A worker streamed a
   130 s file_write call; nothing touched the session, so await_workers called
   it idle > 120 s and the parent stopped waiting.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from core.llm.stream_ladder import stream_with_failover
from core.llm.types import StreamEvent, StreamEventType
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import _WORKER_RESUME_PREFIX, SessionManager, _is_worker_resume
from sessions.state import PendingMessage


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    return fresh


# --- 3. streaming is activity ----------------------------------------------


class _SlowClient:
    def has_capacity(self, model=""):
        return True

    def resolve_provider(self, model=""):
        return "ollama"

    def chat_stream(self, messages, **kwargs):
        async def _gen():
            yield StreamEvent(type=StreamEventType.TOKEN, content="a")
            yield StreamEvent(type=StreamEventType.TOKEN, content="b")
            yield StreamEvent(type=StreamEventType.DONE, finish_reason="stop")

        return _gen()


async def test_every_stream_event_counts_as_activity():
    sid = db.create_session(title="stream")
    hits: list[float] = []
    await stream_with_failover(
        client=_SlowClient(),
        session_id=sid,
        emit=lambda e: None,
        on_activity=lambda: hits.append(time.time()),
        messages=[{"role": "user", "content": "hi"}],
        base_messages=[{"role": "user", "content": "hi"}],
        static_prefix_chars=0,
        tools=None,
        model="m",
        max_output_cap=0,
        goal_id=None,
        sched_created_at=0.0,
        sched_priority=0,
    )
    # Counted before the type dispatch, so tool-call deltas (which emit
    # nothing to the UI) count the same way.
    assert len(hits) == 3


def test_the_agent_loop_passes_the_session_touch():
    import inspect

    import core.agent as agent

    src = inspect.getsource(agent)
    assert src.count("on_activity=session.touch") == 2


# --- 2. a queued resume ------------------------------------------------------


def _resume_entry():
    return PendingMessage(_WORKER_RESUME_PREFIX + " — 1 total]", None, False)


def test_a_resume_entry_is_recognized():
    assert _is_worker_resume(_resume_entry())
    assert not _is_worker_resume(PendingMessage("hello", "", True, 0.0, 42))
    # A user typing the prefix has a DB row — still real work.
    assert not _is_worker_resume(PendingMessage(_WORKER_RESUME_PREFIX, "", True, 0.0, 43))


async def test_a_queued_resume_does_not_suppress_post_hooks(mgr, monkeypatch):
    sid = mgr.create_session(title="P")
    s = mgr.get(sid)
    sv2.transition(s, sv2.SessionStateV2.SCOUTING, "prompt-arrived")
    sv2.transition(s, sv2.SessionStateV2.PROCESSING, "scout-done")
    sv2.transition(s, sv2.SessionStateV2.FINALIZING, "loop-complete")
    ran: list = []

    async def _hooks(session_id, **kw):
        ran.append(session_id)

    monkeypatch.setattr("sessions.hooks.run_post_task_hooks", _hooks)

    s.pending_messages.append(_resume_entry())
    await mgr._run_post_hooks(s)
    assert ran == [sid]

    s.pending_messages.append(PendingMessage("a real message", "", True, 0.0, 99))
    await mgr._run_post_hooks(s)
    assert ran == [sid], "real queued work still supersedes the hooks"


def _parent_collected(mgr):
    parent_id = mgr.create_session(title="P")
    worker_id = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    parent = mgr.get(parent_id)
    parent.worker_ids = [worker_id]
    parent._watched_worker_ids = {worker_id}
    db.add_message(parent_id, "user", "summarize these pages")
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "get_worker_result", "arguments": json.dumps({"worker_id": worker_id})},
    }
    db.add_message(parent_id, "assistant", "", tool_calls=json.dumps([call]))
    db.add_message(parent_id, "tool", "summary", tool_call_id="c1")
    db.add_message(parent_id, "assistant", "Here is the digest.")
    return parent


async def test_a_redundant_queued_resume_is_dropped(mgr, monkeypatch):
    parent = _parent_collected(mgr)
    started: list = []

    async def _fake_run(session, message, system_prompt, **kwargs):
        started.append(message)

    monkeypatch.setattr(mgr, "_run_agent_safe", _fake_run)
    parent.pending_messages.append(_resume_entry())

    await mgr._process_pending(parent)
    await asyncio.sleep(0)

    assert started == []
    assert not parent.pending_messages
    assert parent._watched_worker_ids == set()


async def test_a_needed_queued_resume_still_runs(mgr, monkeypatch):
    parent_id = mgr.create_session(title="P")
    worker_id = mgr.create_session(title="W", session_type="worker", parent_session_id=parent_id)
    parent = mgr.get(parent_id)
    parent.worker_ids = [worker_id]
    db.add_message(parent_id, "user", "summarize these pages")
    db.add_message(parent_id, "assistant", "Started.")
    started: list = []

    async def _fake_run(session, message, system_prompt, **kwargs):
        started.append(message)

    monkeypatch.setattr(mgr, "_run_agent_safe", _fake_run)
    parent.pending_messages.append(_resume_entry())

    await mgr._process_pending(parent)
    await asyncio.sleep(0)

    assert started and started[0].startswith(_WORKER_RESUME_PREFIX)


# --- 1. a resume turn with no grade waiting --------------------------------


def _resume_turn_session(mgr, monkeypatch):
    monkeypatch.setattr("config.settings.reflect_deferred_normal", True)
    monkeypatch.setattr("config.settings.reflect_min_messages", 1)
    sid = mgr.create_session(title="P")
    s = mgr.get(sid)
    real = db.add_message(sid, "user", "tabulate the asyncio tasks")
    db.add_message(sid, "assistant", "", tool_calls="[]")
    resume = db.add_message(sid, "user", _WORKER_RESUME_PREFIX + " — 1 total]")
    db.add_message(sid, "assistant", "Here is the table.", metadata=json.dumps({"parent_user_msg_id": resume}))
    s.current_turn_user_msg_id = resume
    s._turn_id = 2
    s._synthetic_turn_ids.add(2)
    return sid, s, real


# --- 4. the stretched window carries the resume turn's tool record ----------
