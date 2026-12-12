"""Pernix — FastAPI application with lifecycle management."""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from config import APP_VERSION, settings
from db.database import init_db

logger = logging.getLogger("pernix.api")


def end_all_streams() -> None:
    """Tell every open SSE stream to finish, now.

    The lifespan shutdown does this first. run.py also calls it the moment a
    stop signal arrives: Granian waits for open requests before it runs the
    lifespan shutdown and cancels whatever is still open after the grace, so
    streams left open would hold every stop for the full grace and then skip
    the shutdown below — no turn drain, no browser or MCP close. Idempotent.
    """
    # 1. Signal all SSE generators to exit cleanly
    from api.streaming import signal_shutdown

    signal_shutdown()

    # 2. Wake up all SSE subscriber queues so they notice the shutdown flag
    from sessions.manager import get_manager as _get_mgr

    _mgr = _get_mgr()
    for sid in _mgr.active_session_ids():
        s = _mgr.get(sid)
        if s:
            for q in list(s.subscribers):
                try:
                    q.put_nowait({"type": "_shutdown"})
                except Exception:
                    pass
    for q in list(_mgr._global_subscribers):
        try:
            q.put_nowait({"type": "_shutdown"})
        except Exception:
            pass
    from core.events import get_event_bus as _get_bus

    for q in list(_get_bus()._subscribers):
        try:
            q.put_nowait({"type": "_shutdown"})
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle."""
    # Startup — configure logging with console + rotating file.
    # Skip if run.py already configured the root logger (the normal path);
    # this branch covers test imports and other entry points that load the
    # app without going through run.py.
    from core.logging_setup import setup_logging

    setup_logging()
    logger.info("Pernix starting on %s:%d", settings.host, settings.port)

    from core import loop_watchdog

    app.state.loop_watchdog_stop = loop_watchdog.start()

    # 0. Capture the main event loop so tool threads can marshal event
    # delivery back onto it (core.events.run_on_loop).
    from core.events import set_main_loop

    set_main_loop()

    # 1. Database
    init_db()

    # 1.1 Files that removed features left in the data folder. The disk half
    # of the migrations above: every start, idempotent, never fatal.
    try:
        from core.upgrade_cleanup import remove_leftovers

        await asyncio.to_thread(remove_leftovers)
    except Exception as e:
        logger.warning("Upgrade cleanup failed: %s", e)
    # Job rows and log folders that deleted sessions left. Before the tools
    # load, so no job is being started while the folders are read.
    try:
        from core.upgrade_cleanup import remove_orphan_jobs

        await asyncio.to_thread(remove_orphan_jobs)
    except Exception as e:
        logger.warning("Orphan job cleanup failed: %s", e)

    # 2. Tool registry + extensions
    from core.extensions import load_extensions
    from core.tools.builtin import load_builtin_tools
    from core.tools.registry import get_registry

    registry = get_registry()
    load_builtin_tools(registry)
    builtin_count = len(registry.all_tools())
    extensions = load_extensions(registry)
    registry.load_config()
    registry.rebuild_index()
    logger.info(
        "Tools loaded: %d registered (%d builtin + %d from %d extensions)",
        len(registry.all_tools()),
        builtin_count,
        len(registry.all_tools()) - builtin_count,
        len(extensions),
    )

    # 2.6 Skill registry — scan data/skills/ for SKILL.md packages
    from pathlib import Path

    from core.skills.registry import get_skill_registry

    skills_dir = Path(settings.skills_dir)
    skills_dir.mkdir(parents=True, exist_ok=True)
    skill_reg = get_skill_registry()
    skill_count = skill_reg.scan(skills_dir)
    logger.info("Skills loaded: %d skills scanned from %s", skill_count, skills_dir)

    # 2.7 MCP manager — connects the servers in data/mcp_servers.json in the
    # background and registers their tools as each comes ready. start()
    # only spawns supervisor tasks; a slow or dead server never blocks boot.
    if settings.mcp_enabled:
        try:
            from core.extensions.mcp.manager import get_mcp_manager

            await get_mcp_manager().start()
        except Exception as e:
            logger.warning("MCP manager start failed (continuing): %s", e)

    # 2.8 Orphan rlm_runs sweep — same reasoning: the RLM engine is synchronous
    # and its child self-reaps with the server, so a 'running' row across a
    # restart is dead. Retention later purges the dir + row.
    try:
        from db import models as _db_models

        rlm_orphans = _db_models.fail_orphaned_rlm_runs()
        if rlm_orphans:
            logger.warning("Marked %d orphaned rlm_runs at startup", rlm_orphans)
    except Exception as e:
        logger.warning("RLM orphan sweep failed: %s", e)

    # 2.9 Incognito sweep — finish any delete a crash interrupted, and remove
    # any incognito folder whose session rows are already gone. Before the
    # sessions are reconciled, so a half-deleted one is never brought back.
    try:
        from core import incognito as _incognito

        await asyncio.to_thread(_incognito.sweep_at_startup)
    except Exception as e:
        logger.error("Incognito startup sweep failed: %s", type(e).__name__)

    # 2.4 Token estimator — built lazily on the first compile, which put a
    # cold tiktoken load (a 1.7MB CDN download when the cache is empty) on
    # the first turn after every deploy. Warm it here instead, off the
    # request path and off the event loop. Not awaited: nothing before the
    # first compile needs it, and a slow CDN must not hold up startup.
    async def _warm_token_estimator() -> None:
        try:
            from core.context.tokens import get_estimator

            await asyncio.to_thread(get_estimator)
        except Exception as e:
            logger.debug("Token estimator warm-up failed (falls back on first use): %s", e)

    # Held on app.state: a bare create_task keeps no strong reference, so
    # the loop is free to garbage-collect it mid-await. The codebase forbids
    # the pattern everywhere else (SessionManager._spawn_detached).
    app.state.warm_estimator_task = asyncio.create_task(_warm_token_estimator())

    # 2.4b Memory store — also lazy, and its first caller runs the startup
    # health check, which on drift is a full reindex (66 s at ~15k entries).
    # On 2026-11-03 that first caller was a user's first scout after a deploy:
    # 75 s to plan. Warmed here, later callers get the store at once and read
    # the previous index (WAL, one rebuild transaction) while it runs.
    async def _warm_memory_store() -> None:
        try:
            from core.memory.store import get_memory_store

            await asyncio.to_thread(get_memory_store)
        except Exception as e:
            logger.debug("Memory store warm-up failed (falls back on first use): %s", e)

    app.state.warm_memory_task = asyncio.create_task(_warm_memory_store())

    # 2.5 Model registry — populate from provider APIs
    from core.llm.client import get_llm_client

    llm_client = get_llm_client()
    try:
        await llm_client.populate_registry()
    except Exception as e:
        logger.warning("Failed to populate model registry at startup: %s", e)

    # 3. Session manager + agent runner
    from core.agent import run_agent
    from sessions.manager import get_manager

    manager = get_manager()
    manager.set_agent_runner(run_agent)

    # 3.1 Reconcile sessions left in AWAITING_WORKERS by the previous run.
    # Workers may have completed while the server was down; without this
    # sweep, parents would silently wait until the reaper's backstop fires.
    try:
        resumed = await manager.reconcile_awaiting_workers()
        if resumed:
            logger.info("Reconciled %d AWAITING_WORKERS session(s) at startup", resumed)
    except Exception as e:
        logger.warning("AWAITING_WORKERS reconcile failed (continuing): %s", e)

    # 3.2 Reconcile sessions left in PROCESSING by the previous run.
    # Any session still in PROCESSING at startup has a dead agent task
    # (server restarted mid-turn). Reset them to IDLE_READY immediately
    # rather than waiting up to 5 minutes for the reaper to fire.
    try:
        reset = await manager.reconcile_processing_sessions()
        if reset:
            logger.info("Reconciled %d stuck PROCESSING session(s) at startup", reset)
    except Exception as e:
        logger.warning("PROCESSING reconcile failed (continuing): %s", e)

    # 3.3 Reconcile sessions left in any other non-terminal state (scouting,
    # compacting, cancelling, finalizing, pause). No asyncio task survives a
    # restart, so these are always phantom turns — without the sweep a new
    # prompt queues behind them for 5-15 minutes until the reaper fires.
    try:
        reset = await manager.reconcile_interrupted_sessions()
        if reset:
            logger.info("Reconciled %d interrupted session(s) at startup", reset)
    except Exception as e:
        logger.warning("Interrupted-session reconcile failed (continuing): %s", e)

    # 3.4 Recover goal continuations a dead process left mid-flight. The three
    # sweeps above reset interrupted turns to readiness; none of them looks at
    # work that was authorized but never ran. A goal continuation is debited
    # durably and used to be dispatched from an in-memory deque, so a crash
    # between the two spent the allowance on nothing — and the only orphan
    # sweeps in the codebase run at turn finalization or inside prompt(), i.e.
    # never without a human. Must follow the reconciles: a recovered
    # continuation dispatches into a session those have just made ready.
    try:
        recovered = await manager.recover_goal_continuations()
        if recovered:
            logger.warning("Recovered %d goal continuation(s) at startup", recovered)
    except Exception as e:
        logger.warning("Continuation recovery failed (continuing): %s", e)

    # 1.5 VAPID key generation (idempotent — skipped if keys already present)
    if not settings.vapid_private_key or not settings.vapid_public_key:
        try:
            from core.push import generate_vapid_keys

            generate_vapid_keys()
            logger.info("VAPID keys generated and saved")
        except Exception as e:
            logger.warning("VAPID key generation failed (pywebpush installed?): %s", e)

    # 3.5 Notification dispatcher (headless question alerts, webhooks)
    from core.notify import get_dispatcher

    notifier = get_dispatcher()
    notifier.start()

    # 3.9 Cron uncertain-run sweep — must run BEFORE the scheduler starts so
    # no job fires into a half-reconciled table. Claimed/running rows left by
    # a dead process are marked 'uncertain' and never replayed; the user gets
    # a notification listing what may or may not have fired. Adaptation plan 1c.
    try:
        from core.extensions.scheduling import reconcile_cron_runs

        reconcile_cron_runs()
    except Exception as e:
        logger.warning("Cron run reconcile failed (continuing): %s", e)

    # 3.95 Orphan goal sweep (plan 3b): goals whose session row is gone can
    # never complete — delete them. Live sessions' goals stay active
    # across restarts by design.
    try:
        from db import models as _db_models

        orphan_goals = _db_models.reconcile_orphan_goals()
        if orphan_goals:
            logger.warning("Removed %d orphaned goal(s) at startup", orphan_goals)
    except Exception as e:
        logger.warning("Goal reconcile failed (continuing): %s", e)

    # 4. Scheduler (must init on main event loop before worker threads call it)
    try:
        from core.extensions.scheduling import init_scheduler

        init_scheduler()
    except Exception as e:
        logger.warning("Scheduler init failed: %s", e)
    # One-shot reminders: their own scheduler; overdue ones fire late.
    try:
        from core.extensions.scheduling.reminders import init_reminders

        init_reminders()
    except Exception as e:
        logger.warning("Reminder init failed: %s", e)

    # 4b. Deploy detection: the boot stamp the turn ledger reads. APP_VERSION
    # plus the git sha when one is obtainable (the baked image usually has no
    # .git — the version string alone still catches releases). Never allowed
    # to fail the boot.
    try:
        from db import models as _db

        _sha = ""
        try:
            import subprocess

            _sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except Exception:
            pass
        if not _sha:
            # No .git in the image (the deployment norm — code is baked via
            # COPY and .dockerignore drops the repo). Version alone missed
            # every same-version rebuild between releases. Fall back to a content
            # hash over the shipped code: it changes exactly when the code
            # does — hand-patched containers included — and is deterministic
            # across restarts of the same image.
            _sha = _compute_code_hash()
        _stamp = f"{APP_VERSION}+{_sha}" if _sha else APP_VERSION
        _seen = _db.get_snooze_state("app_version_seen")
        # Boot markers for the turn-boundary ledger: a session whose last
        # turn predates this boot gets one line saying the platform
        # restarted — or was UPDATED, when the stamp changed. Exhibit A of
        # the agent-ergonomics plan: the agent asked for a feature that had
        # deployed 12 days earlier, because no channel carried "the platform
        # changed" to the platform's operator.
        from datetime import datetime as _dt
        from datetime import timezone as _tz

        _db.set_snooze_state("app_last_boot_at", _dt.now(_tz.utc).isoformat())
        _db.set_snooze_state("app_last_boot_was_deploy", "1" if (_seen and _seen != _stamp) else "0")
        if _seen != _stamp:
            _db.set_snooze_state("app_version_seen", _stamp)
    except Exception as e:
        logger.warning("Deploy detection failed (continuing): %s", e)

    # 4c. SYSTEM-MAP: the agent's machine-generated map of its own machinery
    # (schema, routes, blocks, stores). Regenerated every boot so it can't
    # drift; referenced from [SERVER CONTEXT]. Never allowed to fail the boot.
    try:
        from core.context.system_map import write_system_map

        await asyncio.to_thread(write_system_map, app)
    except Exception as e:
        logger.warning("SYSTEM-MAP generation failed (continuing): %s", e)

    # 5. Maintenance heartbeat
    from maintenance import get_maintenance

    maint = get_maintenance()
    maint.start()

    # 5b. Dream journal listener — narrates snooze cycles into the journal
    # session. Idles (no writes) unless dream_enabled; cancelled at shutdown.
    from core.dream.journal import run_journal_listener

    app.state.dream_journal_task = asyncio.create_task(run_journal_listener())

    # 6. Initialize SSE shutdown event on the main event loop
    from api.streaming import get_shutdown_event

    get_shutdown_event()

    logger.info("Pernix ready")
    yield

    # Shutdown — signal SSE streams first, then clean up
    logger.info("Pernix shutting down")

    # 1-2. End every open SSE stream (see end_all_streams).
    end_all_streams()

    from sessions.manager import get_manager as _get_mgr

    _mgr = _get_mgr()

    # 3. Close admission, stop the producers, then drain.
    #
    # Admission closes FIRST. Cancelling a parent cascades to its workers,
    # whose completion callbacks resume the parent and dispatch its pending
    # queue — starting a fresh turn against an LLM client that is about to
    # close, and leaving a half-written SCOUTING row for the next boot to
    # report as an interrupted session. The flag used to guard only those two
    # recovery paths: prompt() itself never read it, so a cron fire or a
    # heartbeat landing after the snapshot below created a fresh agent task
    # that nothing here would ever cancel. It is a gate in prompt() now, which
    # is also the only place that covers the orchestration tool threads —
    # they reach the loop with run_coroutine_threadsafe and shutdown never
    # cancels them.
    _mgr.close_admission()

    # Stop the scheduling producer BEFORE collecting tasks, not last. APScheduler
    # kept firing cron jobs straight through the drain.
    try:
        from core.extensions.scheduling import _get_scheduler

        sched = _get_scheduler()
        if sched and hasattr(sched, "running") and sched.running:
            sched.shutdown(wait=False)
            logger.info("Scheduler shut down")
    except Exception:
        pass

    # Drain rather than snapshot: a dispatch that was already past the gate and
    # mid-persist when admission closed still creates its task, and session.task
    # only ever points at the newest turn. drain_turns re-collects until nothing
    # is left, bounded so a wedged task cannot hold up the shutdown.
    try:
        cancelled_count = await _mgr.drain_turns(timeout=5.0)
        if cancelled_count:
            logger.info("Drained %d agent task(s)", cancelled_count)
    except Exception:
        logger.exception("Agent task drain failed")
    # Brief pause to let SSE generators finish their current iteration
    await asyncio.sleep(0.5)

    try:
        await maint.stop()
    except Exception:
        pass
    try:
        await notifier.stop()
    except Exception:
        pass
    try:
        from core.extensions.web import _close_browser, _kill_driver

        # Async _close_browser runs directly on this loop — no to_thread bridge.
        await asyncio.wait_for(_close_browser(), timeout=3)
    except asyncio.TimeoutError:
        logger.warning("Browser close timed out, forcing driver kill")
        _kill_driver()
    except Exception:
        _kill_driver()
    try:
        # Kills stdio MCP children and closes HTTP transports. Bounded: a
        # wedged server must not hold the whole shutdown hostage.
        from core.extensions.mcp.manager import get_mcp_manager_if_started

        _mcp = get_mcp_manager_if_started()
        if _mcp is not None:
            await asyncio.wait_for(_mcp.shutdown(), timeout=8)
    except Exception as e:
        # shutdown() force-closes and untracks whatever the timeout cut short,
        # but a teardown that had to be abandoned is worth one line in the log.
        logger.warning("MCP shutdown did not finish cleanly (%s); its connections were force-closed", e)
    try:
        from core.llm.client import get_llm_client

        await get_llm_client().close()
    except Exception:
        pass
    try:
        task = getattr(app.state, "dream_journal_task", None)
        if task is not None:
            task.cancel()
    except Exception:
        pass
    logger.info("Shutdown complete")


app = FastAPI(title="Pernix", version=APP_VERSION, lifespan=lifespan)

# CORS middleware — adjust for network vs localhost mode.
# This is configured once at startup. Runtime changes to network_enabled require
# a server restart (network_enabled is in _RESTART_FIELDS in api/routers/health.py),
# and the Settings UI shows a restart button when restart_required is returned by
# POST /api/settings. No dynamic CORS reconfiguration is needed.
from fastapi.middleware.cors import CORSMiddleware

if settings.network_enabled:
    if settings.cors_origins:
        _cors_origins = settings.cors_origins
        _cors_credentials = True
    else:
        # Network mode without explicit origins: allow any origin.
        # Browser spec forbids Access-Control-Allow-Origin: * with credentials.
        _cors_origins = ["*"]
        _cors_credentials = False
else:
    _default_origins = [
        f"http://localhost:{settings.port}",
        f"http://127.0.0.1:{settings.port}",
    ]
    _cors_origins = settings.cors_origins if settings.cors_origins else _default_origins
    _cors_credentials = True

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Last-Event-ID", "Cache-Control"],
)

# Auth middleware — require Bearer token for non-public paths in network mode.
# Uses pure ASGI (not BaseHTTPMiddleware) to avoid task-group wrapping on SSE
# streaming responses, which caused CancelledError tracebacks during shutdown.
import json as _json
import secrets
from urllib.parse import parse_qs as _parse_qs

from starlette.types import ASGIApp, Receive, Scope, Send

# /wsview/ carries its own signed grant (api/routers/workspace.py).
_PUBLIC_PREFIXES = ("/static/", "/favicon.ico", "/wsview/")
_PUBLIC_EXACT = {"/", "/api/health", "/sw.js"}


def _extract_token(scope: Scope) -> str | None:
    """Extract auth token from Bearer header, pernix_auth cookie, or ?token= query param."""
    headers = scope.get("headers", [])

    for name, value in headers:
        if name == b"authorization":
            decoded = value.decode("latin-1")
            if decoded.startswith("Bearer "):
                return decoded[7:]
            break

    for name, value in headers:
        if name == b"cookie":
            for pair in value.decode("latin-1").split(";"):
                pair = pair.strip()
                if "=" not in pair:
                    continue
                key, _, val = pair.partition("=")
                if key.strip() == "pernix_auth":
                    return val.strip()
            break

    query_string = scope.get("query_string", b"")
    if query_string:
        params = _parse_qs(query_string.decode("latin-1"))
        token_list = params.get("token")
        if token_list:
            return token_list[0]

    return None


# DNS rebinding. A page on a hostile domain can point its own name at
# 127.0.0.1; the browser then treats this server as that page's own origin and
# lets its scripts read every response. The tell is the Host header, which
# still carries the hostile name. A literal IP address or `localhost` cannot be
# rebound, and a name the operator listed in cors_origins is one they chose, so
# only those are trusted. Under HTTP/2 the ASGI server hands :authority over
# as an ordinary `host` header, so this one check covers both protocols.
# Tests add the placeholder host their HTTP client sends to this set.
_EXTRA_TRUSTED_HOSTS: set[str] = set()


def _host_name(scope: Scope) -> str | None:
    """Host part of the Host header: port stripped, lower-cased, no trailing
    dot. None when the header is missing or cannot be read."""
    raw = None
    for name, value in scope.get("headers", []):
        if name == b"host":
            raw = value.decode("latin-1").strip()
            break
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return None
        host = raw[1:end]
    elif raw.count(":") > 1:
        # Bare IPv6 with no brackets. Not valid in a Host header, but there
        # is no port to strip, and the IP check below decides.
        host = raw
    else:
        host = raw.partition(":")[0]
    host = host.lower().rstrip(".")
    return host or None


def _is_ip_literal(host: str) -> bool:
    import ipaddress

    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _cors_hosts() -> set[str]:
    from urllib.parse import urlsplit

    hosts = set()
    for origin in settings.cors_origins or []:
        origin = str(origin).strip()
        if not origin or origin == "*":
            continue
        # An origin is "scheme://host[:port]"; a bare host name is accepted
        # too, since that is an easy thing to type into settings.
        parsed = urlsplit(origin if "://" in origin else f"//{origin}")
        if parsed.hostname:
            hosts.add(parsed.hostname.lower().rstrip("."))
    return hosts


def _host_is_trusted(scope: Scope) -> bool:
    host = _host_name(scope)
    if host is None:
        return False
    if host == "localhost" or host in _EXTRA_TRUSTED_HOSTS or _is_ip_literal(host):
        return True
    return host in _cors_hosts()


async def _send_403_host(send: Send, scope: Scope) -> None:
    """Refuse a request whose Host is a name this server was not told about."""
    host = _host_name(scope) or "(missing)"
    body = _json.dumps(
        {
            "detail": f"Host '{host}' is not allowed. Add its origin to cors_origins in settings to allow it.",
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _send_401(send: Send) -> None:
    """Send a 401 Unauthorized JSON response via raw ASGI."""
    body = _json.dumps({"detail": "Unauthorized"}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


def _is_page_navigation(scope: Scope) -> bool:
    """A browser loading a page into a tab, as opposed to a script's fetch.

    Sec-Fetch-Mode is the reliable signal and every current browser sends it:
    `navigate` for a page load, `cors`/`same-origin`/`no-cors` for a fetch or
    a subresource. Only when it is missing does an Accept that asks for HTML
    stand in for it."""
    if scope.get("method") not in ("GET", "HEAD"):
        return False
    mode = accept = None
    for name, value in scope.get("headers", []):
        if name == b"sec-fetch-mode":
            mode = value.decode("latin-1").strip().lower()
        elif name == b"accept":
            accept = value.decode("latin-1").lower()
    if mode is not None:
        return mode == "navigate"
    return bool(accept and "text/html" in accept)


async def _send_login_redirect(send: Send, scope: Scope) -> None:
    """Send a logged-out page load of a workspace file to the login screen.

    The file's own path (and an incognito session_id, nothing else: never a
    token) rides along as `?open=`, so the app can open it once the user has
    signed in. A raw JSON 401 in a browser tab is a dead end."""
    from urllib.parse import quote, urlencode

    raw = scope.get("raw_path")
    path = raw.decode("latin-1") if raw else quote(scope.get("path", ""))
    query = _parse_qs(scope.get("query_string", b"").decode("latin-1"))
    sid = (query.get("session_id") or [""])[0]
    if sid:
        path += "?" + urlencode({"session_id": sid})
    location = "/?open=" + quote(path, safe="")
    await send(
        {
            "type": "http.response.start",
            "status": 302,
            "headers": [
                (b"location", location.encode("latin-1")),
                (b"cache-control", b"no-store"),
                (b"content-length", b"0"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b"", "more_body": False})


class _AuthMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if not settings.network_enabled or not settings.auth_token:
            # No token is in force, so the Host check is the only thing
            # between a rebinding page and the API. It covers every path and
            # method: refusing the page itself stops the attack before any of
            # its scripts load.
            if not _host_is_trusted(scope):
                await _send_403_host(send, scope)
                return
            await self.app(scope, receive, send)
            return

        if scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        # Loopback bypass. Correct for the default single-host deployment,
        # where the UI and the server share the machine. Wrong the moment a
        # reverse proxy terminates TLS locally: every proxied request then
        # arrives from 127.0.0.1 and skips auth entirely. Operators in that
        # topology set trust_local_requests = false.
        # A rebound page also arrives from loopback, so the bypass needs a
        # trusted Host too. An untrusted one is not refused: it simply has to
        # show the token like any remote caller.
        client = scope.get("client")
        from api.routers.health import is_local_client

        if settings.trust_local_requests and client and is_local_client(client[0]) and _host_is_trusted(scope):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in _PUBLIC_EXACT or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
            await self.app(scope, receive, send)
            return

        # Constant-time: a plain != leaks the shared secret's prefix through
        # comparison timing.
        presented = _extract_token(scope)
        if presented is None or not secrets.compare_digest(presented, settings.auth_token):
            if (path == "/workspace" or path.startswith("/workspace/")) and _is_page_navigation(scope):
                await _send_login_redirect(send, scope)
                return
            await _send_401(send)
            return

        await self.app(scope, receive, send)


app.add_middleware(_AuthMiddleware)

# Mount routers
from api.routers import (
    chat,
    context,
    health,
    jobs,
    mcp,
    memory,
    models,
    privacy,
    push,
    questions,
    reminders,
    rlm,
    sessions,
    skills,
    spaces,
    storage,
    tools,
    voice,
    workspace,
)

app.include_router(health.router)
app.include_router(sessions.router)
app.include_router(privacy.router)
app.include_router(spaces.router)
app.include_router(chat.router)
app.include_router(tools.router)
app.include_router(models.router)
app.include_router(memory.router)
app.include_router(context.router)
app.include_router(questions.router)
app.include_router(workspace.router)
app.include_router(jobs.router)
app.include_router(reminders.router)
app.include_router(skills.router)
app.include_router(push.router)
app.include_router(rlm.router)
app.include_router(voice.router)
app.include_router(mcp.router)
app.include_router(storage.router)


@app.get("/")
async def root():
    """Serve the frontend SPA."""
    from pathlib import Path

    from fastapi.responses import HTMLResponse

    index = Path("static/index.html")
    if index.exists():
        return HTMLResponse(
            index.read_text(),
            headers={
                "Cross-Origin-Opener-Policy": "same-origin",
                "Cross-Origin-Embedder-Policy": "credentialless",
                # Clickjacking: another site must not be able to load the app
                # in a hidden frame and steer clicks into it. index.html's
                # meta CSP cannot say this (browsers ignore frame-ancestors
                # there), so it has to be a header. Only this page gets it;
                # files under /workspace/ keep their own headers.
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return JSONResponse({"message": "Pernix API", "docs": "/docs"})


@app.get("/favicon.ico")
async def favicon():
    import os

    from fastapi.responses import FileResponse

    png_path = os.path.join(os.path.dirname(__file__), "..", "static", "img", "favicon.png")
    return FileResponse(png_path, media_type="image/png")


def _compute_build_id() -> str:
    """Deploy fingerprint for PWA cache-busting: a hash over the shipped
    static assets' identity (path, size, mtime). Any rebuild that changes an
    asset changes the id; restarts of the same image keep it stable. Served
    into sw.js so clients detect new builds without manual version bumps."""
    import hashlib
    from pathlib import Path as _Path

    h = hashlib.sha256()
    static_root = _Path(__file__).resolve().parent.parent / "static"
    try:
        for p in sorted(static_root.rglob("*")):
            if p.is_file():
                st = p.stat()
                h.update(f"{p.relative_to(static_root)}:{st.st_size}:{int(st.st_mtime)}".encode())
    except OSError:
        pass
    return h.hexdigest()[:12]


BUILD_ID = _compute_build_id()


def _compute_code_hash() -> str:
    """Content hash of the shipped code — the deploy-stamp fallback when the
    image carries no .git. Contents only (no sizes/mtimes), sorted paths, so
    the value is deterministic for a given code state and changes exactly
    when the code does."""
    import hashlib
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parent.parent
    h = hashlib.sha256()
    try:
        trees = ["api", "core", "sessions", "db", "static"]
        files: list[_Path] = [root / "config.py", root / "run.py", root / "maintenance.py"]
        for tree in trees:
            files.extend((root / tree).rglob("*.py"))
        files.extend((root / "static").rglob("*.js"))
        files.extend((root / "static").rglob("*.css"))
        files.extend((root / "static").rglob("*.html"))
        for p in sorted(f for f in files if f.is_file() and "__pycache__" not in f.parts):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    except OSError:
        return ""
    return h.hexdigest()[:12]


@app.get("/sw.js")
async def service_worker():
    import os

    from fastapi.responses import Response

    sw_path = os.path.join(os.path.dirname(__file__), "..", "static", "sw.js")
    with open(sw_path, encoding="utf-8") as f:
        body = f.read().replace("__BUILD__", BUILD_ID)
    # no-cache: the SW script itself must never be HTTP-stale, or clients
    # keep running the previous build's precache for up to 24h.
    return Response(
        body,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


# Mount static files
from pathlib import Path

from fastapi.staticfiles import StaticFiles


class _RevalidatingStatic(StaticFiles):
    """Static assets with `Cache-Control: no-cache`.

    Not "don't cache" — "revalidate before reuse". Without it the browser
    picks a heuristic freshness lifetime from Last-Modified, so after a
    deploy the service worker's precache could be satisfied from the HTTP
    cache and stamp an old module beside a new one in the same versioned
    cache. Revalidation is one conditional request that answers 304 on a
    LAN, and it is what makes the SW's cache-busting reliable.
    """

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers.setdefault("Cache-Control", "no-cache")
        return resp


if Path("static").exists():
    app.mount("/static", _RevalidatingStatic(directory="static"), name="static")
