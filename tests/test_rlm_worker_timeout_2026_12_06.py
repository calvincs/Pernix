"""An RLM run started by a worker gets the lower worker cap.

The parent waits on the worker for as long as the run lasts, so a worker
used to hold its parent for the full rlm_timeout_seconds (1800 s on a real
box). A worker's run now stops at rlm_worker_timeout_seconds; the timeout
result already saves durable outputs and names continue_from.
"""

from types import SimpleNamespace

from core.extensions.rlm import _run_timeout


def test_worker_gets_the_lower_cap(monkeypatch):
    monkeypatch.setattr("config.settings.rlm_timeout_seconds", 1800)
    monkeypatch.setattr("config.settings.rlm_worker_timeout_seconds", 900)
    assert _run_timeout(SimpleNamespace(session_type="worker"), "w") == 900.0


def test_worker_row_is_read_when_the_session_is_not_loaded(monkeypatch):
    from db import models as db

    monkeypatch.setattr("config.settings.rlm_timeout_seconds", 1800)
    monkeypatch.setattr("config.settings.rlm_worker_timeout_seconds", 600)
    parent = db.create_session()
    worker = db.create_session(session_type="worker", parent_session_id=parent)
    assert _run_timeout(None, worker) == 600.0
    assert _run_timeout(None, parent) == 1800.0


def test_a_normal_session_keeps_the_setting(monkeypatch):
    monkeypatch.setattr("config.settings.rlm_timeout_seconds", 1800)
    monkeypatch.setattr("config.settings.rlm_worker_timeout_seconds", 900)
    assert _run_timeout(SimpleNamespace(session_type="normal"), "s") == 1800.0


def test_the_worker_cap_never_raises_the_run_timeout(monkeypatch):
    monkeypatch.setattr("config.settings.rlm_timeout_seconds", 300)
    monkeypatch.setattr("config.settings.rlm_worker_timeout_seconds", 900)
    assert _run_timeout(SimpleNamespace(session_type="worker"), "w") == 300.0
    monkeypatch.setattr("config.settings.rlm_worker_timeout_seconds", 0)
    assert _run_timeout(SimpleNamespace(session_type="worker"), "w") == 300.0
