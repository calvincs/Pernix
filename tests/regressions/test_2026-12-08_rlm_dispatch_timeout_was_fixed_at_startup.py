"""rlm_process's dispatch timeout was computed once, at startup.

The tool body reads rlm_timeout_seconds live, but the executor's limit was
the value at registration: after a live raise the dispatcher gave up on a
run the engine still had time for. When the registry resolves timeouts at
dispatch time (LIVE_TIMEOUTS), the tool registers a callable that reads the
setting each call; until then it keeps the integer.
"""

from config import settings
from core.extensions import rlm
from core.tools import registry as registry_module
from core.tools.registry import ToolRegistry


def _register(monkeypatch):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    reg = ToolRegistry()
    rlm.register(reg)
    return reg.get("rlm_process")


def test_live_registry_gets_a_callable_that_follows_the_setting(monkeypatch):
    monkeypatch.setattr(registry_module, "LIVE_TIMEOUTS", True, raising=False)
    captured = {}
    real = ToolRegistry.register

    def spy(self, *a, **kw):
        captured["timeout"] = kw.get("timeout")
        kw["timeout"] = 1  # the old registry takes only integers
        return real(self, *a, **kw)

    monkeypatch.setattr(ToolRegistry, "register", spy)
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 900)
    _register(monkeypatch)
    fn = captured["timeout"]
    assert callable(fn)
    assert fn() == 900 + 1800 + 60
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 3600)
    assert fn() == 7200 + 60


def test_old_registry_keeps_the_integer(monkeypatch):
    monkeypatch.setattr(registry_module, "LIVE_TIMEOUTS", False, raising=False)
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 900)
    tool = _register(monkeypatch)
    assert tool.timeout == 900 + 1800 + 60
