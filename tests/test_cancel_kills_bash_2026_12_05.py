"""Burn-in 2026-12-05: cancel while bash runs.

1. Cancelling a turn must kill the bash process group, including when the
   cancel lands after the pool thread entered bash but before the child was
   registered on the session (nothing to kill yet, so it ran to its own end).
2. The tool row the model sees for a cancel must say the call was stopped
   on purpose and not to re-run it. "Error: tool call cancelled before it returned." read like a flaky
   tool, and the model re-ran the same command on its next turn.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

import pytest

from core.agent import CANCEL_STUB, _is_session_cancel, _stub_unanswered_calls
from core.tools.builtin import core_tools
from core.tools.executor import _execute_single
from core.tools.registry import ToolRegistry


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _wait_gone(pgid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _group_alive(pgid):
            return True
        time.sleep(0.05)
    return not _group_alive(pgid)


@pytest.fixture
def live_session(tmp_path, monkeypatch):
    from db import models as db
    from sessions.manager import get_manager
    from sessions.state import AgentSession

    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    sid = db.create_session(title="CancelBash")
    session = AgentSession(session_id=sid)
    mgr = get_manager()
    mgr._sessions[sid] = session
    yield session
    mgr._sessions.pop(sid, None)


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    core_tools.register(reg)
    return reg


async def _start_bash(session, command: str):
    """Dispatch bash and wait until its child is registered on the session."""
    task = asyncio.create_task(
        _execute_single("bash", {"command": command}, {"session_id": session.session_id}, _registry())
    )
    deadline = time.monotonic() + 10
    while not session.all_processes():
        assert time.monotonic() < deadline, "bash never registered its child"
        assert not task.done(), task.result()
        await asyncio.sleep(0.05)
    return task, session.all_processes()[0]


async def test_task_cancel_kills_the_process_group(live_session):
    task, proc = await _start_bash(live_session, "sleep 30; echo done")
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(_wait_gone, proc.pid, 5), "bash group survived the cancel"


async def test_user_cancel_path_kills_the_process_group(live_session):
    from sessions.manager import kill_session_processes

    task, proc = await _start_bash(live_session, "sleep 30; echo done")
    await asyncio.sleep(1)
    # What the cancel route does: flag, kill the tracked groups, cancel the task.
    live_session.cancel_requested = True
    kill_session_processes(live_session)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(_wait_gone, proc.pid, 5)


def test_cancel_before_the_call_spawns_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    ev = threading.Event()
    ev.set()
    out, meta = core_tools.bash("touch spawned; sleep 30", _context={"_cancel_event": ev})
    assert out.startswith("[cancelled after")
    assert meta["cancelled"] is True and meta["was_error"] is False
    time.sleep(0.3)
    assert not list(tmp_path.rglob("spawned")), "a child was spawned after the cancel"


class _RacingSession:
    """A cancel lands between Popen and register_process: the session kill
    ran first and found nothing, then the child got registered."""

    def __init__(self, ev: threading.Event):
        self.ev = ev
        self.cancel_requested = False
        self.user_steer_seq = 0
        self.procs = []

    def register_process(self, proc, owner=""):
        self.procs.append(proc)
        self.ev.set()  # the dispatch's cancel, set just before its kill (a no-op here)
        return owner

    def release_process(self, handle):
        pass


def test_cancel_between_spawn_and_register_still_kills(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    ev = threading.Event()
    session = _RacingSession(ev)
    monkeypatch.setattr(core_tools, "_get_session_from_context", lambda _ctx: session)
    t0 = time.monotonic()
    out, meta = core_tools.bash("sleep 30; echo done", _context={"session_id": "x", "_cancel_event": ev})
    assert time.monotonic() - t0 < 15
    assert out.startswith("[cancelled after")
    assert meta["was_error"] is False
    assert _wait_gone(session.procs[0].pid, 2), "the child outlived the cancel"


def test_session_cancel_flag_stops_a_running_command(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    session = _RacingSession(threading.Event())

    def _cancel_once_running():
        # The user cancels once the command has printed (not on a timer: a
        # loaded test host can take longer than any fixed delay to start bash).
        deadline = time.monotonic() + 20
        while not list(tmp_path.rglob("ready")) and time.monotonic() < deadline:
            time.sleep(0.05)
        session.cancel_requested = True

    session.register_process = lambda proc, owner="": session.procs.append(proc) or owner
    monkeypatch.setattr(core_tools, "_get_session_from_context", lambda _ctx: session)
    threading.Thread(target=_cancel_once_running, daemon=True).start()
    t0 = time.monotonic()
    out, meta = core_tools.bash("echo started; touch ready; sleep 30", _context={"session_id": "x"})
    assert time.monotonic() - t0 < 25
    assert out.startswith("[cancelled after")
    assert "started" in out, "partial output is kept"
    assert _wait_gone(session.procs[0].pid, 2)


async def test_cancel_stub_says_it_was_stopped():
    saved = []

    async def _save(role, content, **kw):
        saved.append((role, content, kw.get("tool_call_id"), json.loads(kw["metadata"])))
        return 1

    calls = [{"tc": {"id": "x", "name": "bash"}}, {"tc": {"id": "y", "name": "bash"}}]
    await _stub_unanswered_calls(calls, save_turn_msg=_save, exc=asyncio.CancelledError(), session_cancel=True)
    assert [(r, i) for r, _, i, _ in saved] == [("tool", "x"), ("tool", "y")]
    for _, content, _, meta in saved:
        assert content == CANCEL_STUB
        assert "Do not run it again" in content and "The call was stopped" in content
        assert meta == {"was_error": False, "aborted": True, "cancelled": True}


async def test_shutdown_cancel_keeps_the_error_stub():
    saved = []

    async def _save(role, content, **kw):
        saved.append((content, json.loads(kw["metadata"])))
        return 1

    await _stub_unanswered_calls([{"tc": {"id": "x"}}], save_turn_msg=_save, exc=asyncio.CancelledError())
    assert saved == [("Error: tool call cancelled before it returned.", {"was_error": True, "aborted": True})]


def test_session_cancel_is_told_apart_from_shutdown(monkeypatch):
    from types import SimpleNamespace

    from sessions.manager import get_manager

    mgr = get_manager()
    monkeypatch.setattr(mgr, "shutting_down", False)
    assert _is_session_cancel(SimpleNamespace(cancel_requested=True))
    assert not _is_session_cancel(SimpleNamespace(cancel_requested=False))
    monkeypatch.setattr(mgr, "shutting_down", True)
    assert not _is_session_cancel(SimpleNamespace(cancel_requested=True))


async def test_stubbed_cancel_compiles_as_one_paired_round():
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session(title="CancelPaired")
    db.add_message(sid, "user", "run the long command")
    tool_calls = json.dumps(
        [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": '{"command": "sleep 60"}'}}]
    )
    db.add_message(sid, "assistant", "", tool_calls=tool_calls)

    async def _save(role, content, **kw):
        return db.add_message(sid, role, content, tool_call_id=kw.get("tool_call_id"), metadata=kw.get("metadata"))

    await _stub_unanswered_calls(
        [{"tc": {"id": "c1", "name": "bash"}}], save_turn_msg=_save, exc=asyncio.CancelledError(), session_cancel=True
    )
    db.add_message(sid, "user", "what happened?")

    msgs = compile_context(sid).messages
    call_idx = [i for i, m in enumerate(msgs) if m.get("role") == "assistant" and m.get("tool_calls")]
    assert len(call_idx) == 1
    tool_rows = [(i, m) for i, m in enumerate(msgs) if m.get("role") == "tool" and m.get("tool_call_id") == "c1"]
    assert len(tool_rows) == 1, "exactly one tool row answers the cancelled call"
    i, row = tool_rows[0]
    assert i == call_idx[0] + 1
    assert "cancelled before it finished" in str(row.get("content"))


async def test_cancel_stub_says_how_long_the_call_ran():
    saved = []

    async def _save(role, content, **kw):
        saved.append((content, kw.get("latency_ms"), json.loads(kw["metadata"])))
        return 1

    await _stub_unanswered_calls(
        [{"tc": {"id": "x"}}], save_turn_msg=_save, exc=asyncio.CancelledError(), session_cancel=True, elapsed_s=701
    )
    content, latency, meta = saved[0]
    assert content.startswith("[cancelled after 701s")
    assert "Do not run it again" in content
    assert latency == 701000
    assert meta["elapsed_s"] == 701 and meta["cancelled"] is True
