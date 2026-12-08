"""Regression — 2026-12-08, the RLM timeout shim outlived its registry.

Wave 1 let rlm_process register either a callable or an integer, depending
on a LIVE_TIMEOUTS flag in the tool registry, so it could merge before or
after the registry learned to resolve callables. Every registry does now:
the flag and the shim are gone, and the tool always registers the callable.
"""

from pathlib import Path

from config import settings
from core.extensions import rlm
from core.tools import registry as registry_module
from core.tools.registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[2]


def test_the_flag_and_the_shim_are_gone():
    assert not hasattr(registry_module, "LIVE_TIMEOUTS")
    assert not hasattr(rlm, "_registered_timeout")
    for path in (ROOT / "core").rglob("*.py"):
        assert "LIVE_TIMEOUTS" not in path.read_text(encoding="utf-8"), path


def test_rlm_process_registers_the_callable(monkeypatch):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    reg = ToolRegistry()
    rlm.register(reg)
    assert reg.get("rlm_process").timeout is rlm._dispatch_timeout
