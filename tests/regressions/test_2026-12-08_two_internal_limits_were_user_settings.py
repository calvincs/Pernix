"""Two internal limits were user settings nobody needed to change.

The cap on an MCP tool's description and the size above which a tool result
is bound into the session kernel were both Settings entries. Neither is a
preference: one guards the system prompt against untrusted server text, the
other is a tuning constant of the result binder. They are now module
constants next to their readers (MCP_MAX_DESCRIPTION_CHARS = 1024 in the MCP
bridge, LARGE_RESULT_BIND_THRESHOLD = 20000 in the executor), and the
settings are no longer read.
"""

from __future__ import annotations

from types import SimpleNamespace

from config import settings
from core.extensions.mcp import bridge
from core.tools import executor


def test_the_description_cap_is_a_constant(monkeypatch):
    assert bridge.MCP_MAX_DESCRIPTION_CHARS == 1024
    tool = SimpleNamespace(name="t", description="x" * 5000)
    monkeypatch.setattr(settings, "mcp_max_description_chars", 8000, raising=False)
    assert len(bridge.build_description("srv", tool)) <= 1024
    monkeypatch.setattr(bridge, "MCP_MAX_DESCRIPTION_CHARS", 300)
    assert len(bridge.build_description("srv", tool)) <= 300


def test_the_bind_threshold_is_a_constant():
    assert executor.LARGE_RESULT_BIND_THRESHOLD == 20000
