"""Raising a command limit in Settings did nothing until a restart.

The tool registry stored each dispatch timeout as a number taken from the
settings once, at registration. bash, job_status and every MCP tool copied
their limit from a setting (shell_timeout, the job-status wait, the MCP call
timeout) at boot, so a higher value saved in Settings still had the old
dispatch clock kill the call at the old limit.

Now a registered timeout may be a callable, resolved at each call. These
three tools register one, and every reader (dispatch, the batch backstop,
the tool listing) resolves it at call time.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from config import settings
from core.tools import registry as regmod
from core.tools.executor import _DISPATCH_TIMEOUT_GRACE_S, _batch_timeout, _resolve_timeout


def _fresh_registry(monkeypatch, tmp_path):
    fresh = regmod.ToolRegistry()
    monkeypatch.setattr(regmod, "_registry", fresh)
    monkeypatch.setattr(regmod, "TOOLS_CONFIG_PATH", tmp_path / "tools.json")
    return fresh


def test_the_live_timeout_flag_exists():
    assert regmod.LIVE_TIMEOUTS is True


def test_bash_follows_shell_timeout_without_a_restart(monkeypatch, tmp_path):
    from core.tools.builtin import core_tools

    reg = _fresh_registry(monkeypatch, tmp_path)
    core_tools.register(reg)
    bash = reg.get("bash")
    monkeypatch.setattr(settings, "shell_timeout", 30)
    assert _resolve_timeout(bash, {}) == 30 + _DISPATCH_TIMEOUT_GRACE_S
    monkeypatch.setattr(settings, "shell_timeout", 90)
    assert _resolve_timeout(bash, {}) == 90 + _DISPATCH_TIMEOUT_GRACE_S
    # A per-call argument below the live default is raised to it.
    assert _resolve_timeout(bash, {"timeout": 60}) == 90 + _DISPATCH_TIMEOUT_GRACE_S
    assert _resolve_timeout(bash, {"timeout": 120}) == 120 + _DISPATCH_TIMEOUT_GRACE_S
    calls = [{"name": "bash", "arguments": {}}]
    assert _batch_timeout([0], calls, reg) >= 90 + _DISPATCH_TIMEOUT_GRACE_S


def test_job_status_follows_its_wait_limit(monkeypatch):
    from core.tools.builtin import jobs_tool

    reg = MagicMock()
    jobs_tool.register(reg)
    status = [c.kwargs for c in reg.register.call_args_list if c.kwargs["name"] == "job_status"][0]
    tool = SimpleNamespace(timeout=status["timeout"], max_timeout=status.get("max_timeout", 0))
    monkeypatch.setattr(jobs_tool, "JOBS_STATUS_MAX_WAIT_S", 50)
    assert _resolve_timeout(tool, {}) == 50 + 15 + _DISPATCH_TIMEOUT_GRACE_S
    monkeypatch.setattr(jobs_tool, "JOBS_STATUS_MAX_WAIT_S", 1234)
    assert _resolve_timeout(tool, {}) == 1234 + 15 + _DISPATCH_TIMEOUT_GRACE_S


@pytest.mark.parametrize("seconds", [20, 200])
def test_an_mcp_tool_follows_the_call_timeout(monkeypatch, tmp_path, seconds):
    from core.extensions.mcp.config import MCPServerConfig
    from core.extensions.mcp.manager import MCPConnection, MCPManager

    reg = _fresh_registry(monkeypatch, tmp_path)
    conn = MCPConnection(MCPServerConfig(name="live", transport="stdio", command="true"), MCPManager())
    tool = SimpleNamespace(name="echo", description="echo", input_schema={"type": "object"}, annotations=None)
    conn._manager.register_server_tools(conn, [tool])
    registered = reg.get(next(iter(conn.registered)))
    monkeypatch.setattr(settings, "mcp_call_timeout", seconds)
    assert _resolve_timeout(registered, {}) == seconds + 15 + _DISPATCH_TIMEOUT_GRACE_S


async def test_the_tool_listing_shows_the_live_number(monkeypatch, tmp_path):
    from api.routers import tools as tools_router

    reg = _fresh_registry(monkeypatch, tmp_path)
    reg.register(name="live_t", func=lambda: "ok", description="d", parameters={}, timeout=lambda: 77)
    monkeypatch.setattr("db.models.get_signals_by_subjects", lambda subjects: [])
    out = await tools_router.list_tools()
    assert [r["timeout"] for r in out["tools"] if r["name"] == "live_t"] == [77]
