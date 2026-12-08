"""Pernix — Tool execution with parallel/sequential support and health tracking."""

from __future__ import annotations

import asyncio
import itertools
import logging
import threading
import time
from dataclasses import dataclass, field

from config import settings
from core.tools.registry import ToolRegistry, resolve_timeout

logger = logging.getLogger("pernix.tools.executor")

# Distinguishes concurrent dispatches of the same tool so each call's
# subprocesses stay separable. count() is atomic under the GIL.
_call_id_counter = itertools.count()

# Tool execution runs on its own threads, never on asyncio's default executor.
#
# asyncio.to_thread() dispatches to the loop's default ThreadPoolExecutor,
# sized min(32, cpu_count + 4) — 20 threads on the deployment box. Every API
# route also hops that pool for its DB reads (`await asyncio.to_thread(db...)`
# in api/routers/*, ~150 call sites). Running tools there put the web UI in
# direct competition with agent work for the same 20 slots: one `bash` call can
# hold a slot for BASH_MAX_TIMEOUT (2 hours) and http_get for ~150s (15s ×
# 10 redirect hops), so a handful of concurrent tool calls starved every API
# request. The symptom is a UI that looks hung while the event loop is idle and
# CPU sits near zero, recovering in batches as tool calls release slots.
#
# Two dedicated pools instead, so the default executor stays reserved for the
# API and framework:
#   _tool_executor      — ordinary tool calls. Bounded, so runaway tool fan-out
#                         cannot exhaust threads or spawn unbounded subprocesses.
#   _long_poll_executor — ToolDef.long_poll tools (await_workers, rlm_process),
#                         which block for 30-60 minutes waiting on
#                         OTHER work. They keep their own pool: parking them
#                         alongside ordinary calls would let a few orchestrations
#                         occupy every tool slot while the workers they wait on
#                         need those same slots to run their tools — the
#                         starvation deadlock this split exists to prevent.
_tool_executor = None
_long_poll_executor = None


def _get_tool_executor():
    global _tool_executor
    if _tool_executor is None:
        from concurrent.futures import ThreadPoolExecutor

        _tool_executor = ThreadPoolExecutor(
            max_workers=max(4, int(settings.tool_executor_workers)),
            thread_name_prefix="pernix-tool",
        )
    return _tool_executor


def _get_long_poll_executor():
    global _long_poll_executor
    if _long_poll_executor is None:
        from concurrent.futures import ThreadPoolExecutor

        _long_poll_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="pernix-longpoll")
    return _long_poll_executor


@dataclass
class ToolExecutionResult:
    """Result from executing a single tool."""

    tool_name: str
    content: str
    was_error: bool
    latency_ms: int
    from_cache: bool = False
    metadata: dict = field(default_factory=dict)


# Policy refusals — a disabled tool, a retry exclusion, a scheduled job's
# allow-list, a session type that may not use the tool, the approval gate —
# are errors for the MODEL (it must stop calling) but say nothing about the
# TOOL. They are tagged so the turn summary, reflect and synthesis count
# them apart from failures: on the live box 15 charter refusals in one week
# were graded as tool failures and skewed every reliability reading for
# bash/glob.
REFUSAL_MARKER = "refused"
_REFUSAL_CONTENT_HINTS = (
    "is not permitted in this scheduled run",
    "is disabled for this retry attempt",
    "cannot be used in",
    "requires explicit user approval",
    "The approved scope (",
    "is disabled. Enable it in Explorer",
)


# By-design unavailability — a tool that cannot do its job in THIS kind of
# session and says so without anything having gone wrong. `ask_user` in a
# cron session is the case that motivated it: no user is present to answer,
# so the tool returns advice instead of a question. That is not an error and
# not a refusal (nothing was declined), but it opened as "Error:", so the
# executor set was_error, tool_summary booked a failure, candor emitted
# tool_ok(ask_user)=False, and the candor producer minted a live routing hint
# telling every scout to "prefer an alternative" to asking the user — off 8
# uses and 7 by-design non-answers.
#
# A tool signals it by prefixing its returned string with UNAVAILABLE_PREFIX.
# The prefix stays on the content the model reads (it is a clear, honest
# label) and is mirrored into metadata so downstream consumers test a flag
# rather than a string. Health metrics record neither success nor failure:
# a call that never ran is not evidence about the tool either way.
UNAVAILABLE_MARKER = "unavailable"
UNAVAILABLE_PREFIX = "[unavailable]"


def _refusal(name: str, content: str) -> ToolExecutionResult:
    return ToolExecutionResult(
        tool_name=name, content=content, was_error=True, latency_ms=0, metadata={REFUSAL_MARKER: True}
    )


# A negative lookup. The tool answered correctly that the thing asked for
# does not exist (a skill, a resource path, a memory entry) — the agent asked
# for the wrong thing, the tool did not fail. The agent still sees an error
# so it corrects course, but reliability accounting (tool_summary failures,
# scout_signals) must not read it as an unreliable tool: on
# the live box four such misses minted a "read_skill_resource degraded —
# prefer an alternative" routing hint. A tool signals it by prefixing its
# returned error string with MISS_PREFIX.
MISS_MARKER = "miss"
MISS_PREFIX = "[miss]"


# A shell command ran to completion and exited non-zero. That is an error the
# agent must see — but bash worked, so it is not evidence about the tool, and
# it must not arm the stuck detector's error-retry signals: `grep` exits 1 on
# no match and a reproduction test is meant to fail. A tool signals it in the
# structured metadata it returns alongside its output.
COMMAND_FAILED_MARKER = "command_failed"

# Where a structured result states its own outcome. Present means the tool
# knows whether the call failed and the executor must not guess from prose.
OUTCOME_KEY = "was_error"


def is_command_failure(result: ToolExecutionResult) -> bool:
    """True when the command failed but the tool that ran it did not."""
    return bool((result.metadata or {}).get(COMMAND_FAILED_MARKER))


def is_miss(result: ToolExecutionResult) -> bool:
    """True when the tool correctly reported that the target does not exist."""
    if (result.metadata or {}).get(MISS_MARKER):
        return True
    return (result.content or "").startswith(MISS_PREFIX)


def is_unavailable(result: ToolExecutionResult) -> bool:
    """True when the tool was unavailable by design, not failing."""
    if (result.metadata or {}).get(UNAVAILABLE_MARKER):
        return True
    return (result.content or "").startswith(UNAVAILABLE_PREFIX)


def is_policy_refusal(result: ToolExecutionResult) -> bool:
    """True when the harness declined the call on policy, not when the tool failed."""
    if not result.was_error:
        return False
    if (result.metadata or {}).get(REFUSAL_MARKER):
        return True
    body = result.content or ""
    return body.startswith("Error:") and any(h in body for h in _REFUSAL_CONTENT_HINTS)


# Grace added on top of a resolved dispatch timeout. The tool's own internal
# timeout (e.g. bash's process.communicate) must fire FIRST so the model gets
# the tool's own diagnostic instead of the executor's generic timeout error,
# and so the worker thread unwinds on its own.
_DISPATCH_TIMEOUT_GRACE_S = 5

# How long a dispatch may sit in a bounded pool's queue before we stop waiting
# for a thread. Generous, because a legitimately busy pool recovers: with 32
# tool slots, exceeding this means either a genuine fan-out storm or slots held
# by long occupants, and in both cases a clear "pool saturated" error beats a
# misleading per-tool timeout. Kept as a constant rather than a setting — it is
# a diagnostic backstop, and the actionable knob is the pool size itself.
_QUEUE_WAIT_CEILING_S = 300

# A tool result longer than this (chars) is bound into the session kernel as a
# variable and replaced in context by a head/tail stub. 0 turns binding off.
LARGE_RESULT_BIND_THRESHOLD = 20000


def _resolve_timeout(tool, arguments: dict | None) -> int:
    """Resolve the dispatch timeout for one call.

    A tool whose schema exposes a `timeout` parameter must also declare
    `max_timeout` at registration; otherwise asyncio.wait_for below caps the
    call at the tool's default and the caller's override does nothing at all.

    The same agreement runs the other way for a tool with an internal deadline
    of its own: whatever it registers is what this function enforces, so a
    registration SMALLER than the tool's own budget means dispatch gives up on
    work the tool was still authorised to do. http_get registered 15 against a
    60s whole-exchange deadline and lost valid 25-second fetches at 20s, with
    the pool thread finishing them for nobody. Tools with an internal deadline
    derive their registered timeout from it rather than typing it twice.

    The grace is added on EVERY path, not just the caller-override one. A
    default `bash` call gives dispatch and the tool the same budget
    (shell_timeout), but the dispatch clock starts before setup the tool does
    not count — cold workspace-venv creation alone has a 60s budget — so the
    dispatcher wins the race and the model gets the executor's generic timeout
    instead of bash's own diagnostic, with the worker thread still blocked.
    """
    base = resolve_timeout(tool.timeout)
    ceiling = tool.max_timeout
    if ceiling <= 0:
        return base + _DISPATCH_TIMEOUT_GRACE_S
    try:
        requested = int((arguments or {}).get("timeout") or 0)
    except (TypeError, ValueError):
        requested = 0
    if requested <= 0:
        return base + _DISPATCH_TIMEOUT_GRACE_S
    return min(max(requested, base), ceiling) + _DISPATCH_TIMEOUT_GRACE_S


def _session_cancel_requested(context: dict | None) -> bool:
    """Whether the session that owns this dispatch has asked to stop."""
    sid = (context or {}).get("session_id", "")
    if not sid:
        return False
    try:
        from sessions.manager import get_manager

        session = get_manager().get(sid)
    except Exception:
        return False
    return bool(session is not None and getattr(session, "cancel_requested", False))


# What a pool thread returns when it declined to enter the tool. A value,
# not an exception: the task that would have retrieved an exception is by
# definition already unwinding, and an unretrieved one is only log noise.
_DISPATCH_CANCELLED = object()


class _DispatchGate:
    """Settles, exactly once, whether one queued call gets to run.

    Both pools are bounded, so a submitted call can sit in the executor queue
    with no thread on it — and cancelling the task that awaits it cancels
    neither the queued item nor the callable. The pool thread claims the
    dispatch immediately before the tool's first line; the cancel path claims
    it on the way out. Whoever takes the lock first decides, so a cancel that
    lands an instant before the tool starts drops the call outright, and one
    that lands an instant after it knows the tool is running and goes after
    its children instead. Without that hand-off the queue-to-running boundary
    is a coin toss, and the losing side is a file write that happens after
    the user pressed stop.
    """

    __slots__ = ("_lock", "_cancelled", "_running")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._running = False

    def claim_for_run(self) -> bool:
        """Pool thread: may this call enter the tool?"""
        with self._lock:
            if self._cancelled:
                return False
            self._running = True
            return True

    def cancel(self) -> bool:
        """Dispatcher: this call must not start. True if it already had."""
        with self._lock:
            self._cancelled = True
            return self._running


class DispatchCancelled(asyncio.CancelledError):
    """A tool discovered, from its own thread, that its dispatch is over.

    Tools that hand work to the event loop cannot be recalled by the
    dispatcher's fut.cancel(): that cancels the wrapper future, never the
    coroutine behind it. They cooperate instead — they watch their dispatch's
    scope and raise this the moment it closes.

    It derives from CancelledError on purpose. A tool that returns a string
    saying "the call was cancelled" hands the model a normal tool result and
    the round continues as if nothing happened; raising unwinds the round the
    same way a stop that landed one instruction earlier would.
    """


class AsyncOpScope:
    """Ownership link between one dispatch and the loop-side work it started.

    A sync tool on a pool thread marshals a coroutine onto the event loop with
    run_coroutine_threadsafe and blocks on the returned
    concurrent.futures.Future. Nothing the dispatcher holds reaches that
    future: cancelling the task that awaits the pool, killing the call's
    subprocesses, and claiming the gate all miss it. So a stop, a dispatch
    timeout, or a saturated-pool give-up left the coroutine running to
    completion — for MCP that means a remote request transmitted after the
    user pressed stop — and left the pool thread parked on it for the tool's
    whole timeout.

    Every dispatch now carries a scope. The tool registers its future here;
    cancelling the scope cancels each registered future, which both wakes the
    blocked thread at once and propagates cancellation into the coroutine on
    the loop. Registration and cancellation share one lock, so a future
    registered after the scope closed is cancelled on the spot rather than
    slipping through the gap between the two.

    The cooperative flag lives here too, so one object answers "is this
    dispatch over?" for both kinds of tool: those with a loop-side future
    register it, those with nothing to cancel poll `event`.
    """

    __slots__ = ("_lock", "_cancelled", "_futures", "event")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._futures: list = []
        # The same threading.Event that has always ridden in ctx["_cancel_event"].
        self.event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def register(self, fut) -> bool:
        """Take ownership of a loop-side future.

        False means the dispatch was already over — the future is cancelled
        here rather than handed back, because the caller is on a pool thread
        and the window it lost is exactly the one that leaks an operation.
        """
        with self._lock:
            if self._cancelled:
                fut.cancel()
                return False
            self._futures.append(fut)
            return True

    def unregister(self, fut) -> None:
        """Terminal path for one operation — result, error, or timeout."""
        with self._lock:
            try:
                self._futures.remove(fut)
            except ValueError:
                pass

    def cancel(self) -> None:
        """Dispatcher: this call is over. Idempotent, because several terminal
        paths can run for one dispatch (a timeout whose caller then cancels)."""
        with self._lock:
            self._cancelled = True
            futures, self._futures = self._futures, []
        self.event.set()
        for fut in futures:
            try:
                fut.cancel()
            except Exception:  # pragma: no cover - defensive
                logger.debug("Could not cancel a registered async op", exc_info=True)


def dispatch_cancelled(context: dict | None) -> bool:
    """Whether the dispatch that owns this tool call is over.

    The read side of AsyncOpScope for code running on a pool thread. Safe on a
    context that carries neither the scope nor the flag (a direct
    execute_sync, a test), which simply means nothing has cancelled it.
    """
    scope = (context or {}).get("_async_ops")
    if scope is not None and scope.cancelled:
        return True
    ev = (context or {}).get("_cancel_event")
    return bool(ev is not None and ev.is_set())


def _kill_tool_subprocess(context: dict | None, call_id: str) -> None:
    """Kill the subprocesses spawned by ONE dispatch call after its timeout.

    A worker thread cannot be cancelled: when wait_for gives up, the thread
    stays blocked in the tool until the tool itself returns. For bash that
    means holding a tool-executor thread AND a live process tree for the
    remainder of the child's runtime. Killing the process group lets the thread
    unwind promptly.

    Scoped to `call_id` rather than the whole session: sibling tool calls that
    are still running healthily must not be killed because this one timed out.
    Best-effort — the tool releases its registration in its own finally, so an
    empty list here just means the call already finished.
    """
    sid = (context or {}).get("session_id", "")
    if not sid:
        return
    try:
        from sessions.manager import get_manager

        session = get_manager().get(sid)
        if session is None:
            return
        from core.tools.builtin.core_tools import _kill_process_tree

        for proc in session.processes_for(call_id):
            if proc is None or proc.poll() is not None:
                continue
            _kill_process_tree(proc)
            logger.warning("Killed subprocess %s after tool dispatch timeout", proc.pid)
    except Exception as e:
        logger.debug("Post-timeout subprocess kill skipped: %s", e)


def _batch_timeout(indices: list[int], tool_calls: list[dict], registry: ToolRegistry) -> int:
    """Backstop timeout for the parallel gather.

    Every _execute_single already enforces its own per-call timeout and
    degrades to a per-tool error result, so this outer bound exists only to
    catch a gather that wedges outside those waits. It must never fire
    first — if it does, the TimeoutError escapes execute_tool_round and
    destroys the whole round, including the results of calls that already
    completed. A call's worst case is the queue-wait ceiling (the per-call
    clock only starts once a pool thread picks it up) plus the slowest
    tool's timeout, so the backstop covers both; sizing it to the tool
    timeout alone meant a batch that queued ~280s behind a saturated pool
    and then ran normally tripped the backstop at 305s. There is no floor
    beyond that: each call's own timeout already bounds it.
    """
    slowest = 0
    for i in indices:
        tool = registry.get(tool_calls[i].get("name", ""))
        if tool is None:
            continue
        slowest = max(slowest, _resolve_timeout(tool, tool_calls[i].get("arguments", {})))
    return _QUEUE_WAIT_CEILING_S + slowest + _DISPATCH_TIMEOUT_GRACE_S


def _is_unattended_session(sid: str) -> bool:
    """Return True for sessions that cannot reach a human.

    Three cases, all the same rule: the dangerous gate exists to put a question
    in front of a person, so where no person is reachable the gate is not a
    protection — it is a dead end that turns a granted tool into an unusable
    one.

      1. cron sessions — nobody is watching.
      2. workers spawned from them — same, one level down.
      3. any session whose EXCLUSIVE tool_allowlist omits `ask_user` — the
         harness itself removed the ability to ask. Worker kinds
         (orchestration/kinds.py) and scheduled-job charters both set that
         allowlist, and the schema builder intersects it AFTER the builtin
         force-add, so `ask_user` really is gone from the surface.

    Case 3 is a field fix (Agent Mesh build, 2026-09-07): the `research` worker
    kind grants `browse_web` (safety_level="dangerous") while its allowlist
    drops `ask_user`, so all four research workers hit 11 approval refusals on
    a tool the harness had deliberately handed them, with no move available
    that could ever clear the gate.
    """
    if not sid:
        return False
    from sessions.manager import get_manager

    s = get_manager().get(sid)
    if s is None:
        return False
    if s.session_type == "cron":
        return True
    if s.session_type == "worker" and s.parent_session_id:
        parent = get_manager().get(s.parent_session_id)
        if parent and parent.session_type == "cron":
            return True
    allowlist = getattr(s, "tool_allowlist", None)
    if allowlist and "ask_user" not in allowlist:
        return True
    return False


def _is_failure_verdict(result: str) -> bool:
    """Memory-write failures carry a NOT SAVED / NOT UPDATED / NOT DELETED
    verdict instead of an "Error:" prefix (tool-layer contract in
    memory_tools). They must still count as failures in per-tool health —
    the anomaly telemetry that caught the epoch-parse bug watches exactly
    these rates. The one exception is the dedup refusal: that is the store
    doing its job, not the tool failing, and counting it would bury real
    failures in noise.
    """
    if not result.startswith(("NOT SAVED", "NOT UPDATED", "NOT DELETED")):
        return False
    return "duplicate of" not in result[:200]


async def _execute_single(
    name: str,
    arguments: dict,
    context: dict | None,
    registry: ToolRegistry,
) -> ToolExecutionResult:
    """Execute a single tool with its registered timeout."""
    tool = registry.get(name)
    if not tool:
        return ToolExecutionResult(
            tool_name=name,
            content=f"Error: Unknown tool '{name}'. Use discover_tools to find available tools.",
            was_error=True,
            latency_ms=0,
        )
    if registry.is_disabled(name):
        return _refusal(name, f"Error: Tool '{name}' is disabled. Enable it in Explorer > Tools before use.")

    # Enforce denied_session_types (plan §5, generalizing worker_allowed):
    # workers can't spawn sub-workers; etc.
    sid = (context or {}).get("session_id", "")
    session_type = ""
    workspace_override: str | None = None
    workspace_home: str | None = None
    incognito_root: str | None = None
    if sid:
        from sessions.manager import get_manager
        from sessions.state import turn_state

        s = get_manager().get(sid)
        session_type = (s.session_type or "") if s else ""
        workspace_override = getattr(s, "workspace_override", None) if s else None
        workspace_home = getattr(s, "workspace_home", None) if s else None
        incognito_root = getattr(s, "incognito_root", None) if s else None
    # Retry effector (audit P1f): reflect can mechanically disable tools for
    # the current retry attempt; the schema filter removes them, this guard
    # catches a model that calls one anyway.
    _retry_excluded = turn_state(s).retry_excluded_tools if sid and s else None
    if _retry_excluded and name in _retry_excluded:
        return _refusal(
            name,
            f"Error: Tool '{name}' is disabled for this retry attempt — the previous "
            "attempt failed because of how it was used. Follow the retry strategy "
            "without it.",
        )

    # Session allow-list (E1 scheduled-job charters, job test runs):
    # backstop for the schema-side intersection in core/agent.py — catches a
    # model that fabricates a call to a tool its schema no longer offers.
    # Same two-point enforcement as retry_excluded.
    _allowlist = getattr(s, "tool_allowlist", None) if sid and s else None
    if _allowlist and name not in _allowlist:
        return _refusal(
            name,
            f"Error: Tool '{name}' is not permitted in this constrained session — "
            f"it is restricted to: {', '.join(sorted(_allowlist))}. "
            "Complete the task with the permitted tools.",
        )

    if session_type and session_type in tool.denied_session_types:
        return _refusal(name, f"Error: Tool '{name}' cannot be used in {session_type} sessions.")

    # Incognito: a tool that would leave something behind is refused. Checked
    # here, at the one place every call passes, and not only in the schema.
    if incognito_root:
        from core import incognito as _incognito

        if _incognito.tool_policy(name, tool.source) == "deny":
            return _refusal(name, f"Error: {_incognito.REFUSAL}")

    # Enforce safety_level="dangerous" gate.
    # Both parent and worker sessions must pass — workers cannot escalate
    # privilege by spawning a sub-agent to call dangerous tools.
    # Three approval paths:
    #   1. Global: settings.auto_approve_dangerous = True (disables gate entirely).
    #   2. Unattended: cron sessions and workers spawned from cron sessions skip
    #      the gate — no user is present to answer ask_user prompts.
    #   3. Per-session: user confirmed via ask_user + approve_dangerous_tool(),
    #      which sets session._approved_dangerous_tools. Persists for session lifetime.
    if tool.safety_level == "dangerous":
        from config import settings

        if not settings.auto_approve_dangerous and not _is_unattended_session(sid):
            # Check per-session approval granted by approve_dangerous_tool().
            # Non-persistent approvals are consumed (removed) on first use so
            # each distinct dangerous call requires its own ask_user + approval.
            _session_approved = False
            if sid:
                from sessions.manager import get_manager as _get_mgr

                _s = _get_mgr().get(sid)
                if _s:
                    _approvals: dict = getattr(_s, "_approved_dangerous_tools", {})
                    if name in _approvals:
                        entry = _approvals[name]
                        if entry.get("persistent", False):
                            # Persistent approvals are deliberately broad — the
                            # user consented to the stated scope covering
                            # repeated calls (e.g. "browse several pages").
                            _session_approved = True
                        else:
                            # Single-use approvals must actually cover this
                            # call: every significant string argument has to
                            # appear in the scope the user was shown. Without
                            # this, approving "remove server foo" unlocks
                            # mcp_remove_server(name="bar") — the gate would
                            # match on tool name alone.
                            _scope_text = " ".join(str(entry.get("scope", "")).lower().split())
                            _uncovered = [
                                k
                                for k, v in (arguments or {}).items()
                                if isinstance(v, str)
                                and len(v.strip()) >= 4
                                and " ".join(v.lower().split()) not in _scope_text
                            ]
                            if _uncovered:
                                # Leave the approval in place — it may match the
                                # call the user actually confirmed.
                                return ToolExecutionResult(
                                    tool_name=name,
                                    content=(
                                        f"Error: The approved scope ({entry.get('scope', '')!r}) does not "
                                        f"mention the value(s) of argument(s) {', '.join(sorted(_uncovered))} "
                                        f"in this call. Approval covers only the exact action the user "
                                        f"confirmed. Either call the tool with the approved values, or run "
                                        f"ask_user + approve_dangerous_tool again with a scope quoting the "
                                        f"exact command/URL/name you intend to use."
                                    ),
                                    was_error=True,
                                    latency_ms=0,
                                )
                            _session_approved = True
                            # Consume: this approval covers only this one call.
                            del _approvals[name]

            if not _session_approved:
                return ToolExecutionResult(
                    tool_name=name,
                    content=(
                        f"Error: Tool '{name}' requires explicit user approval for this specific call.\n"
                        f"Step 1 — call ask_user() describing EXACTLY what you will do "
                        f"(e.g. the command, URL, or file path — not just the tool name).\n"
                        f"Step 2 — after the user confirms, call "
                        f"approve_dangerous_tool(tool_name='{name}', scope='<exact description>') "
                        f"to unlock this specific action. Approval is consumed after one use; "
                        f"a different call to the same tool requires a new approval.\n"
                        f"Use persistent=True only for genuinely repetitive low-risk actions "
                        f"(e.g. 'browse several pages while researching').\n"
                        f"Alternatively, enable auto_approve_dangerous in Settings."
                    ),
                    was_error=True,
                    latency_ms=0,
                )

    # Incognito: the call will run. Tell the session when it sends data off
    # this machine or leaves something behind. FYI only; it never blocks.
    if incognito_root:
        from core import egress as _egress

        _egress.note_tool_call(sid, incognito_root, tool, name, arguments)

    timeout = _resolve_timeout(tool, arguments)
    start = time.monotonic()
    call_id = f"{name}@{next(_call_id_counter)}"
    # Cooperative cancellation for tools with nothing to kill. _kill_tool_
    # subprocess is the only lever this module has once a worker thread is
    # inside a tool, and it does nothing at all for pure-Python work: an
    # http_get whose dispatch timed out kept fetching, holding a pool slot and
    # an open socket, long after the model was told the call had ended. Tools
    # that can unwind read this flag at their own safe points; tools that
    # marshal a coroutine onto the loop register its future on the scope, so
    # cancelling this dispatch reaches the coroutine too.
    scope = AsyncOpScope()
    cancel_event = scope.event
    try:
        # Capture the running event loop so tools on worker threads can
        # schedule coroutines back onto it via run_coroutine_threadsafe().
        loop = asyncio.get_running_loop()
        ctx = dict(context) if context else {}
        ctx["_loop"] = loop
        # Identifies this dispatch to any subprocess the tool registers, so a
        # timeout kills this call's children and nobody else's.
        ctx["_call_id"] = call_id
        ctx["_cancel_event"] = cancel_event
        ctx["_async_ops"] = scope
        if workspace_override:
            ctx["workspace_override"] = workspace_override
        if workspace_home:
            ctx["workspace_home"] = workspace_home
        if incognito_root:
            ctx["incognito_root"] = incognito_root

        # Never asyncio.to_thread here: that is the default executor the API
        # depends on. See the pool comments at the top of this module.
        executor = _get_long_poll_executor() if tool.long_poll else _get_tool_executor()

        # Both pools are bounded, so a dispatch can sit in the queue before any
        # thread picks it up — and asyncio.wait_for starts its clock at SUBMIT,
        # not at first execution. Charging queue time against the tool's own
        # budget meant that under heavy fan-out a tool could be reported as
        # "timed out after 300s" without having executed a single line, which
        # is both wrong and un-actionable: the fix for a saturated pool is not
        # a longer per-tool timeout. So the wait is split — a ceiling on queue
        # time, then the tool's real timeout measured from the moment a thread
        # actually enters it.
        started = asyncio.Event()
        gate = _DispatchGate()

        def _runner():
            # Runs on the pool thread, possibly minutes after submission.
            # Everything the dispatcher decided in the meantime is checked
            # here, at the last instruction before the tool can touch
            # anything: the dispatch's own cancel, and the session-wide stop
            # that a sibling call's dispatcher may have observed instead.
            if _session_cancel_requested(context) or not gate.claim_for_run():
                return _DISPATCH_CANCELLED
            # call_soon_threadsafe, not Event.set: asyncio.Event is not
            # thread-safe.
            loop.call_soon_threadsafe(started.set)
            return registry.execute_sync(name, arguments, ctx)

        fut = loop.run_in_executor(executor, _runner)
        waiter = asyncio.ensure_future(started.wait())
        try:
            await asyncio.wait({fut, waiter}, timeout=_QUEUE_WAIT_CEILING_S, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not waiter.done():
                waiter.cancel()

        if not started.is_set() and not fut.done():
            # Never got a thread inside the ceiling. Report saturation as
            # itself rather than as a tool timeout — the two have different
            # causes and different fixes. The dispatcher has given up, so the
            # call must not run later with nobody awaiting it: the gate stops
            # it at the pool thread even when fut.cancel() loses the race to
            # a dequeue.
            gate.cancel()
            scope.cancel()
            fut.cancel()
            latency = int((time.monotonic() - start) * 1000)
            registry.metrics[name].record_timeout(latency)
            logger.warning(
                "Tool '%s' never started: %s pool saturated for %ds (%s)",
                name,
                "long-poll" if tool.long_poll else "tool",
                _QUEUE_WAIT_CEILING_S,
                (
                    "long-poll pool is a fixed 16 — too many concurrent orchestrations"
                    if tool.long_poll
                    else "raise settings.tool_executor_workers"
                ),
            )
            return ToolExecutionResult(
                tool_name=name,
                content=(
                    f"Error: Tool '{name}' never started — the executor pool was saturated for "
                    f"{_QUEUE_WAIT_CEILING_S}s. This is thread exhaustion, not a slow tool."
                ),
                was_error=True,
                latency_ms=latency,
            )

        raw = await asyncio.wait_for(fut, timeout=timeout)
        if raw is _DISPATCH_CANCELLED:
            # The pool thread declined to start: the session asked to stop
            # while this call was queued. Nothing ran, so there is nothing to
            # kill and nothing to say about the tool — unwind the round the
            # same way an in-flight cancel does.
            raise asyncio.CancelledError()
        latency = int((time.monotonic() - start) * 1000)

        # execute_sync may return (str, dict) for structured metadata
        if isinstance(raw, tuple) and len(raw) == 2:
            result, metadata = raw
        else:
            result, metadata = raw, {}

        # By-design unavailability is neither a success nor a failure, so it
        # is settled before the error test and leaves per-tool health alone.
        unavailable = isinstance(result, str) and result.startswith(UNAVAILABLE_PREFIX)
        miss = isinstance(result, str) and result.startswith(MISS_PREFIX)
        # A tool that returns structured metadata states its own outcome, and
        # that verdict wins. Prefix classification stays the fallback for the
        # bare-string tools, which are most of them — but it is a guess, and
        # bash's `[cwd: ...]` header defeated it for every command bash ever
        # ran, so a failing test suite was booked as a successful call.
        declared = metadata.get(OUTCOME_KEY) if isinstance(metadata, dict) else None
        command_failed = bool(metadata.get(COMMAND_FAILED_MARKER)) if isinstance(metadata, dict) else False
        if isinstance(declared, bool):
            was_error = miss or declared
        else:
            was_error = miss or (
                (not unavailable) and ((not result) or result.startswith("Error:") or _is_failure_verdict(result))
            )

        if unavailable:
            metadata = {**(metadata or {}), UNAVAILABLE_MARKER: True}
        elif miss:
            # An error for the agent, but not a mark against the tool.
            metadata = {**(metadata or {}), MISS_MARKER: True}
        elif was_error and not command_failed:
            registry.metrics[name].record_failure(result, latency)
        else:
            # The failed command included: the tool did its job. Health
            # metrics that said otherwise would mint a "bash degraded"
            # routing hint out of tests that were meant to fail.
            registry.metrics[name].record_success(latency)

        _credit_long_call(context, latency)
        return ToolExecutionResult(
            tool_name=name,
            content=result,
            was_error=was_error,
            latency_ms=latency,
            metadata=metadata,
        )
    except asyncio.TimeoutError:
        latency = int((time.monotonic() - start) * 1000)
        registry.metrics[name].record_timeout(latency)
        _credit_long_call(context, latency)
        # The worker thread is still blocked in the tool and cannot be
        # cancelled. Kill any subprocess it spawned so it unwinds instead of
        # holding a tool-executor thread for the child's full runtime, raise
        # the cooperative flag for tools with no subprocess to kill, and
        # cancel any coroutine this call left running on the event loop.
        scope.cancel()
        _kill_tool_subprocess(context, call_id)
        return ToolExecutionResult(
            tool_name=name,
            content=f"Error: Tool '{name}' timed out after {timeout}s",
            was_error=True,
            latency_ms=latency,
        )
    except asyncio.CancelledError:
        latency = int((time.monotonic() - start) * 1000)
        # Cancelling the task that awaits a pool future cancels neither the
        # queued item nor the callable, and killing the subprocesses of a
        # tool that has not started yet cannot stop it — a saturated pool
        # would hand the call a thread minutes later and run it, side
        # effects and all, after the session had stopped. Claim the gate
        # first (so a thread that has not entered the tool drops the call),
        # then fut.cancel(), which succeeds only while the item is still
        # queued. Only if the tool really was already running is there a
        # child to kill or anything to record against the tool.
        #
        # scope.cancel() is the third lever, for a tool already inside a
        # loop-side operation: it cancels the coroutine that tool is blocked
        # on, which is the only way to stop an MCP request that has not yet
        # been transmitted and the only way to get the pool thread back
        # before that call's own timeout.
        was_running = gate.cancel()
        scope.cancel()
        fut.cancel()
        if was_running:
            registry.metrics[name].record_failure("cancelled", latency)
            # Returning an error result here swallowed the cancel: Task.cancel()
            # was consumed by the awaited future, _must_cancel never set, and the
            # sequential loop dispatched the NEXT tool while the user's bash
            # child kept running to its own timeout. Kill the child and let the
            # cancel unwind the round; the agent loop stubs the tool rows.
            _kill_tool_subprocess(context, call_id)
        raise
    except Exception as e:
        latency = int((time.monotonic() - start) * 1000)
        registry.metrics[name].record_failure(str(e), latency)
        return ToolExecutionResult(
            tool_name=name,
            content=f"Error: {e}",
            was_error=True,
            latency_ms=latency,
        )


_LONG_CALL_CREDIT_THRESHOLD_MS = 30_000
_LONG_CALL_MIN_REMAINING_S = 600.0


def _credit_long_call(context: dict | None, latency_ms: int) -> None:
    """Long tool execution must not silently spend the LLM wall budget.

    The per-session LLM time budget (llm_session_timeout, wall-clock from the
    first LLM acquire, reset only at a new user turn) keeps ticking while a
    tool runs — and a worker's whole life is one turn. Field case
    c93232a0521b: a 30-minute bash search consumed the entire 1800s budget
    without a single LLM token, the turn soft-landed as budget_exhausted, and
    the retry the (sync) reflect asked for was refused for lack of budget.
    After any tool call >= 30s, guarantee at least 10 minutes of LLM budget
    remain so the agent can act on the result it just paid for.
    """
    if latency_ms < _LONG_CALL_CREDIT_THRESHOLD_MS:
        return
    sid = (context or {}).get("session_id", "")
    if not sid:
        return
    try:
        from core.llm.client import ensure_session_budget

        ensure_session_budget(sid, _LONG_CALL_MIN_REMAINING_S)
    except Exception as e:  # pragma: no cover - diagnostics only
        logger.debug("long-call budget credit failed for %s: %s", sid[:12], e)


async def execute_tool_round(
    tool_calls: list[dict],
    context: dict | None,
    registry: ToolRegistry,
) -> list[ToolExecutionResult]:
    """Execute a round of tool calls, parallelizing where safe.

    tool_calls format: [{"name": str, "arguments": dict}, ...]
    Parallel-safe tools run concurrently. Mutating tools run sequentially.

    ORDERING CONTRACT: `results[i]` is always the result of `tool_calls[i]`.
    Callers (core/agent.py) pair the two lists positionally to attach each
    result to its originating call's tool_call_id, so the returned order
    must mirror the input order — NOT the execution order. Parallel-safe
    calls are dispatched first for latency, but their results are written
    back into their original slots.
    """
    parallel_idx: list[int] = []
    sequential_idx: list[int] = []

    for i, tc in enumerate(tool_calls):
        name = tc.get("name", "")
        tool = registry.get(name)
        if tool and tool.parallel_safe:
            parallel_idx.append(i)
        else:
            sequential_idx.append(i)

    results: list[ToolExecutionResult | None] = [None] * len(tool_calls)

    # Run parallel-safe tools concurrently
    if parallel_idx:
        tasks = [
            _execute_single(
                tool_calls[i]["name"],
                tool_calls[i].get("arguments", {}),
                context,
                registry,
            )
            for i in parallel_idx
        ]
        parallel_results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=_batch_timeout(parallel_idx, tool_calls, registry),
        )
        for i, result in zip(parallel_idx, parallel_results):
            if isinstance(result, asyncio.CancelledError):
                raise result  # Propagate cancellation, don't swallow
            if isinstance(result, BaseException):
                results[i] = ToolExecutionResult(
                    tool_name=tool_calls[i]["name"],
                    content=f"Error: {result}",
                    was_error=True,
                    latency_ms=0,
                )
            else:
                results[i] = result

    # Run sequential tools in order. A cancel that landed between two
    # calls (flag set, no CancelledError in flight) must stop the round
    # here, not after the next tool has already had its side effects.
    for i in sequential_idx:
        if _session_cancel_requested(context):
            raise asyncio.CancelledError()
        results[i] = await _execute_single(
            tool_calls[i]["name"],
            tool_calls[i].get("arguments", {}),
            context,
            registry,
        )

    # Every slot is filled by construction: each index lands in exactly one
    # of the two buckets, and both loops assign unconditionally.
    final = [r for r in results if r is not None]
    await _bind_large_results(tool_calls, final, context)
    return final


# Binding (prompt-as-a-variable, plan 2c) applies to ANY tool's oversized
# result except the few where it is pointless or harmful. An exclusion set,
# not an allowlist: a big payload is a big payload whatever produced it, and
# tools added later get binding by default instead of silently missing it.
#
#   repl          — output is already kernel-side; binding it would copy the
#                   kernel's own print back into the kernel.
#   rlm_process   — returns a synthesized answer over source material, not the
#                   material; there is nothing to slice.
#   ask_user / notify_* — conversational turns, never data to slice.
_BINDING_EXCLUDED = frozenset(
    {
        "repl",
        "rlm_process",
        "ask_user",
        "notify_user",
        "notify_parent",
        # Instruction-shaped outputs: the model must READ these whole, in
        # order — a head/tail stub of a 20K SKILL.md silently drops the
        # middle 90% of the procedure. Data-shaped outputs (bash, grep,
        # file_read, http_get, …) stay binding-eligible.
        "load_skill",
        "read_skill_instructions",
        "read_skill_resource",
        "discover_tools",
        "get_worker_result",
        "get_worker_transcript",
    }
)

_BIND_HEAD_CHARS = 2_000
_BIND_TAIL_CHARS = 800


async def _bind_large_results(tool_calls: list[dict], results: list[ToolExecutionResult], context: dict | None) -> None:
    """Post-pass: oversized results from any non-excluded tool are loaded
    into the session kernel as tool_result_<n> variables, spilled to a
    durable sidecar file (the transcript stays reconstructible — this is a
    view transform with a durable copy, not a discard), and replaced
    in-context by a head/tail stub with a pointer.

    Runs OUTSIDE per-call timeouts. Any failure leaves the result untouched.
    """
    from config import settings

    if not settings.session_kernel_enabled:
        return
    threshold = int(LARGE_RESULT_BIND_THRESHOLD)
    session_id = (context or {}).get("session_id", "")
    if not session_id or threshold <= 0:
        return

    for tc, res in zip(tool_calls, results):
        if tc.get("name") in _BINDING_EXCLUDED or res.was_error:
            continue
        content = res.content or ""
        if len(content) <= threshold:
            continue
        try:
            # The WHOLE sequence runs off the loop. get_or_create can trip an
            # LRU eviction whose shutdown snapshot is up to SNAPSHOT_TIMEOUT
            # (300s) of blocking dill IO, and next_bind_ordinal scans the
            # payloads dir — neither may run on the event loop.
            def _spill_and_bind(sid=session_id, c=content):
                from core.kernel import get_kernel_registry
                from core.spaces import kernel_key_for_session

                _s = None
                try:
                    from sessions.manager import get_manager

                    _s = get_manager().get(sid)
                except Exception:
                    pass
                k = get_kernel_registry().get_or_create(
                    kernel_key_for_session(sid), cwd=getattr(_s, "workspace_home", None)
                )
                v = f"tool_result_{k.next_bind_ordinal()}"
                p = k.payloads_dir / f"{v}.txt"
                k.payloads_dir.mkdir(parents=True, exist_ok=True)
                p.write_text(c, encoding="utf-8")
                k.bind_variable(v, c)
                return v, p

            # On the tool pool, not asyncio's default executor: a bind can
            # block on a cold venv build or a shared space kernel's
            # round-trip lock for minutes, and the default pool is what the
            # API routes and every other to_thread in the process share.
            var, payload_path = await asyncio.get_running_loop().run_in_executor(_get_tool_executor(), _spill_and_bind)
        except Exception as e:
            logger.warning("Result binding failed for %s: %s", tc.get("name"), e)
            continue

        # A result that a tool already truncated is a preview over its own
        # disk spill, not the whole payload — don't call the bound copy "full".
        label = "result preview" if (res.metadata or {}).get("truncated") else "full result"
        res.metadata = {
            **(res.metadata or {}),
            "bound_var": var,
            "payload_path": str(payload_path),
            "orig_chars": len(content),
        }
        res.content = (
            f"{content[:_BIND_HEAD_CHARS]}\n"
            f"… [{len(content):,} chars total — middle omitted] …\n"
            f"{content[-_BIND_TAIL_CHARS:]}\n"
            f"[{label} bound as `{var}` in the session kernel (durable copy: "
            f"{payload_path}). Slice/search it with the repl tool instead of re-reading, "
            f'e.g. repl(code="print({var}[:1000])").]'
        )
        logger.info(
            "Bound %s result (%d chars) as %s for session %s",
            tc.get("name"),
            len(content),
            var,
            session_id[:12],
        )
