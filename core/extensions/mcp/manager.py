"""Pernix — MCP connection manager: one supervised connection per server.

Runs on the main FastAPI event loop (the SDK is asyncio-native); sync tool
wrappers on executor threads marshal in via run_coroutine_threadsafe — the
same bridge every other extension uses. Each connection is a supervisor task
that owns the SDK's async context stack (transport → ClientSession), because
anyio scopes must be entered and exited by the same task; other tasks only
await requests against the held session, which multiplexes concurrently.

Lifecycle per connection:
  connecting → ready → (degraded ⇄ connecting on failure, with backoff)
                     → idle (stdio suspended after mcp_idle_seconds; the
                             next call respawns it)
                     → stopped/disabled
Tools stay registered while a server is degraded or idle — a call returns a
clear error or transparently resumes the server. Removal/toggle-off is the
only path that unregisters.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import AsyncExitStack
from pathlib import Path

from config import APP_VERSION, settings
from core.extensions.mcp.config import (
    MCPServerConfig,
    expand_mapping,
    expand_placeholders,
    load_server_configs,
    pernix_tool_name,
    save_server_configs,
)

logger = logging.getLogger("pernix.ext.mcp")

# stdio children's stderr lands here, one file per server (patchable in tests).
LOG_DIR = Path("data/logs")

_BACKOFF_INITIAL = 5.0
_BACKOFF_MAX = 300.0
# A server that was never ready alerts only after this many failed connect
# cycles (a wrong URL shouldn't page on the first boot-time blip); a server
# that WAS ready alerts on the first drop.
_NEVER_READY_ALERT_CYCLES = 3
# Consecutive protocol-level call failures before the breaker forces a
# reconnect cycle (transport-level failures reconnect immediately).
_CALL_FAILURE_BREAKER = 3
# A session the server forgets within this long of making it is a fault, not
# an idle expiry: reconnect with backoff instead of at once.
_SESSION_LOST_FAST_S = 60.0
_MAX_TOOLS_HARD = 500  # pagination sanity bound


# A streamable-HTTP server that restarted, or that expired the session, answers
# every later request with 404. The SDK passes the server's own JSON-RPC error
# through when there is one ("Unknown mcp-session-id") and says "Session
# terminated" when there is not, so the wording is all there is to match on.
_SESSION_LOST_RE = re.compile(
    r"session[\s\w-]*(unknown|terminated|expired|not found|invalid|closed)"
    r"|(unknown|terminated|expired|invalid|no valid)[\s\w-]*session",
    re.IGNORECASE,
)


def session_lost(e: BaseException) -> bool:
    """True when the server says it no longer knows this session.

    The held connection can never work again: only a fresh initialize gets a
    new session id. Left alone, the server stayed "ready" and failed every
    tool refresh for hours (box, 2026-11-21).
    """
    return bool(_SESSION_LOST_RE.search(describe_error(e)))


class _GoneSessionDeleteFilter(logging.Filter):
    """Demote the SDK's "Session termination failed: 404" to debug.

    Closing an HTTP session sends DELETE. When the server already forgot the
    session it answers 404, which is the state the DELETE asks for, yet the
    SDK warns about it on every reconnect after an expiry.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING and record.getMessage().strip() == "Session termination failed: 404":
            logger.debug("MCP session was already gone when closed (DELETE answered 404)")
            return False
        return True


def install_session_delete_filter() -> None:
    log = logging.getLogger("mcp.client.streamable_http")
    if not any(isinstance(f, _GoneSessionDeleteFilter) for f in log.filters):
        log.addFilter(_GoneSessionDeleteFilter())


install_session_delete_filter()


class MCPUnavailable(RuntimeError):
    """The server can't take this call right now (disabled, degraded, closed)."""


class MCPCallCancelled(Exception):
    """The owning dispatch stopped this call BEFORE the request was sent.

    Only raised on the loop, from the checks either side of ensure_ready(),
    where "nothing reached the server" is a fact rather than a hope. A call
    cancelled after that point cannot make the same claim — transport
    cancellation says nothing about what the remote already did — and is
    reported as the uncertain case it is. Deliberately a plain Exception:
    a CancelledError raised inside a task marks the task cancelled, and the
    concurrent future on the bridge thread would then see a bare cancel with
    this distinction erased.
    """


def describe_error(e: BaseException) -> str:
    """Human-readable root cause for UI/status surfaces.

    anyio task groups (which every SDK transport uses) surface failures as
    'unhandled errors in a TaskGroup (1 sub-exception)' — unwrap to the real
    leaf (connection refused, DNS failure, 401) before showing a person.
    """
    depth = 0
    while isinstance(e, BaseExceptionGroup) and e.exceptions and depth < 5:
        e = e.exceptions[0]
        depth += 1
    # Transport errors quote the request URL, and some services carry their
    # key in its query string. This text goes to notices and to the model.
    from core.logging_setup import redact_url

    msg = redact_url(str(e).strip())
    return msg if msg else type(e).__name__


def _notify(name: str, title: str, body: str) -> None:
    """One-shot operator notification, keyed by server name so the bell row
    coalesces per server and closes itself when that server is ready again
    (see `_resolve_alert`). Best-effort: notices.notify never raises."""
    from core import notices

    notices.notify("system.mcp_down", title, body, subject=name, link={"kind": "tab", "tab": "mcp"})


def _resolve_alert(name: str) -> None:
    """The server is reachable again — close its open "unreachable" row.
    Unconditional (not gated on `_alerted`) so a row left open by a previous
    process also clears on the first successful connect after a restart."""
    from core import notices

    notices.resolve("system.mcp_down", name)


class MCPConnection:
    """Supervised connection to one MCP server."""

    def __init__(self, cfg: MCPServerConfig, manager: "MCPManager"):
        self.cfg = cfg
        self._manager = manager
        self.status = "disabled" if not cfg.enabled else "connecting"
        self.error = ""
        self.server_info = ""
        self.registered: dict[str, str] = {}  # pernix tool name -> remote tool name
        self.connected_at = 0.0
        self.last_used = 0.0
        self.last_refresh = 0.0
        self.consecutive_call_failures = 0
        self._degraded_until = 0.0
        self._session = None
        self._task: asyncio.Task | None = None
        self._closing = False
        # Set once teardown has definitely happened, by close() or abandon().
        # A cancelled shutdown has to know which connections it actually
        # finished with, and status alone can't say: the supervisor writes
        # "stopped" on its own way out too.
        self._closed = False
        # Which manager generation owns this connection. Set by _spawn.
        self.generation = 0
        self._suspend_requested = False
        self._inflight = 0
        self._was_ready = False
        self._fail_cycles = 0
        self._alerted = False
        self._refresh_task: asyncio.Task | None = None
        # Wake events use replace-after-wake semantics: setters never clear;
        # the supervisor swaps in a fresh Event right after it wakes, so a
        # set() landing while the supervisor isn't waiting stays pending and
        # short-circuits the next wait instead of being lost.
        self._resume_evt = asyncio.Event()  # wakes idle/backoff waits
        # Set when a refresh finds a just-made session already gone; the
        # supervisor then reconnects after a growing wait, not at once.
        self._backoff_next_drop = False
        self._fast_loss_streak = 0
        self._drop_evt = asyncio.Event()  # drops the held connection
        self._ready_waiters: list[asyncio.Future] = []

    # --- public surface (call on the event loop) ---

    @property
    def call_timeout(self) -> int:
        return self.cfg.timeout or max(5, settings.mcp_call_timeout)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._closing = False
            self._task = asyncio.get_running_loop().create_task(self._supervise(), name=f"mcp-{self.cfg.name}")

    async def close(self) -> None:
        self._closing = True
        self._resume_evt.set()
        self._drop_evt.set()
        self._resolve_waiters(MCPUnavailable(f"MCP server '{self.cfg.name}' is shutting down"))
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=6)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception:
                pass
        self.status = "stopped"
        self._session = None
        self._closed = True

    def abandon(self) -> None:
        """Synchronous last resort for a teardown that could not be awaited.

        api/app.py bounds shutdown() with wait_for(..., timeout=8). The
        cancellation lands on the gather of close() coroutines — and the ones
        that had not yet run a single line never set _closing at all, so their
        supervisor tasks, and any stdio child their transport holds, outlived
        the manager that spawned them. Cancelling the supervisor is the
        strongest thing a caller can do without awaiting: the anyio scopes
        unwind on the loop and the child dies with its transport.
        """
        if self._closed:
            return
        self._closed = True
        self._closing = True
        self._resume_evt.set()
        self._drop_evt.set()
        self._resolve_waiters(MCPUnavailable(f"MCP server '{self.cfg.name}' was shut down"))
        if self._refresh_task is not None:
            self._refresh_task.cancel()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self.status = "stopped"
        self._session = None

    async def ensure_ready(self):
        """Return the live ClientSession, waking an idle/degraded server."""
        if not settings.mcp_enabled:
            raise MCPUnavailable("MCP is disabled (Settings → MCP Servers)")
        if self._closing or self.status in ("stopped", "disabled"):
            raise MCPUnavailable(f"MCP server '{self.cfg.name}' is {self.status}")
        if self.status == "ready" and self._session is not None:
            return self._session
        # A degraded server is already being retried on an exponential
        # backoff. Waking it on every agent call defeated that: against a
        # host that blackholes packets (paused container, dropping firewall)
        # each call paid the full connect timeout — 30-40s — and a
        # scout-curated turn with two such calls burned over a minute.
        # Inside the window, answer immediately with the known reason.
        if self.status == "degraded" and time.time() < self._degraded_until:
            raise MCPUnavailable(
                f"MCP server '{self.cfg.name}' is degraded; retrying shortly{': ' + self.error if self.error else ''}"
            )
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._ready_waiters.append(fut)
        self._resume_evt.set()
        try:
            await asyncio.wait_for(fut, timeout=settings.mcp_connect_timeout + 10)
        except asyncio.TimeoutError:
            raise MCPUnavailable(
                f"MCP server '{self.cfg.name}' did not become ready in time "
                f"(status {self.status}{': ' + self.error if self.error else ''})"
            ) from None
        if self._session is None:
            raise MCPUnavailable(f"MCP server '{self.cfg.name}' is {self.status}: {self.error}")
        return self._session

    async def call_tool(self, remote_name: str, arguments: dict | None, *, cancel_check=None):
        """One tool call. Transport failures trip an immediate reconnect;
        repeated protocol failures trip the breaker.

        `cancel_check` is the owning dispatch's stop flag, read here on the
        loop rather than on the tool thread that submitted this coroutine.
        ensure_ready() can park for the whole connect timeout waking an idle
        or degraded server; a stop that lands during that wait used to be
        paid out as a real remote call the moment readiness arrived. Both
        checks sit before the request is written, so raising here is a
        guarantee that nothing was sent — see MCPCallCancelled.
        """
        from mcp.shared.exceptions import MCPError

        if cancel_check is not None and cancel_check():
            raise MCPCallCancelled(f"MCP call '{remote_name}' on '{self.cfg.name}' was cancelled before it was sent")
        session = await self.ensure_ready()
        if cancel_check is not None and cancel_check():
            raise MCPCallCancelled(
                f"MCP call '{remote_name}' on '{self.cfg.name}' was cancelled while the server "
                "was becoming ready; nothing was sent"
            )
        self.last_used = time.time()
        self._inflight += 1
        try:
            result = await session.call_tool(
                remote_name,
                arguments or {},
                read_timeout_seconds=float(self.call_timeout),
                allow_input_required=True,
            )
        except asyncio.CancelledError:
            raise
        except MCPError as e:
            if session_lost(e):
                # The server rejected the request unprocessed. Reconnect now
                # instead of failing two more calls to trip the breaker.
                self._note_call_failure(transport=True)
                raise MCPUnavailable(
                    f"MCP server '{self.cfg.name}' ended the session ({describe_error(e)}); "
                    "reconnecting in the background, call the tool again"
                ) from e
            self._note_call_failure(transport=False)
            raise
        except Exception as e:
            # Anything below the protocol (closed stream, broken pipe, HTTP
            # error) — the held connection is suspect, drop and reconnect.
            self._note_call_failure(transport=True)
            raise MCPUnavailable(
                f"MCP server '{self.cfg.name}' connection failed mid-call "
                f"({describe_error(e)}); reconnecting in the background"
            ) from e
        finally:
            self._inflight -= 1
            self.last_used = time.time()
        self.consecutive_call_failures = 0
        return result

    def request_reconnect(self) -> None:
        self._drop_evt.set()
        self._resume_evt.set()

    def suspend(self) -> None:
        """Reap an idle stdio child; tools stay registered, next call resumes."""
        if self.status == "ready" and self.cfg.transport == "stdio" and self._inflight == 0 and not self._closing:
            self._suspend_requested = True
            # A refresh mid-flight would land on the dropping connection and
            # log a spurious connection-closed warning (observed live
            # 2026-09-01: idle reap + refresh sweep share the tick when both
            # intervals are 900s).
            if self._refresh_task is not None and not self._refresh_task.done():
                self._refresh_task.cancel()
            self._drop_evt.set()

    def schedule_refresh(self) -> None:
        """Debounced tools/list re-check (listChanged notification, periodic sweep)."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.get_running_loop().create_task(self._refresh_tools())

    def snapshot(self) -> dict:
        return {
            "name": self.cfg.name,
            "transport": self.cfg.transport,
            "target": self.cfg.command if self.cfg.transport == "stdio" else self.cfg.url,
            "enabled": self.cfg.enabled,
            "status": self.status,
            "error": self.error,
            "server_info": self.server_info,
            "tool_count": len(self.registered),
            "tools": sorted(self.registered),
            "safety": self.cfg.safety or settings.mcp_default_safety,
            "connected_at": self.connected_at,
            "last_used": self.last_used,
        }

    # --- internals ---

    def _resolve_waiters(self, exc: Exception | None = None) -> None:
        for fut in self._ready_waiters:
            if not fut.done():
                if exc is None:
                    fut.set_result(None)
                else:
                    fut.set_exception(exc)
        self._ready_waiters.clear()

    def _note_call_failure(self, *, transport: bool) -> None:
        self.consecutive_call_failures += 1
        if transport or self.consecutive_call_failures >= _CALL_FAILURE_BREAKER:
            self.request_reconnect()

    async def _wait_event(self, evt_name: str, timeout: float | None) -> None:
        evt: asyncio.Event = getattr(self, evt_name)
        try:
            await asyncio.wait_for(evt.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        setattr(self, evt_name, asyncio.Event())

    async def _supervise(self) -> None:
        backoff = _BACKOFF_INITIAL
        while not self._closing:
            self.status = "connecting"
            clean_drop = False
            try:
                async with AsyncExitStack() as stack:
                    # Bounded like initialize and tools/list below. The legacy
                    # SSE transport in particular waits for the server's
                    # `endpoint` event with the SDK's own 300s read timeout,
                    # so an endpoint that accepts the socket and then says
                    # nothing held the supervisor for five minutes per attempt
                    # while every caller timed out at 40s against a status
                    # that still read "connecting".
                    read, write = await asyncio.wait_for(
                        self._enter_transport(stack), timeout=settings.mcp_connect_timeout
                    )
                    from mcp import ClientSession
                    from mcp import types as mcp_types

                    session = await stack.enter_async_context(
                        ClientSession(
                            read,
                            write,
                            message_handler=self._on_message,
                            client_info=mcp_types.Implementation(name="pernix", version=APP_VERSION),
                        )
                    )
                    init = await asyncio.wait_for(session.initialize(), settings.mcp_connect_timeout)
                    srv = getattr(init, "server_info", None)
                    if srv is not None:
                        self.server_info = f"{getattr(srv, 'name', '?')} {getattr(srv, 'version', '')}".strip()
                    tools = await asyncio.wait_for(self._list_all_tools(session), settings.mcp_connect_timeout)
                    self._manager.register_server_tools(self, tools)
                    self._session = session
                    self.connected_at = time.time()
                    self.last_refresh = time.time()
                    self.error = ""
                    self._fail_cycles = 0
                    # The call-failure breaker counts toward a forced
                    # reconnect and was only ever reset by a SUCCESSFUL call.
                    # After one trip, every later MCPError — including an
                    # ordinary per-call read timeout — tripped it again and
                    # forced a full drop/initialize/list/re-register cycle.
                    self.consecutive_call_failures = 0
                    self._was_ready = True
                    self._alerted = False
                    backoff = _BACKOFF_INITIAL
                    self.status = "ready"
                    _resolve_alert(self.cfg.name)
                    # Consume any pending wake-up: a kick from ensure_ready
                    # during the connect is satisfied by being ready — left
                    # set, it would fall straight through the next idle wait
                    # and undo the first suspend.
                    self._resume_evt = asyncio.Event()
                    self._resolve_waiters()
                    logger.info(
                        "MCP server '%s' ready (%s): %d tools",
                        self.cfg.name,
                        self.server_info or self.cfg.transport,
                        len(self.registered),
                    )
                    # Hold the stack open, serving calls from other tasks,
                    # until a drop is requested (breaker, suspend, close).
                    await self._wait_event("_drop_evt", None)
                    clean_drop = True
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._record_incident(e)
            finally:
                self._session = None
            if self._closing:
                break
            if self._suspend_requested:
                self._suspend_requested = False
                self.status = "idle"
                logger.info("MCP server '%s' suspended (idle)", self.cfg.name)
                await self._wait_event("_resume_evt", None)
                continue
            if self._backoff_next_drop:
                # The server forgot a session right after it was made. An
                # immediate reconnect would only repeat that, so wait, and
                # wait longer each time it happens in a row.
                self._backoff_next_drop = False
                self._fast_loss_streak += 1
                wait = min(_BACKOFF_INITIAL * 2 ** (self._fast_loss_streak - 1), _BACKOFF_MAX)
                self.status = "degraded"
                self._degraded_until = time.time() + wait
                # request_reconnect set this; left set, the wait is skipped.
                self._resume_evt = asyncio.Event()
                await self._wait_event("_resume_evt", wait)
                continue
            if clean_drop:
                # Dropped on purpose (breaker/reload) — retry immediately once;
                # a failure on that attempt lands in the backoff branch below.
                continue
            self.status = "degraded"
            # Recorded so ensure_ready can fail fast inside the window
            # instead of kicking the supervisor awake on every agent call.
            self._degraded_until = time.time() + backoff
            await self._wait_event("_resume_evt", backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX)
        self.status = "stopped"

    async def _enter_transport(self, stack: AsyncExitStack):
        cfg = self.cfg
        if cfg.transport == "stdio":
            if not settings.mcp_stdio_enabled:
                raise MCPUnavailable("stdio MCP servers are disabled (Settings → MCP Servers → Allow stdio servers)")
            from mcp import StdioServerParameters
            from mcp.client.stdio import stdio_client

            # Child stderr goes to a per-server log, not the Pernix console.
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            errlog = open(LOG_DIR / f"mcp_{cfg.name}.stderr.log", "a", encoding="utf-8", errors="replace")
            stack.callback(errlog.close)
            params = StdioServerParameters(
                command=cfg.command,
                args=[expand_placeholders(a, server=cfg.name) for a in cfg.args],
                env=expand_mapping(cfg.env, server=cfg.name) or None,
                cwd=cfg.cwd or None,
            )
            return await stack.enter_async_context(stdio_client(params, errlog=errlog))

        url = expand_placeholders(cfg.url, server=cfg.name)
        headers = expand_mapping(cfg.headers, server=cfg.name) or None
        if cfg.transport == "http":
            from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

            client = await stack.enter_async_context(create_mcp_http_client(headers=headers))
            return await stack.enter_async_context(streamable_http_client(url, http_client=client))
        # Legacy HTTP+SSE (deprecated in-spec; kept because the SDK ships it).
        from mcp.client.sse import sse_client

        return await stack.enter_async_context(sse_client(url, headers=headers))

    async def _list_all_tools(self, session) -> list:
        from mcp import types as mcp_types

        tools: list = []
        cursor: str | None = None
        while True:
            params = mcp_types.PaginatedRequestParams(cursor=cursor) if cursor else None
            result = await session.list_tools(params=params)
            tools.extend(result.tools)
            cursor = getattr(result, "next_cursor", None)
            if not cursor or len(tools) >= _MAX_TOOLS_HARD:
                break
        return tools

    async def _refresh_tools(self) -> None:
        try:
            session = self._session
            if session is None or self.status != "ready":
                return
            tools = await asyncio.wait_for(self._list_all_tools(session), settings.mcp_connect_timeout)
            self._manager.register_server_tools(self, tools)
            self.last_refresh = time.time()
            self._fast_loss_streak = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # A refresh racing a suspend/close loses its connection by
            # design — that's noise, not a fault worth a warning.
            if self._suspend_requested or self._closing or self.status != "ready":
                logger.debug("MCP server '%s' tool refresh dropped (suspend/close): %s", self.cfg.name, e)
            else:
                # The refresh is the only request an unused server sees, so it
                # is also the only place a dead session shows up. Anything
                # else (a slow or erroring tools/list) keeps the connection.
                if session_lost(e):
                    # A hosted server that expires idle sessions does this on
                    # every refresh (box, 2026-12-08: a warning pair every 20
                    # minutes). The reconnect starts a new session and lists
                    # the tools again, which is the retried refresh. Only a
                    # session lost again soon after it was made is a fault:
                    # that one warns and waits out the backoff.
                    fresh = time.time() - self.connected_at < _SESSION_LOST_FAST_S
                    if fresh:
                        logger.warning(
                            "MCP server '%s' lost a new session (%s); reconnecting with backoff",
                            self.cfg.name,
                            describe_error(e),
                        )
                        self._backoff_next_drop = True
                    else:
                        self._fast_loss_streak = 0
                        logger.info(
                            "MCP server '%s' session expired (%s); starting a new one",
                            self.cfg.name,
                            describe_error(e),
                        )
                    self.request_reconnect()
                else:
                    logger.warning("MCP server '%s' tool refresh failed: %s", self.cfg.name, describe_error(e))

    async def _on_message(self, message) -> None:
        """SDK message handler: watch for tools/list_changed, ignore the rest."""
        try:
            from mcp import types as mcp_types

            root = getattr(message, "root", message)
            if isinstance(root, mcp_types.ToolListChangedNotification):
                logger.info("MCP server '%s' announced a tool list change", self.cfg.name)
                self.schedule_refresh()
        except Exception as e:
            logger.debug("MCP message handler error (%s): %s", self.cfg.name, e)

    def _record_incident(self, e: Exception) -> None:
        self.error = describe_error(e)
        self._fail_cycles += 1
        self.status = "degraded"
        self._resolve_waiters(MCPUnavailable(f"MCP server '{self.cfg.name}' failed to connect: {self.error}"))
        logger.warning("MCP server '%s' connection failed (cycle %d): %s", self.cfg.name, self._fail_cycles, self.error)
        if not self._alerted and (self._was_ready or self._fail_cycles >= _NEVER_READY_ALERT_CYCLES):
            self._alerted = True
            _notify(
                self.cfg.name,
                f"MCP server '{self.cfg.name}' unreachable",
                f"{self.error}\n\nIt will keep retrying with backoff. Fix the server or its config "
                f"(Explorer → MCP), or ask the agent to run mcp_reload_server('{self.cfg.name}').",
            )


def _normalize_input_schema(schema) -> dict:
    """Coerce a server-supplied JSON Schema into the shape the registry expects.

    `inputSchema` is whatever the remote server sent. A missing schema, a
    null `properties`, or a list where an object belongs all reached the
    tool index unchecked and raised there — taking every builtin tool's
    index entry with them.
    """
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    normalized.setdefault("type", "object")
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    if "required" in normalized and not isinstance(normalized["required"], list):
        normalized.pop("required")
    return normalized


class MCPManager:
    """Owns every configured connection. Lives on the main event loop."""

    def __init__(self):
        self.connections: dict[str, MCPConnection] = {}
        # One lock per server name. add/remove/toggle/reload all `await
        # close()` and then spawn: two callers interleaving at that await
        # (the UI saving while the agent runs mcp_reload_server) each closed
        # the same old connection and spawned a new one, and only the last
        # landed in self.connections — the other kept a live supervisor and
        # a child process nothing could reach.
        self._server_locks: dict[str, asyncio.Lock] = {}
        # Those locks serialize CRUD on ONE server and say nothing about the
        # global transitions. shutdown() published started=False, awaited the
        # closes, and only then cleared the dict — so a concurrent start()
        # (mcp_enabled toggled off and back on in Settings) saw a stopped
        # manager, spawned its replacements into that same dict, and had them
        # wiped out of it by the clear() that followed. The supervisors and
        # their stdio children stayed alive with nothing tracking them, while
        # the tool bridge told the model the server was "no longer
        # configured".
        #
        # Two mechanisms, deliberately not one lock:
        #   _lifecycle serializes start() against shutdown(). Neither waits on
        #     a per-server lock while holding it, so no CRUD call can deadlock
        #     against a global transition.
        #   _generation gives every connection an owner. A CRUD call captures
        #     the generation before it awaits a close() and passes it to
        #     _spawn; if a global transition ran in the meantime the spawn is
        #     refused outright, because the dict it would land in is one its
        #     generation no longer owns. That covers reload_server, which
        #     holds only its own per-server lock and would otherwise re-create
        #     the same orphan from the other direction.
        self._lifecycle = asyncio.Lock()
        self._generation = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self.started = False

    # --- lifecycle ---

    async def start(self) -> None:
        """Load configs and spawn supervisors. Never blocks on any server."""
        async with self._lifecycle:
            if self.started:
                # start() re-reads the file and spawns unconditionally, so a
                # second call replaced every tracked connection with a fresh
                # one and left the first generation's supervisors running with
                # nothing pointing at them — no concurrency required.
                logger.debug("MCP manager is already started; ignoring a duplicate start()")
                return
            self._loop = asyncio.get_running_loop()
            self._generation += 1
            gen = self._generation
            self.started = True
            # Nothing should be tracked here: shutdown() untracks everything
            # it owned, on the cancelled path too. If something is, it is a
            # connection from a previous generation, and spawning over it is
            # exactly the orphan this guard exists to prevent — retire it
            # first, synchronously, so start() still never blocks on a server.
            stragglers = [c for c in self.connections.values()]
            if stragglers:
                logger.warning(
                    "MCP manager start found %d connection(s) from a previous generation; retiring them: %s",
                    len(stragglers),
                    ", ".join(sorted(c.cfg.name for c in stragglers)),
                )
                for c in stragglers:
                    c.abandon()
                self.connections.clear()
            configs = load_server_configs()
            if len(configs) > settings.mcp_max_servers:
                keep = dict(sorted(configs.items())[: settings.mcp_max_servers])
                skipped = sorted(set(configs) - set(keep))
                logger.warning(
                    "mcp_servers.json has %d servers; cap is %d — skipping: %s",
                    len(configs),
                    settings.mcp_max_servers,
                    ", ".join(skipped),
                )
                configs = keep
            for cfg in configs.values():
                try:
                    self._spawn(cfg, generation=gen)
                except Exception as e:
                    # One unspawnable server must not abort the others, and it
                    # must not leave a half-tracked entry behind either —
                    # _spawn untracks anything it could not start.
                    logger.warning("MCP server '%s' could not be started: %s", cfg.name, describe_error(e))
            if configs:
                logger.info("MCP manager started: %d server(s) configured", len(self.connections))

    async def shutdown(self) -> None:
        """Close every connection (kills stdio children). Tools stay registered;
        their calls fail with a clear error until the next start().

        The connection objects are dropped: start() re-reads the file and
        spawns fresh ones, whose tools land on the same names (diffed by
        server in register_server_tools), so an mcp_enabled off→on cycle
        replaces the tools in place instead of duplicating them.
        """
        async with self._lifecycle:
            # Retire this generation BEFORE the first await. A CRUD call
            # parked in its own close() then finds its generation stale and
            # refuses to spawn a replacement into the dict this call is about
            # to empty.
            self._generation += 1
            self.started = False
            conns = list(self.connections.values())
            try:
                if conns:
                    await asyncio.gather(*(c.close() for c in conns), return_exceptions=True)
            finally:
                # Runs on the cancelled path too. api/app.py bounds this call
                # with wait_for(..., timeout=8), and that cancellation landed
                # on the gather — so the untracking below never happened and
                # the manager was left stopped with half-closed connections
                # still tracked, for the next start() to spawn straight over.
                # Force-close anything the gather did not finish, then drop
                # exactly what this generation owned (by identity, never by
                # clear()) so ownership is released only after teardown is
                # guaranteed.
                for c in conns:
                    c.abandon()
                    if self.connections.get(c.cfg.name) is c:
                        del self.connections[c.cfg.name]
            logger.info("MCP manager stopped")

    def _spawn(self, cfg: MCPServerConfig, *, generation: int | None = None) -> MCPConnection:
        """Track and start one connection under an explicit generation.

        Callers that awaited anything first — add/reload both close the old
        connection before spawning — must pass the generation they captured
        before that await. If a global transition ran in between, this spawn
        is refused rather than leaving a live supervisor in a dict its owner
        has already emptied. There is no await between the check and the
        insert, so on a single-threaded loop the pair is atomic.
        """
        gen = self._generation if generation is None else generation
        if gen != self._generation:
            raise MCPUnavailable(
                f"the MCP manager was stopped or restarted while server '{cfg.name}' was being started; "
                "nothing was spawned — re-apply the change once it is running again"
            )
        conn = MCPConnection(cfg, self)
        conn.generation = gen
        self.connections[cfg.name] = conn
        if cfg.enabled:
            try:
                conn.start()
            except Exception:
                # Never leave a tracked connection with no supervisor behind it.
                if self.connections.get(cfg.name) is conn:
                    del self.connections[cfg.name]
                raise
        return conn

    def _check_generation(self, gen: int, name: str) -> None:
        """Bail out of a CRUD call whose generation was retired mid-await.

        Without this, the persist that follows would write the connections
        dict a shutdown has just emptied — turning a concurrent disable into
        an erased mcp_servers.json.
        """
        if gen != self._generation:
            raise MCPUnavailable(
                f"the MCP manager was stopped or restarted while server '{name}' was being updated; "
                "the change was not applied — re-apply it once it is running again"
            )

    # --- server CRUD (call on the event loop) ---

    def _lock_for(self, name: str) -> asyncio.Lock:
        lock = self._server_locks.get(name)
        if lock is None:
            lock = self._server_locks[name] = asyncio.Lock()
        return lock

    async def add_server(self, cfg: MCPServerConfig) -> MCPConnection:
        """Add or replace a server: persist config, (re)spawn, wait for ready.

        The config is saved even when the first connect fails — the entry is
        visible/editable in the MCP tab either way — but the raised error
        tells the caller exactly what went wrong.
        """
        async with self._lock_for(cfg.name):
            gen = self._generation
            existing = self.connections.get(cfg.name)
            if existing is None and len(self.connections) >= settings.mcp_max_servers:
                raise ValueError(
                    f"Server cap reached ({settings.mcp_max_servers}); remove one or raise mcp_max_servers"
                )
            if existing is not None:
                # Same shape as reload_server: the old connection's tools go with
                # it. Leaving them registered while the new connection registered
                # its own set duplicated every tool under a hash suffix (observed
                # 2026-09-01 on every UI "Save changes").
                await existing.close()
                self._unregister_tools(existing)
            self._check_generation(gen, cfg.name)
            self._persist()  # snapshot current set first so a crash keeps the file coherent
            conn = self._spawn(cfg, generation=gen)
            self._persist()
            if cfg.enabled:
                await conn.ensure_ready()
            return conn

    async def remove_server(self, name: str) -> bool:
        async with self._lock_for(name):
            gen = self._generation
            conn = self.connections.pop(name, None)
            if conn is None:
                return False
            await conn.close()
            self._unregister_tools(conn)
            self._check_generation(gen, name)
            self._persist()
            return True

    async def toggle_server(self, name: str, enabled: bool) -> MCPConnection:
        async with self._lock_for(name):
            conn = self.connections.get(name)
            if conn is None:
                raise KeyError(f"No MCP server named '{name}'")
            conn.cfg.enabled = enabled
            self._persist()
            if enabled:
                # Already running: leave it alone. Overwriting the status of a
                # live connection with "connecting" wedged it — start() is a
                # no-op while the task is alive, so nothing ever set it back, and
                # every call then waited the full connect timeout and failed.
                if conn._task is not None and not conn._task.done():
                    return conn
                conn.status = "connecting"
                conn.start()
            else:
                await conn.close()
                self._unregister_tools(conn)
                conn.status = "disabled"
            return conn

    async def reload_server(self, name: str) -> MCPConnection:
        """Full reconnect: re-reads this server's entry from disk (picking up
        hand edits), drops the connection, and waits for ready."""
        async with self._lock_for(name):
            gen = self._generation
            conn = self.connections.get(name)
            if conn is None:
                raise KeyError(f"No MCP server named '{name}'")
            disk = load_server_configs().get(name)
            if disk is not None:
                conn.cfg = disk
            if not conn.cfg.enabled:
                raise ValueError(f"MCP server '{name}' is disabled — enable it first")
            await conn.close()
            self._unregister_tools(conn)
            # The other door onto the same orphan: this call holds only its
            # own server's lock, so a shutdown can have cleared the whole dict
            # while it sat in close() above. Spawning under the captured
            # generation makes _spawn refuse rather than leave a live
            # supervisor nothing tracks.
            fresh = self._spawn(conn.cfg, generation=gen)
            await fresh.ensure_ready()
            return fresh

    def _persist(self) -> None:
        save_server_configs({name: c.cfg for name, c in self.connections.items()})

    # --- maintenance hooks (sync, called from the tick on the loop) ---

    def reap_idle(self) -> None:
        if settings.mcp_idle_seconds <= 0:
            return
        now = time.time()
        for conn in self.connections.values():
            anchor = max(conn.last_used, conn.connected_at)
            if conn.status == "ready" and anchor and now - anchor > settings.mcp_idle_seconds:
                conn.suspend()

    def refresh_due(self) -> None:
        if settings.mcp_refresh_interval_s <= 0:
            return
        now = time.time()
        idle_cut = settings.mcp_idle_seconds
        for conn in self.connections.values():
            if conn.status != "ready" or conn._suspend_requested:
                continue
            # Skip a stdio server already inside the idle-suspend horizon:
            # with the default intervals (both 900s) the same tick would
            # otherwise schedule a refresh AND suspend the connection under
            # it. It re-lists on resume anyway.
            if idle_cut > 0 and conn.cfg.transport == "stdio":
                anchor = max(conn.last_used, conn.connected_at)
                if anchor and now - anchor > idle_cut - 90:
                    continue
            if now - conn.last_refresh > settings.mcp_refresh_interval_s:
                conn.schedule_refresh()

    def status_snapshot(self) -> list[dict]:
        return [c.snapshot() for _, c in sorted(self.connections.items())]

    # --- tool registration ---

    def register_server_tools(self, conn: MCPConnection, mcp_tools: list) -> None:
        """Register/refresh a server's tools in the ToolRegistry (diff-aware)."""
        from core.extensions.mcp.bridge import build_description, make_tool_fn
        from core.tools.registry import get_registry

        registry = get_registry()
        cfg = conn.cfg
        if cfg.tool_allowlist is not None:
            allowed = set(cfg.tool_allowlist)
            mcp_tools = [t for t in mcp_tools if t.name in allowed]
        mcp_tools = sorted(mcp_tools, key=lambda t: t.name)
        cap = max(1, settings.mcp_max_tools_per_server)
        if len(mcp_tools) > cap:
            logger.warning(
                "MCP server '%s' exposes %d tools; cap is %d — skipping %d (raise "
                "mcp_max_tools_per_server or set a tool_allowlist)",
                cfg.name,
                len(mcp_tools),
                cap,
                len(mcp_tools) - cap,
            )
            mcp_tools = mcp_tools[:cap]

        # Diff by SERVER, not by connection object: a fresh connection (edit,
        # reload, mcp_enabled off→on) must reclaim the names its predecessor
        # registered rather than treat them as taken and mint suffixed
        # duplicates — and whatever it does not re-register is stale.
        category = f"mcp:{cfg.name}"
        all_names = {t.name for t in registry.all_tools()}
        mine = {t.name for t in registry.all_tools() if t.source == "mcp" and t.category == category}
        taken = all_names - mine
        new_map: dict[str, str] = {}
        for tool in mcp_tools:
            pname = pernix_tool_name(cfg.name, tool.name, taken)
            taken.add(pname)
            new_map[pname] = tool.name
            annotations = getattr(tool, "annotations", None)
            parameters = _normalize_input_schema(tool.input_schema)
            registry.register(
                name=pname,
                func=make_tool_fn(self, cfg.name, tool.name, parameters),
                description=build_description(cfg.name, tool, parameters),
                parameters=parameters,
                category=f"mcp:{cfg.name}",
                tags=[cfg.name, "mcp"],
                # Registered ceiling sits above the bridge's own timeout so
                # the executor's wait_for is the last resort, not a race.
                timeout=lambda conn=conn: conn.call_timeout + 15,
                parallel_safe=True,
                source="mcp",
                safety_level=self._resolve_safety(cfg, annotations),
                # idempotent_hint=False opts out of cross-round dedup; the
                # default (True) keeps dedup, which also guards against
                # accidental double-posts to external services.
                idempotent=getattr(annotations, "idempotent_hint", None) is not False,
            )
        removed = (mine | set(conn.registered)) - set(new_map)
        for name in removed:
            registry.unregister(name)
        conn.registered = new_map
        registry.rebuild_index()
        if removed:
            logger.info("MCP server '%s': %d tool(s) removed on refresh: %s", cfg.name, len(removed), sorted(removed))

    @staticmethod
    def _resolve_safety(cfg: MCPServerConfig, annotations) -> str:
        """Config/default pick the level; server annotations may only tighten
        (they're server-controlled, i.e. untrusted). The user's per-tool
        override in tools.json is applied on top by registry.register()."""
        level = cfg.safety or settings.mcp_default_safety
        if level not in ("safe", "caution", "dangerous"):
            level = "caution"
        if annotations is not None and getattr(annotations, "destructive_hint", None) is True:
            level = "dangerous"
        return level

    def _unregister_tools(self, conn: MCPConnection) -> None:
        if not conn.registered:
            return
        from core.tools.registry import get_registry

        registry = get_registry()
        for name in conn.registered:
            registry.unregister(name)
        conn.registered = {}
        registry.rebuild_index()


async def probe_server(cfg: MCPServerConfig) -> dict:
    """Dry-run connect: open transport, initialize, list tools, tear down.

    Registers nothing and touches no persisted state — the REST test
    endpoint and UI "Test" button use it before a config is saved.
    """
    conn = MCPConnection(cfg, manager=None)  # type: ignore[arg-type]  # only _enter_transport is used
    async with AsyncExitStack() as stack:
        read, write = await conn._enter_transport(stack)
        from mcp import ClientSession
        from mcp import types as mcp_types

        session = await stack.enter_async_context(
            ClientSession(
                read,
                write,
                client_info=mcp_types.Implementation(name="pernix", version=APP_VERSION),
            )
        )
        init = await asyncio.wait_for(session.initialize(), settings.mcp_connect_timeout)
        tools = await asyncio.wait_for(conn._list_all_tools(session), settings.mcp_connect_timeout)
        srv = getattr(init, "server_info", None)
        return {
            "ok": True,
            "server_info": (f"{getattr(srv, 'name', '?')} {getattr(srv, 'version', '')}".strip() if srv else ""),
            "tools": sorted(t.name for t in tools),
        }


# ---------------------------------------------------------------------------
# Module singleton
# ---------------------------------------------------------------------------

_manager: MCPManager | None = None


def get_mcp_manager() -> MCPManager:
    global _manager
    if _manager is None:
        _manager = MCPManager()
    return _manager


def get_mcp_manager_if_started() -> MCPManager | None:
    return _manager if _manager is not None and _manager.started else None
