"""rlm_process's dispatch timeout was computed once, at startup.

The tool body reads rlm_timeout_seconds live, but the executor's limit was
the value at registration: after a live raise the dispatcher gave up on a
run the engine still had time for. The tool registers a callable that the
registry resolves at dispatch, so the limit follows the setting each call.
(The LIVE_TIMEOUTS shim that kept an integer for an older registry is gone;
see test_2026-12-08_the_rlm_timeout_shim_outlived_its_registry.py.)
"""

from config import settings
from core.extensions import rlm
from core.tools.registry import ToolRegistry, resolve_timeout


def _register(monkeypatch):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    reg = ToolRegistry()
    rlm.register(reg)
    return reg.get("rlm_process")


def test_the_registered_timeout_follows_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 900)
    tool = _register(monkeypatch)
    assert callable(tool.timeout)
    assert resolve_timeout(tool.timeout) == 900 + 1800 + 60
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 3600)
    assert resolve_timeout(tool.timeout) == 7200 + 60
