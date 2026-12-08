"""A hosted MCP server expired idle sessions and every refresh warned about it.

Box, 2026-12-08: a remote streamable-HTTP server drops a session after a few
idle minutes. Every periodic tool refresh (20 minutes apart) then got a 404
"Unknown mcp-session-id", logged a WARNING, reconnected, and the SDK logged a
second WARNING when its DELETE for the dead session also came back 404.
Thirty-five pairs in a morning for a routine, self-healing event.

Now an expired session is info: the client drops it, starts a new session and
lists the tools again. The DELETE 404 is debug (the session is already gone,
which is what the DELETE asks for). A session lost again right after it was
made still warns, and the reconnect then waits with a growing backoff.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import uuid

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from core.extensions.mcp import manager as mgr
from core.extensions.mcp.config import MCPServerConfig
from core.extensions.mcp.manager import MCPConnection


class FakeServer:
    """Minimal streamable-HTTP MCP server that can forget its sessions."""

    def __init__(self):
        self.live: set[str] = set()
        self.initializes = 0
        self.deletes: list[int] = []

    def expire_all(self):
        self.live.clear()

    async def mcp(self, request: Request):
        sid = request.headers.get("mcp-session-id")
        if request.method == "GET":
            return Response(status_code=405)
        if request.method == "DELETE":
            code = 200 if sid in self.live else 404
            self.live.discard(sid)
            self.deletes.append(code)
            return Response(status_code=code)
        msg = await request.json()
        method = msg.get("method")
        if method == "initialize":
            self.initializes += 1
            new = uuid.uuid4().hex
            self.live.add(new)
            body = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {
                    "protocolVersion": msg["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake", "version": "1"},
                },
            }
            return JSONResponse(body, headers={"mcp-session-id": new})
        if sid not in self.live:
            return JSONResponse(
                {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32001, "message": "Unknown mcp-session-id"}},
                status_code=404,
            )
        if "id" not in msg:
            return Response(status_code=202)
        if method == "tools/list":
            tool = {"name": "browse", "description": "d", "inputSchema": {"type": "object", "properties": {}}}
            return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [tool]}})
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": {}})


@pytest.fixture
def server():
    fake = FakeServer()
    app = Starlette(routes=[Route("/mcp", fake.mcp, methods=["GET", "POST", "DELETE"])])
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    t = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not srv.started and time.time() < deadline:
        time.sleep(0.02)
    fake.url = f"http://127.0.0.1:{port}/mcp"
    yield fake
    srv.should_exit = True
    t.join(5)


class _Manager:
    def __init__(self):
        self.registered = 0

    def register_server_tools(self, conn, tools):
        self.registered += 1
        conn.registered = [t.name for t in tools]


@pytest.fixture(autouse=True)
def _mcp_on(monkeypatch):
    monkeypatch.setattr("config.settings.mcp_enabled", True)
    monkeypatch.setattr("config.settings.mcp_connect_timeout", 10)


async def _wait(pred, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_an_expired_session_starts_a_new_one_without_warnings(server, caplog):
    caplog.set_level(logging.DEBUG)
    conn = MCPConnection(MCPServerConfig(name="hosted", transport="http", url=server.url), _Manager())
    conn.start()
    try:
        await _wait(lambda: conn.status == "ready")
        assert server.initializes == 1
        conn.connected_at -= 3600  # an idle hour passed
        server.expire_all()

        await conn._refresh_tools()
        await _wait(lambda: conn.status == "ready" and server.initializes == 2)

        assert conn.registered == ["browse"]  # tools listed again on the new session
        assert 404 in server.deletes  # the client did close the dead session
        assert _warnings(caplog) == []
        assert any("session expired" in r.getMessage() for r in caplog.records)
        # The refresh works again on the new session.
        await conn._refresh_tools()
        assert conn.status == "ready" and server.initializes == 2
    finally:
        await conn.close()


async def test_a_session_lost_right_after_it_was_made_backs_off(server, caplog, monkeypatch):
    monkeypatch.setattr(mgr, "_BACKOFF_INITIAL", 0.3)
    caplog.set_level(logging.INFO)
    conn = MCPConnection(MCPServerConfig(name="hosted", transport="http", url=server.url), _Manager())
    conn.start()
    try:
        await _wait(lambda: conn.status == "ready")
        server.expire_all()
        await conn._refresh_tools()
        await _wait(lambda: conn.status == "degraded")
        assert server.initializes == 1  # no tight reconnect
        assert any("lost a new session" in m for m in _warnings(caplog))
        await _wait(lambda: conn.status == "ready" and server.initializes == 2)
        assert conn._fast_loss_streak == 1
    finally:
        await conn.close()


def test_the_termination_404_is_debug_but_other_failures_still_warn(caplog):
    log = logging.getLogger("mcp.client.streamable_http")
    mgr.install_session_delete_filter()
    mgr.install_session_delete_filter()
    assert sum(isinstance(f, mgr._GoneSessionDeleteFilter) for f in log.filters) == 1
    caplog.set_level(logging.DEBUG)
    log.warning("Session termination failed: 404")
    log.warning("Session termination failed: 500")
    assert _warnings(caplog) == ["Session termination failed: 500"]
