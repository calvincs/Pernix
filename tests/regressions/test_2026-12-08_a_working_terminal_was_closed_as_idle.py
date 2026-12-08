"""A terminal that was still working was closed as idle or at a lifetime cap.

The idle clock counted only tool calls, so a long build or download printing
steadily in a terminal was closed after the idle limit because the model was
waiting rather than typing. A separate lifetime cap closed every terminal
after a fixed time whatever it was doing.

Now idle means no tool call AND no output for TERMINAL_IDLE_TIMEOUT_S
(30 minutes); output stamps the terminal as used. There is no lifetime cap.
The idle limit and the per-session cap are module constants, no longer
settings.
"""

from __future__ import annotations

import time

import pytest

from core.tools.builtin import terminal_tool
from db import models as db


@pytest.fixture
def term():
    ctx = {"session_id": db.create_session(title="terminal idle")}
    yield lambda **kw: terminal_tool.terminal(_context=ctx, **kw)
    terminal_tool.close_all()


def _pid(opened: str) -> int:
    return int(opened.split("running pid ")[1].split()[0])


def _alive(pid: int) -> bool:
    try:
        state = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def test_the_limits_are_constants():
    assert terminal_tool.TERMINAL_IDLE_TIMEOUT_S == 1800
    assert terminal_tool.TERMINAL_MAX_PER_SESSION == 4
    assert not hasattr(terminal_tool, "TERMINAL_MAX_LIFETIME_S")


def test_a_terminal_that_keeps_printing_outlives_the_idle_limit(term, monkeypatch):
    monkeypatch.setattr(terminal_tool, "TERMINAL_IDLE_TIMEOUT_S", 3)
    pid = _pid(term(action="open", command="bash -c 'while true; do echo tick; sleep 1.5; done'", wait_seconds=0.5))
    time.sleep(7)  # more than twice the idle limit, with no tool call
    assert _alive(pid)


def test_a_silent_terminal_is_closed(term, monkeypatch):
    monkeypatch.setattr(terminal_tool, "TERMINAL_IDLE_TIMEOUT_S", 1)
    pid = _pid(term(action="open", command="sleep 600", wait_seconds=0.5))
    deadline = time.time() + 10
    while _alive(pid) and time.time() < deadline:
        time.sleep(0.2)
    assert not _alive(pid)
