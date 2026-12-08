"""Regression — 2026-12-07: an RLM model call that raised TimeoutError spun.

The tool thread waits on a model call in one-second slices and treats the
slice's TimeoutError as "still running, look again". A call that itself
ended with a TimeoutError raises the same class from future.result() at
once, every time, so the loop span without sleeping until the call's whole
model-time allowance had passed. A finished call's own error is now raised
as it is.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from config import settings
from core.extensions import rlm as rlm_ext
from core.extensions.rlm import rlm_process


@pytest.fixture
def loop_thread():
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(5)
    loop.close()


class _TimesOutAtOnce:
    def __init__(self):
        self.calls = 0

    async def chat(self, messages, **kw):
        self.calls += 1
        raise TimeoutError("upstream read timed out")


def test_a_call_that_raises_a_timeout_ends_the_run_at_once(monkeypatch, loop_thread):
    client = _TimesOutAtOnce()
    monkeypatch.setattr(settings, "rlm_enabled", True)
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 60)
    monkeypatch.setattr(settings, "rlm_max_depth", 1)
    monkeypatch.setattr(rlm_ext, "_CHAT_POLL_S", 0.05)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)

    started = time.monotonic()
    out = rlm_process("what is in it?", "inline source text", _context={"_loop": loop_thread, "session_id": ""})
    elapsed = time.monotonic() - started

    text = out[0] if isinstance(out, tuple) else out
    assert client.calls == 1
    assert "timeout" in text
    assert elapsed < 20, f"the run waited {elapsed:.0f}s on a call that had already failed"
