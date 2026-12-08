"""bash refused any command that needed more than half an hour.

The per-call `timeout` override was capped at 1800 seconds, so a long
transcription or build had to be split up or moved to a job even when the
model asked for more time. The ceiling is now two hours, the model-facing
text says so, and the registration's max_timeout agrees with the clamp
inside the tool so the dispatcher does not cut the call short.
"""

from __future__ import annotations

from core.tools.builtin import core_tools
from core.tools.executor import _DISPATCH_TIMEOUT_GRACE_S, _resolve_timeout
from core.tools.registry import ToolRegistry


def test_the_ceiling_is_two_hours_and_the_text_says_so():
    assert core_tools.BASH_MAX_TIMEOUT == 7200
    reg = ToolRegistry()
    core_tools.register(reg)
    bash = reg.get("bash")
    assert bash.max_timeout == 7200
    assert "max 7200" in bash.description
    assert "7200s (2 hours)" in bash.parameters["properties"]["timeout"]["description"]
    assert "1800" not in bash.description


def test_a_long_request_reaches_the_dispatcher():
    reg = ToolRegistry()
    core_tools.register(reg)
    bash = reg.get("bash")
    assert _resolve_timeout(bash, {"timeout": 2400}) == 2400 + _DISPATCH_TIMEOUT_GRACE_S
    assert _resolve_timeout(bash, {"timeout": 99999}) == 7200 + _DISPATCH_TIMEOUT_GRACE_S
