"""An RLM run has one run clock, whoever starts it.

A worker's run used to stop at a separate, lower worker cap, so a long
analysis started by a worker was cut and redone. Every run now gets
rlm_timeout_seconds; the worker setting is no longer read.
"""

import inspect
from types import SimpleNamespace

import core.extensions.rlm as rlm
from core.extensions.rlm import _run_timeout


def test_a_worker_run_gets_the_same_clock_as_any_run(monkeypatch):
    monkeypatch.setattr("config.settings.rlm_timeout_seconds", 2400)
    assert _run_timeout(SimpleNamespace(session_type="worker"), "w") == 2400.0
    assert _run_timeout(SimpleNamespace(session_type="normal"), "s") == 2400.0
    assert _run_timeout(None, "") == 2400.0


def test_the_worker_setting_is_not_read():
    assert "rlm_worker_timeout_seconds" not in inspect.getsource(rlm)
