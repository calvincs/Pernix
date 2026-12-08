"""A child's rlm_query stub waited a fixed 3,900 s.

The stub's socket timeout exists so a vanished parent cannot hang the
child, but it was a constant: a nested run on a clock above 3,900 s (plus
its queue credit) was abandoned by its own stub while the parent was still
working on it. The parent now sends the run's hard deadline with
load_context and each stub waits the remaining time plus 60 s.
"""

import importlib
import os
import shutil
import socket
import sys
import tempfile
import threading

import pytest

from core.extensions.rlm.child_env import ChildREPL, stage_context
from core.extensions.rlm.protocol import recv_frame, send_frame


@pytest.fixture
def cr():
    saved = list(sys.path)  # the module strips "" and "." from sys.path on import
    try:
        mod = importlib.import_module("core.extensions.rlm.child_runner")
    finally:
        sys.path[:] = saved
    return mod


class _Clock:
    def __init__(self):
        self.t = 10_000.0

    def monotonic(self):
        return self.t


def test_depth_two_stub_waits_out_a_long_run(cr, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(cr, "time", clock)
    runner = cr.ChildREPLRunner("/nonexistent.sock")
    # A 4,000 s clock plus its full queue credit, as a nested run sees it.
    runner.load_context({"items": [], "hard_deadline_in": 7_600.0})
    assert runner._stub_timeout(cr._RLM_STUB_TIMEOUT) == pytest.approx(7_660.0)
    clock.t += 4_000.0  # deep into the run, past the old 3,900 s stub limit
    assert runner._stub_timeout(cr._RLM_STUB_TIMEOUT) == pytest.approx(3_660.0)
    clock.t += 10_000.0  # past the end: slack only
    assert runner._stub_timeout(cr._LLM_STUB_TIMEOUT) == pytest.approx(60.0)


def test_without_a_deadline_the_stub_falls_back_to_the_constants(cr):
    runner = cr.ChildREPLRunner("/nonexistent.sock")
    assert runner._stub_timeout(cr._RLM_STUB_TIMEOUT) == cr._RLM_STUB_TIMEOUT
    assert cr._RLM_STUB_TIMEOUT >= 14_400 + 3_600


def test_the_stub_uses_the_derived_timeout_on_the_socket(cr, monkeypatch):
    short = tempfile.mkdtemp(dir="/tmp")  # AF_UNIX paths are short
    sock_path = os.path.join(short, "llm.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)

    def serve():
        conn, _ = srv.accept()
        with conn:
            frame = recv_frame(conn)
            send_frame(conn, {"ok": True, "response": "nested:" + frame["prompt"]})

    threading.Thread(target=serve, daemon=True).start()
    seen = []
    runner = cr.ChildREPLRunner(sock_path)
    runner.load_context({"items": [], "hard_deadline_in": 5_000.0})
    real = runner._broker
    monkeypatch.setattr(runner, "_broker", lambda p, t: (seen.append(t), real(p, t))[1])
    assert runner._rlm_query("q") == "nested:q"
    assert seen and seen[0] > 3_900
    srv.close()
    shutil.rmtree(short, ignore_errors=True)


def test_the_parent_sends_the_hard_deadline(tmp_path, monkeypatch):
    import time

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    staged = stage_context(run_dir, text="body")
    c = ChildREPL(run_dir)
    sent = []
    monkeypatch.setattr(c, "_roundtrip", lambda frame, deadline: (sent.append(frame), {"ok": True, "chars": 4})[1])
    c.load_context(staged, hard_deadline=time.monotonic() + 7_200)
    assert 7_190 < sent[0]["hard_deadline_in"] <= 7_200
