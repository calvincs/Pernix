"""A global tool timeout set the floor for every parallel batch.

The backstop around a parallel batch took the larger of the slowest call's
own timeout and the tool_timeout setting. Every tool now has its own
timeout, so that setting only padded the backstop: a batch of five-second
calls could wedge for the whole global limit before anything noticed.

The backstop is now the queue-wait ceiling plus the slowest call's own
timeout plus the dispatch grace, and the setting is no longer read.
"""

from __future__ import annotations

from config import settings
from core.tools.executor import _DISPATCH_TIMEOUT_GRACE_S, _QUEUE_WAIT_CEILING_S, _batch_timeout
from core.tools.registry import ToolRegistry


def test_the_backstop_follows_the_batch_not_the_setting(monkeypatch):
    reg = ToolRegistry()
    reg.register("quick", func=lambda: "ok", description="q", parameters={}, parallel_safe=True, timeout=5)
    calls = [{"name": "quick", "arguments": {}}]
    expected = _QUEUE_WAIT_CEILING_S + 5 + 2 * _DISPATCH_TIMEOUT_GRACE_S
    for value in (1, 3600):
        monkeypatch.setattr(settings, "tool_timeout", value, raising=False)
        assert _batch_timeout([0], calls, reg) == expected
