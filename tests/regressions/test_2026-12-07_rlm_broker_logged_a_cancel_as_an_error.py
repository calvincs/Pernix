"""Regression — 2026-12-07, the RLM broker logged a run's end as an ERROR traceback.

When a run ends, LLMBroker.stop() shuts the sub-call pool down with
cancel_futures=True. A batched request still waiting on queued items then
hit concurrent.futures.CancelledError in f.result() (an Exception subclass
on Python 3.8+), which reached the handler's logger.exception("RLM broker
dispatch failed"). Cancelled items now come back as inline errors, and a
cancel that escapes dispatch is logged at DEBUG.
"""

from __future__ import annotations

import logging
import shutil
import socket
import threading
import time

import pytest

from core.extensions.rlm import broker as broker_mod
from core.extensions.rlm.broker import LLMBroker, SubcallLedger
from core.extensions.rlm.child_env import resolve_socket_dir
from core.extensions.rlm.protocol import recv_frame, send_frame
from core.extensions.rlm.types import RLMCaps


@pytest.fixture
def sock_dir(tmp_path):
    path, private = resolve_socket_dir(tmp_path)
    yield path
    if private:
        shutil.rmtree(path, ignore_errors=True)


def test_stop_during_a_batched_request_logs_no_error(sock_dir, caplog):
    release = threading.Event()

    def sub_chat(prompt, model, timeout):
        release.wait(10)
        return f"echo:{prompt}"

    sock_path = sock_dir / "b.sock"
    broker = LLMBroker(
        sock_path,
        sub_chat=sub_chat,
        caps=RLMCaps(max_subcalls=50, max_concurrent_subcalls=1),
        ledger=SubcallLedger(50),
    )
    broker.start()
    caplog.set_level(logging.DEBUG, logger=broker_mod.logger.name)

    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(str(sock_path))
    send_frame(conn, {"type": "llm_batched", "prompts": ["a", "b", "c"]})

    deadline = time.monotonic() + 5
    while broker.in_flight() < 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert broker.in_flight() == 1

    broker.stop()
    release.set()
    conn.settimeout(10)
    reply = recv_frame(conn)
    conn.close()

    assert reply["ok"] is True
    assert reply["responses"][0] == "echo:a"
    assert all(r.startswith("Error: run ended before this sub-call started") for r in reply["responses"][1:])
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_cancel_escaping_dispatch_is_debug(sock_dir, caplog, monkeypatch):
    import concurrent.futures

    sock_path = sock_dir / "c.sock"
    broker = LLMBroker(sock_path, sub_chat=lambda p, m, t: "x", caps=RLMCaps(max_subcalls=5), ledger=SubcallLedger(5))

    def boom(frame):
        raise concurrent.futures.CancelledError()

    monkeypatch.setattr(broker, "dispatch", boom)
    broker.start()
    caplog.set_level(logging.DEBUG, logger=broker_mod.logger.name)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(str(sock_path))
    send_frame(conn, {"type": "llm", "prompt": "a"})
    conn.settimeout(10)
    reply = recv_frame(conn)
    conn.close()
    broker.stop()
    assert reply == {"ok": False, "error": "run cancelled"}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
