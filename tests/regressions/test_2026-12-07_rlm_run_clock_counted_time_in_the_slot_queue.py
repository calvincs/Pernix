"""Regression — 2026-12-07, the RLM run clock counted time spent in the slot queue.

The run deadline was start + timeout_seconds, and every root and sub call's
wait for a local LLM slot ran against it. With workers busy on three slots, a
run could spend most of its 900 s queued and time out after a few minutes of
model work. Nothing capped how many runs one session started at once, so
parallel runs queued behind each other.

Now the run clock credits queue time back (up to budget * (1 + 2.0)), and a
session may have one run in flight (worker) or two (other sessions); an
extra run is refused at once with the refusal marker.
"""

from __future__ import annotations

import asyncio
import threading
import types

import pytest

from config import settings
from core.extensions import rlm as rlm_ext
from core.extensions.rlm import rlm_process
from core.extensions.rlm.types import RLMRunResult
from core.llm import semaphore as semmod
from core.tools.executor import OUTCOME_KEY, REFUSAL_MARKER
from db import models as db

FINAL = "```repl\nanswer['content'] = 'all done'\nanswer['ready'] = True\n```"


@pytest.fixture
def loop_thread():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(5)
    loop.close()


class _QueuedClient:
    """Each chat first 'queues' for queue_s (driven through the slot meter,
    as the scheduler does), then works for model_s."""

    def __init__(self, queue_s: float, model_s: float, script: list[str]):
        self.queue_s = queue_s
        self.model_s = model_s
        self.script = list(script)
        self.calls = 0

    async def chat(self, messages, **kw):
        self.calls += 1
        meter = semmod._slot_meter.get()
        if meter is not None:
            meter.begin()
        try:
            await asyncio.sleep(self.queue_s)
        finally:
            if meter is not None:
                meter.end()
        await asyncio.sleep(self.model_s)
        text = self.script.pop(0) if self.script else FINAL
        return types.SimpleNamespace(content=text)


def _run(monkeypatch, loop, client, budget):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    monkeypatch.setattr(settings, "rlm_timeout_seconds", budget)
    monkeypatch.setattr(settings, "rlm_max_depth", 1)
    monkeypatch.setattr(rlm_ext, "_CHAT_POLL_S", 0.05)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    out = rlm_process("what is in it?", "inline source text", _context={"_loop": loop, "session_id": ""})
    return out[0] if isinstance(out, tuple) else out


def test_queue_time_beyond_the_budget_is_credited(monkeypatch, loop_thread):
    # Three calls, 0.9 s queued each (2.7 s) against a 1.5 s budget.
    client = _QueuedClient(0.9, 0.05, ["thinking", "still thinking", FINAL])
    text = _run(monkeypatch, loop_thread, client, 1.5)
    assert ": completed," in text, text
    assert client.calls == 3


def test_model_time_beyond_the_budget_still_times_out(monkeypatch, loop_thread):
    client = _QueuedClient(0.0, 3.0, [FINAL])
    text = _run(monkeypatch, loop_thread, client, 1.0)
    assert "status=timeout" in text or ": timeout," in text, text


def test_unlimited_queueing_stops_at_the_hard_ceiling(monkeypatch, loop_thread):
    import time

    client = _QueuedClient(60.0, 0.0, [FINAL])
    started = time.monotonic()
    text = _run(monkeypatch, loop_thread, client, 0.4)
    elapsed = time.monotonic() - started
    assert "status=timeout" in text or ": timeout," in text, text
    assert elapsed < 0.4 * 3 + 3.0


def _canned(monkeypatch):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    monkeypatch.setattr("core.llm.client.ensure_session_budget", lambda sid, s: 99999.0)
    monkeypatch.setattr("core.llm.client.session_seconds_remaining", lambda sid: float("inf"))
    canned = RLMRunResult(answer="canned answer", status="completed", iterations=1, subcalls=0, duration=1.0)
    monkeypatch.setattr("core.extensions.rlm.engine.RLMEngine.run", lambda self: canned)


def _rlm_rows(sid):
    from db.database import connect_sessions

    with connect_sessions() as conn:
        return conn.execute("SELECT COUNT(*) FROM rlm_runs WHERE session_id = ?", (sid,)).fetchone()[0]


def test_second_run_in_a_worker_is_refused(monkeypatch, mock_llm_client):
    _canned(monkeypatch)
    sid = db.create_session(title="rlm gate worker", session_type="worker")
    monkeypatch.setitem(rlm_ext._active_runs, sid, 1)  # one run already in flight
    out = rlm_process("q?", "inline text body", _context={"_loop": object(), "session_id": sid})
    assert isinstance(out, tuple)
    text, meta = out
    assert text.startswith("Error: this session already has 1 rlm_process run(s) in flight (limit 1)")
    assert meta[REFUSAL_MARKER] is True and meta[OUTCOME_KEY] is True
    assert _rlm_rows(sid) == 0
    assert rlm_ext._active_runs[sid] == 1  # the refused call did not count itself


def test_other_sessions_may_run_two(monkeypatch, mock_llm_client):
    _canned(monkeypatch)
    sid = db.create_session(title="rlm gate normal")
    monkeypatch.setitem(rlm_ext._active_runs, sid, 1)
    out = rlm_process("q?", "inline text body", _context={"_loop": object(), "session_id": sid})
    text = out[0] if isinstance(out, tuple) else out
    assert "canned answer" in text
    assert rlm_ext._active_runs[sid] == 1  # released after the run
    monkeypatch.setitem(rlm_ext._active_runs, sid, 2)
    out = rlm_process("q?", "inline text body", _context={"_loop": object(), "session_id": sid})
    assert out[0].startswith("Error: this session already has 2")
