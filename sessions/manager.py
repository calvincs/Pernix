"""Pernix — Session manager: lifecycle, prompt routing, event broadcasting."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, NamedTuple

from config import settings
from core import notices
from db import models as db
from sessions import state_v2 as sv2
from sessions.state import AgentSession, PendingMessage, TurnState

logger = logging.getLogger("pernix.sessions")

# Rapid-fire window: when a message lands while the session is busy AND the
# previous queued message arrived within this many seconds, treat them as one
# burst and combine into a single combined queue entry. Outside the window the
# new message becomes a fresh queue entry, so legitimate "do this NEXT after
# the current turn" still produces its own turn. Mid-turn injection has its
# own dedicated endpoint (POST /api/chat/inject) and is unaffected.
RAPID_FIRE_WINDOW_SECONDS = 3.0

_COMBINED_PREFIX = "[Combined rapid-fire messages]"
_COMBINED_ITEM_RE = re.compile(r"^(\d+)\.\s", re.MULTILINE)


def _combine_rapid_fire(existing: str, addition: str) -> str:
    """Fold a follow-up message into a prior queue entry's content.

    First combine: existing="hi", addition="oops" -> the prefix block with
    items 1 and 2. Subsequent combines append the next-numbered item to the
    block. Format is human-readable so it's obvious in the transcript what
    happened.
    """
    if existing.startswith(_COMBINED_PREFIX):
        nums = [int(m.group(1)) for m in _COMBINED_ITEM_RE.finditer(existing)]
        next_num = (max(nums) if nums else 0) + 1
        return f"{existing}\n\n{next_num}. {addition}"
    return f"{_COMBINED_PREFIX}\n\n1. {existing}\n\n2. {addition}"


# ---------------------------------------------------------------------------
# Admission and execution: the contract between a caller and one turn
# ---------------------------------------------------------------------------
#
# Two unrelated things used to be called "the session's settings": the
# configuration a session carries BETWEEN turns (a user's pinned model, a
# worker kind's confinement) and the options one unit of scheduled work needs
# for the turn it is about to run (a cron job's model pin and tool charter).
# The scheduler wrote the second kind straight onto AgentSession before
# prompt() had decided whether the message would start a turn or queue behind
# one. On a busy session that meant the USER's live turn ran under the JOB's
# charter, the job's own turn later ran with nothing, and the cleanup assigned
# None over whatever the user had pinned — unrecoverably, since the DB restore
# is worker-only.
#
# ExecOptions is the per-turn half: it rides with the admitted message, is
# applied when THAT turn starts, and is lifted back to the value it displaced
# when that turn ends. Never to None.
#
# TurnExecution is the handle the admitting caller keeps. It answers the one
# question a scheduler actually needs and previously could not ask: did the
# work this fire admitted reach a terminal outcome, and which one? Admission
# and outcome are separate facts — a caller that stops WAITING has learned
# nothing about the turn.


@dataclass(frozen=True)
class ExecOptions:
    """Execution settings owned by one admitted message, not by the session.

    model            per-turn model pin (session.model_override for its turn)
    tool_allowlist   exclusive tool charter for the turn (schema + executor)
    context_budget   context budget matching `model`; without it a pinned run
                     compiles against the previous model's window
    """

    model: str | None = None
    tool_allowlist: frozenset | None = None
    context_budget: int | None = None

    def is_empty(self) -> bool:
        return not (self.model or self.tool_allowlist or self.context_budget)


# Terminal results a TurnExecution settles on. Only COMPLETED means the turn
# ran and ended cleanly; everything else is a caller-visible non-success.
EXEC_COMPLETED = "completed"
EXEC_FAILED = "failed"
EXEC_CANCELLED = "cancelled"
EXEC_REJECTED = "rejected"
EXEC_DROPPED = "dropped"
EXEC_ABSORBED = "absorbed"

# What prompt() decided about a message. Deliberately NOT an outcome.
ADMIT_STARTED = "started"
ADMIT_QUEUED = "queued"
ADMIT_ABSORBED = "absorbed"
ADMIT_REJECTED = "rejected"


class TurnExecution:
    """One admitted unit of work, from admission through terminal outcome.

    The handle is stable: it is created at admission, survives the message
    sitting in the queue behind another turn, and is settled exactly once by
    whichever path ends the work — the turn's own finally, the cancel that
    cleared the queue, or the admission that refused it. `wait()` resolves
    only on that terminal event, so a caller that times out waiting knows it
    still does not have an outcome, which is the whole point.
    """

    __slots__ = (
        "session_id",
        "options",
        "origin",
        "msg_id",
        "state",
        "result",
        "error",
        "termination_reason",
        "_done",
    )

    def __init__(self, session_id: str, options: "ExecOptions | None" = None, origin: str = "user"):
        self.session_id = session_id
        self.options = options
        self.origin = origin
        self.msg_id: int | None = None
        self.state = "pending"  # pending -> running -> <terminal result>
        self.result: str | None = None
        self.error: str | None = None
        self.termination_reason: str | None = None
        self._done = asyncio.Event()

    @property
    def settled(self) -> bool:
        return self.result is not None

    @property
    def succeeded(self) -> bool:
        return self.result == EXEC_COMPLETED

    def mark_running(self) -> None:
        if not self.settled:
            self.state = "running"

    def settle(self, result: str, error: str | None = None, termination_reason: str | None = None) -> bool:
        """Record the terminal outcome. First writer wins; True if that was us."""
        if self.settled:
            return False
        self.result = result
        self.error = error
        self.termination_reason = termination_reason
        self.state = result
        self._done.set()
        return True

    async def wait(self) -> str | None:
        """Block until the work reaches a terminal outcome, then name it."""
        await self._done.wait()
        return self.result

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<TurnExecution {self.session_id[:12]} {self.state} origin={self.origin}>"


@dataclass(frozen=True)
class Admission:
    """What prompt() decided about one message — never whether it succeeded."""

    outcome: str
    session_id: str
    execution: TurnExecution
    reason: str = ""
    msg_id: int | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome in (ADMIT_STARTED, ADMIT_QUEUED)

    @property
    def rejected(self) -> bool:
        return self.outcome == ADMIT_REJECTED


class _AppliedExec(NamedTuple):
    """An execution whose options are live on a session, plus what they displaced."""

    execution: TurnExecution
    model_override: str | None
    tool_allowlist: frozenset | None
    context_budget_override: int | None


def _build_retry_directive(session) -> str:
    """Collect this turn's corrective signal — the text a retry must react to.

    One producer: a failing worker check writes its text to
    session.turn.reflect_lessons.

    Returns "" for a normal (non-retry) turn.
    """
    return (session.turn.reflect_lessons or "").strip()


def _check_session_budget_or_raise(session_id: str) -> None:
    """Raise LLMSessionTimeoutError if the session's LLM time budget is gone.

    Called at the top of scout phases (initial turn and retry)
    to fail a turn cleanly via the existing scout-error path rather than
    letting run_scout's primary + fallback + the agent's first acquire each
    raise LLMSessionTimeoutError, producing three ERROR log lines and a
    confusing 0-content agent-error finalize for the same turn.
    """
    try:
        from core.llm.client import session_seconds_remaining

        remaining = session_seconds_remaining(session_id)
    except Exception:
        return
    if remaining <= 0.0:
        from core.llm.semaphore import LLMSessionTimeoutError

        raise LLMSessionTimeoutError(
            f"Session {session_id[:12]} LLM time budget "
            f"exhausted (>{settings.llm_session_timeout:.0f}s) — "
            f"turn aborted before scout"
        )


def _broadcast_session_timeout_notification(session) -> None:
    """Notify the user that a session ran out of LLM time budget.

    Recovery is one user message away: SessionManager.prompt() resets the
    wall-clock budget on every fresh turn (and on every answer to an
    ask_user). The notification surfaces *which* session needs that nudge
    so the user doesn't have to guess from a silent UI.

    Best-effort. Never re-raises — failure to notify must not mask the
    underlying error path. Tier and delivery come from the sessions.timeout
    category (interrupt for a normal session, bell for cron, nothing for
    a worker).
    """
    try:
        session_id = session.session_id
        # AgentSession is the in-memory shape; the human title lives on
        # the DB row. Fall back to the short id if the lookup fails.
        try:
            row = db.get_session(session_id) or {}
            session_title = (row.get("title") or "").strip() or session_id[:8]
        except Exception:
            session_title = session_id[:8]
        title = "Session ran out of LLM time"
        body = (
            f'"{session_title}" hit its wall-clock LLM budget. '
            "Send a new message to give it a fresh time window — your reply "
            "resets the clock."
        )
        # core.notices records the row and does the SSE + push emission;
        # broadcast() also reaches this session's own stream subscribers.
        notices.notify(
            "sessions.timeout",
            title,
            body,
            session_id=session_id,
            link={"kind": "session", "id": session_id},
            session_type=getattr(session, "session_type", None),
        )
    except Exception as _outer:
        logger.warning(
            "Broadcasting session-timeout notification failed: %s",
            _outer,
        )


# The states whose exit routes through _map_termination_to_v2_reason: the
# loop-complete finally in _run_agent_safe and the reflect-retry finally both
# use this tuple. It is a module constant so the regression test can multiply
# it by the mapping below and assert every resulting (state, reason) pair is
# declared in sv2.TRANSITIONS — an undeclared pair is rejected silently and
# strands the turn until the reaper.
TERMINATION_ROUTED_STATES: tuple[sv2.SessionStateV2, ...] = (
    sv2.SessionStateV2.PROCESSING,
    sv2.SessionStateV2.PAUSE_REQUESTED,
)

# agent.py's termination_reason string → the v2 (reason, TerminationReason)
# pair the FINALIZING edge carries. Module-level for the same reason as
# TERMINATION_ROUTED_STATES: the test enumerates it.
TERMINATION_TO_V2: dict[str, tuple[str, sv2.TerminationReason]] = {
    "complete": ("loop-complete", sv2.TerminationReason.COMPLETE),
    "round_ceiling": ("round-ceiling", sv2.TerminationReason.ROUND_CEILING),
    # The stuck detector force-breaking a repetition loop is its own wall:
    # it fires at any round number, so it must not be logged as the round
    # budget running out.
    "stuck_loop": ("stuck-loop", sv2.TerminationReason.STUCK_LOOP),
    "compaction_failed": ("compaction-failed", sv2.TerminationReason.COMPACTION_FAILED),
    # agent.py uses `return` (not `raise`) for stream/failover errors, so no
    # exception propagates to _run_agent_safe's except block. The finally's
    # PROCESSING branch uses this mapping — without "error" here it would
    # fall through to the default and log the turn as "loop-complete/complete".
    "error": ("agent-error", sv2.TerminationReason.ERROR),
    # Soft-land for LLM session-time budget exhaustion. Treat as a clean
    # transition (loop-complete) so the turn ends in IDLE_READY rather
    # than going through the error path, but record BUDGET_EXHAUSTED in
    # the state log so post-mortem queries can distinguish "agent ran
    # out of LLM time mid-turn" from a genuine "complete" outcome.
    "budget_exhausted": ("loop-complete", sv2.TerminationReason.BUDGET_EXHAUSTED),
    # The model spent its whole output budget on reasoning twice and wrote no
    # answer. The v2 enum has no value of its own for it; the nearest durable
    # class is a spent budget, and the in-memory reason keeps the exact name.
    "reasoning_cap": ("loop-complete", sv2.TerminationReason.BUDGET_EXHAUSTED),
}


def finalize_failure_reason(current: sv2.SessionStateV2) -> str:
    """The reason _run_agent_safe uses when turn finalization itself raised.

    Whatever state finalization died in has to reach IDLE_READY or the
    session is stranded with no post hooks and a hidden cancel control.
    FINALIZING has its own named reason; every other state borrows the
    reaper's. A function rather than an inline conditional so the regression
    test can run every state through it and check the edge is declared —
    CANCELLING was not, and a cancel that raced the finally stalled there.
    """
    return "finalize-error" if current is sv2.SessionStateV2.FINALIZING else "reaper-unstick"


def _map_termination_to_v2_reason(tr: str | None) -> tuple[str, sv2.TerminationReason]:
    """Translate agent.py's legacy termination_reason string into a v2
    (reason, TerminationReason) pair for the PROCESSING → FINALIZING edge."""
    mapping = TERMINATION_TO_V2
    key = tr or "complete"
    if key not in mapping:
        # A termination reason added in agent.py but not mapped here would
        # silently log the turn as a clean "complete" — make the drift loud.
        logger.warning(
            "Unknown termination_reason %r — defaulting to loop-complete/complete; update _map_termination_to_v2_reason",
            tr,
        )
    return mapping.get(key, ("loop-complete", sv2.TerminationReason.COMPLETE))


# The fixed head of every synthetic worker-resume message. Single source:
# _build_resume_message writes it, and _run_agent_safe's scout-reuse check
# reads it to recognize a Gap-1 resume (parent already idle when the workers
# finished, so the resume enters as an ordinary "prompt-arrived" turn).
_WORKER_RESUME_PREFIX = "[Watched workers have completed"
# The fixed head of the note queued when a worker wait times out.
_WORKER_TIMEOUT_PREFIX = "[Worker wait timed out"


def _merge_tool_summary(into: dict, add: dict) -> dict:
    """Merge one tool summary into another: counters add, preview lists
    unite (order kept), nested dicts merge. Copes with summaries that lack
    newer keys on either side."""
    for name, entry in (add or {}).items():
        if not isinstance(entry, dict):
            continue
        dst = into.setdefault(name, {})
        for key, val in entry.items():
            cur = dst.get(key)
            if isinstance(val, bool):
                dst[key] = bool(cur) or val
            elif isinstance(val, (int, float)):
                dst[key] = (cur if isinstance(cur, (int, float)) and not isinstance(cur, bool) else 0) + val
            elif isinstance(val, list):
                merged = list(cur) if isinstance(cur, list) else []
                merged.extend(v for v in val if v not in merged)
                dst[key] = merged
            elif isinstance(val, dict):
                dst[key] = {**(cur if isinstance(cur, dict) else {}), **copy.deepcopy(val)}
            elif cur is None:
                dst[key] = copy.deepcopy(val)
    return into


def _park_leg(session: AgentSession) -> None:
    """Fold a leg that just parked into the session's parked record."""
    turn = session.turn
    session._parked_tools = _merge_tool_summary(session._parked_tools or {}, copy.deepcopy(turn.tool_summary))
    session._parked_attempts = list(session._parked_attempts or []) + copy.deepcopy(turn.tool_summary_attempts)
    if session._parked_root_msg_id is None:
        session._parked_root_msg_id = getattr(turn, "root_msg_id", None) or session.current_turn_user_msg_id
    session._parked_legs = int(session._parked_legs or 0) + int(getattr(turn, "legs", 1) or 1)


def _clear_parked(session: AgentSession) -> None:
    session._parked_tools = {}
    session._parked_attempts = []
    session._parked_root_msg_id = None
    session._parked_legs = 0


def _next_turn_state(session: AgentSession, *, continues_parked: bool = False) -> TurnState:
    """The TurnState for the turn about to start on this session.

    Fresh, unless `continues_parked`: the turn continues a task whose
    earlier legs parked (ask_user, await_workers with suspend) and wrote no
    outcome row. Then their tool record moves into this turn, so the row
    written when the task finishes covers every leg, and the parked record
    is cleared so no later turn inherits it again. Only _run_agent_safe
    passes it, from the start state and message; it no longer reads the
    state, so a parent moved to IDLE_READY by the worker timeout still
    carries its legs, and an interjection does not take them.
    """
    fresh = TurnState()
    if not continues_parked:
        return fresh
    legs = int(getattr(session, "_parked_legs", 0) or 0)
    if legs <= 0:
        return fresh
    fresh.tool_summary = copy.deepcopy(session._parked_tools or {})
    fresh.tool_summary_attempts = copy.deepcopy(session._parked_attempts or [])
    fresh.root_msg_id = session._parked_root_msg_id
    fresh.legs = legs + 1
    _clear_parked(session)
    return fresh


def _resident_worker_settled(w) -> bool:
    """True when an in-memory worker ran a turn (or failed at spawn) and has
    settled back to IDLE_READY. A just-spawned worker is IDLE_READY too, so
    a turn id, an error or a termination reason is what tells them apart."""
    try:
        if sv2._current_state(w) is not sv2.SessionStateV2.IDLE_READY:
            return False
    except Exception:
        return False
    return getattr(w, "_turn_id", 0) > 0 or bool(w.error) or bool(w.termination_reason)


def _mark_finished_watch(parent: AgentSession, ids) -> None:
    """Record watched workers as finished, with the time they finished."""
    now = time.time()
    at = parent.__dict__.setdefault("_finished_watch_at", {})
    for wid in ids:
        parent._finished_watch_ids.add(wid)
        at[wid] = now


# How long a purge's claim on a worker's completion stands. The callback it
# pre-empts runs at the end of the worker's own finalize, seconds later.
_PURGED_WATCH_TTL_S = 300.0


def _mark_purged_watch(parent: AgentSession, workers) -> None:
    """Note settled, still-resident workers a purge removed from the watch set.

    Their completion callback has not run yet (or already ran); when it
    does, it finds them unwatched. See _purge_claimed."""
    at = parent.__dict__.setdefault("_purged_watch_at", {})
    now = time.monotonic()
    for w in workers:
        if w is not None:
            at[w.session_id] = now


def _purge_claimed(parent: AgentSession, worker_id: str) -> bool:
    """True when a purge already counted this worker's completion.

    Consumes the claim. Whoever purged the worker marked it finished and
    fired the resume if the set emptied, so a second one would repeat it."""
    at = getattr(parent, "_purged_watch_at", None)
    if not at:
        return False
    stamped = at.pop(worker_id, None)
    now = time.monotonic()
    for wid in [w for w, t in at.items() if now - t > _PURGED_WATCH_TTL_S]:
        at.pop(wid, None)
    return stamped is not None and now - stamped <= _PURGED_WATCH_TTL_S


def _consume_finished_watch(parent: AgentSession, ids) -> None:
    parent._finished_watch_ids.difference_update(ids)
    at = getattr(parent, "_finished_watch_at", None)
    if at:
        for wid in ids:
            at.pop(wid, None)


def _clear_finished_watch(parent: AgentSession) -> None:
    parent._finished_watch_ids.clear()
    at = getattr(parent, "_finished_watch_at", None)
    if at:
        at.clear()


def _iso_to_epoch(value) -> float | None:
    if not value:
        return None
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _slot_wait_seconds(session_id: str) -> float:
    """Seconds this session has been queued for an LLM slot (0.0 if none).

    Wraps core.llm.client.slot_wait_seconds, which may not exist yet in
    every build; a missing meter reads as "not waiting"."""
    try:
        from core.llm.client import slot_wait_seconds
    except ImportError:
        return 0.0
    try:
        return float(slot_wait_seconds(session_id) or 0.0)
    except Exception:
        return 0.0


# Backpressure: the most prompts one session queues behind a running turn.
MAX_PENDING_MESSAGES = 50

# A parked parent gives up on its workers when no watched worker has made
# progress for this long (see worker_stall_seconds). Independent of the
# reaper's idle limit.
WORKER_STALL_S = 3600


def worker_stall_seconds(w) -> float:
    """How long a resident worker has gone without progress.

    0 while it has a live subprocess or is queued for an LLM slot: both are
    progress the session's activity clock does not see. Otherwise the
    session's idle time."""
    try:
        if any(p.poll() is None for p in w.all_processes()):
            return 0.0
    except Exception:
        pass
    if _slot_wait_seconds(w.session_id) > 0:
        return 0.0
    return max(0.0, w.idle_seconds)


# Hard bound on one AWAITING_WORKERS park. The only thing that frees a parent
# whose worker keeps a live child process (an RLM run, a long command).
WORKER_WAIT_CEILING_S = 24 * 3600


def _worker_wait_ceiling() -> float:
    """Hard bound on one AWAITING_WORKERS park, whatever the workers do."""
    return WORKER_WAIT_CEILING_S


def _is_worker_resume(entry) -> bool:
    """True for a queued synthetic worker-resume message (never persisted)."""
    e = PendingMessage.coerce(entry)
    return e.msg_id is None and str(e.message or "").startswith(_WORKER_RESUME_PREFIX)


def _is_worker_timeout(entry) -> bool:
    """True for a queued synthetic worker-timeout note (never persisted)."""
    e = PendingMessage.coerce(entry)
    return e.msg_id is None and str(e.message or "").startswith(_WORKER_TIMEOUT_PREFIX)


def _is_harness_timeout_row(row: dict) -> bool:
    """True for a stored worker-timeout note the harness injected into a turn."""
    if not str(row.get("content") or "").startswith(_WORKER_TIMEOUT_PREFIX):
        return False
    try:
        meta = json.loads(row.get("metadata") or "{}") or {}
    except (TypeError, ValueError):
        return False
    return isinstance(meta, dict) and meta.get("origin") == "harness"


def _apply_space_fields(session: AgentSession, space_id: str | None) -> None:
    """Set space_id + workspace_home on a session object (create AND
    rehydrate must both run this, or a restart strips space behavior).
    A vanished space (row deleted while the session survived a detach
    race) degrades to no-space rather than failing the hydrate."""
    if not space_id:
        return
    session.space_id = space_id
    try:
        from core import spaces as _spaces

        space = _spaces.get_space(space_id)
        if space is not None:
            home = _spaces.space_workspace_home(space)
            home.mkdir(parents=True, exist_ok=True)
            session.workspace_home = str(home)
    except Exception as e:
        logger.warning("workspace_home setup failed for space %s: %s", space_id, e)


def _apply_incognito_fields(session: AgentSession, incognito_root: str | None) -> None:
    """Set incognito_root and the folder override on a session object. Create
    AND rehydrate both run this: the override is not stored, and a session
    that came back without it would write into the shared workspace.

    A failure here is raised, not logged. An incognito session that cannot
    get its folder must not run at all.
    """
    if not incognito_root:
        return
    from core import incognito as _incognito

    session.incognito_root = incognito_root
    _incognito.remember_id(session.session_id)
    _incognito.remember_id(incognito_root)
    session.workspace_override = str(_incognito.ensure_dirs(incognito_root))
    # A space is a shared folder, kernel and memory route. Incognito sessions
    # are never in one; the create API refuses the pair.
    session.workspace_home = None


def _durable_termination(session_id: str) -> str | None:
    """How this session's last turn ended, from the state log.

    The in-memory field is the fresh source while a session is resident; this
    is the answer after a reap or a restart, and the two must agree or a capped
    worker reads as a clean one.
    """
    try:
        recent = db.recent_termination_reasons(session_id, 1)
        return recent[0] if recent else None
    except Exception as e:
        logger.debug("durable termination lookup failed for %s: %s", session_id, e)
        return None


def _restore_worker_goal(worker_id: str, row: dict) -> int | None:
    """The goal a rehydrated worker inherited at spawn, or None.

    Two sources, in order of how much they prove:

      1. The worker's own token_usage rows. A worker bills its inherited goal
         directly, so a row carrying a goal_id IS the attribution — nothing
         infers anything.
      2. Failing that (a worker that had not spent yet), the parent's currently
         active goal — but ONLY when that goal already existed when the worker
         was created. A parent that finished one objective and started another
         must not have the new one charged retroactively to old work.
    """
    try:
        goal_id = db.inherited_goal_id(worker_id)
        if goal_id is not None:
            return goal_id
    except Exception as e:
        logger.debug("inherited_goal_id lookup failed for %s: %s", worker_id, e)
    parent_id = row.get("parent_session_id")
    if not parent_id:
        return None
    try:
        goal = db.get_active_goal(parent_id)
        if not goal:
            return None
        # session_goals stamps started_at, not created_at. An unstamped goal
        # cannot prove it predates the worker, so it does not get the benefit
        # of the doubt.
        started = goal.get("started_at") or ""
        created = row.get("created_at") or ""
        if started and created and started <= created:
            return goal.get("id")
    except Exception as e:
        logger.debug("parent goal lookup failed for %s: %s", worker_id, e)
    return None


def kill_session_processes(session, *, kill_after: float = 3.0) -> int:
    """SIGTERM every tracked subprocess group for this session, SIGKILL the
    survivors after `kill_after` seconds. Returns how many were signalled.

    Cancel is session-wide: concurrent bash calls each register their own
    process, and cancelling the session must not leave the others running.
    The escalation matters for children that ignore TERM (or sit in D
    state) — without it the tool thread stayed blocked until the tool's own
    timeout while the "cancelled" session looked idle.
    """
    import os
    import signal
    import threading

    procs = [p for p in session.all_processes() if p is not None and p.poll() is None]
    for proc in procs:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    session._active_processes.clear()
    if procs and kill_after > 0:

        def _escalate():
            for proc in procs:
                if proc.poll() is None:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (OSError, ProcessLookupError):
                        pass

        threading.Timer(kill_after, _escalate, ()).start()
    return len(procs)


class SessionManager:
    """Manages in-memory session state and routes prompts to the agent loop."""

    def __init__(self):
        self._sessions: dict[str, AgentSession] = {}
        # Set by lifespan shutdown before agent tasks are cancelled: the
        # cascade fires _on_watched_worker_done -> _resume_from_workers ->
        # _process_pending, which used to start a fresh turn against a
        # closing LLM client and leave a phantom SCOUTING row for boot.
        self.shutting_down = False
        self._agent_runner: Callable | None = None  # set by agent module on init
        self._global_subscribers: list[asyncio.Queue] = []  # global notification listeners
        # Strong refs for detached recovery tasks — see _spawn_detached.
        self._detached_tasks: set[asyncio.Task] = set()
        # Admitted-but-not-yet-started executions, per session, keyed by the
        # queued message's row id. A queued cron job's options and its outcome
        # handle live here until _process_pending pops the entry that owns
        # them — or until the queue is cancelled or drained without them.
        self._pending_execs: dict[str, dict[int, TurnExecution]] = {}
        # The execution whose options are currently applied to each session,
        # carrying the session-level values it displaced so they can be put
        # back rather than nulled.
        self._active_exec: dict[str, _AppliedExec] = {}
        # Every live turn task, not just the one session.task happens to point
        # at. Shutdown drains this: session.task is overwritten by the next
        # turn, so a snapshot taken from it misses anything admitted since.
        self._live_turn_tasks: set[asyncio.Task] = set()

    def _spawn_detached(self, coro, label: str) -> asyncio.Task:
        """Schedule a fire-and-forget task, retaining a reference to it.

        asyncio holds only a WEAK reference to a running task, so a bare
        create_task() whose result is discarded can be garbage-collected
        mid-flight. An exception inside one is also never retrieved: it
        surfaces at most as an "exception was never retrieved" warning at
        interpreter exit, long after the fact.

        Every caller here is a recovery path — draining the queue after a
        reaper unstick, resuming a parent whose watch-set just emptied — so
        a silent failure leaves a session idle on queued work until the next
        5-minute reaper tick happens to notice, with nothing in the log to
        explain the pause. Mirrors MaintenanceRunner.track_task.
        """
        task = asyncio.create_task(coro)
        self._detached_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._detached_tasks.discard(t)
            if t.cancelled():
                logger.debug("Detached task %s cancelled", label)
                return
            exc = t.exception()
            if exc is not None:
                logger.error("Detached task %s failed: %s", label, exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    # ------------------------------------------------------------------
    # Admission gate, turn registry, per-turn execution options
    # ------------------------------------------------------------------

    def close_admission(self, reason: str = "shutdown") -> None:
        """Refuse every new turn from here on.

        Called BEFORE the shutdown drain takes its snapshot. The flag used to
        go up at the same point but only guarded the pending dispatch and the
        worker resume — prompt() itself never read it, so a cron fire
        landing in the window between the snapshot and the loop
        stopping created a brand new agent task that the drain had already
        walked past. Producers that live on tool threads (orchestration's
        message_worker / resume_worker, which reach the loop through
        run_coroutine_threadsafe) are never cancelled by shutdown at all, so
        the gate has to be inside prompt() to cover them.
        """
        self.shutting_down = True
        logger.info("Session admission closed (%s)", reason)

    def _start_turn_task(self, session: AgentSession, coro) -> asyncio.Task:
        """Create a turn task and register it for the shutdown drain."""
        task = asyncio.create_task(coro)
        self._live_turn_tasks.add(task)
        task.add_done_callback(self._live_turn_tasks.discard)
        return task

    def live_turn_tasks(self) -> list[asyncio.Task]:
        return [t for t in self._live_turn_tasks if not t.done()]

    async def drain_turns(self, timeout: float = 5.0) -> int:
        """Cancel and await every live turn, re-collecting until none are left.

        Admission must already be closed, or this races the producers it is
        trying to outlive. Re-collecting is what makes it a drain rather than
        a snapshot: a dispatch that was past the gate and mid-persist when
        admission closed still creates its task, and that task has to be
        awaited before the LLM client, the MCP bridge and the browser go away.
        Returns the number of distinct tasks it cancelled.
        """
        if not self.shutting_down:
            raise RuntimeError("close_admission() must run before drain_turns()")
        deadline = time.monotonic() + timeout
        seen: set[asyncio.Task] = set()
        while True:
            live = self.live_turn_tasks()
            # Belt and braces: a turn task created by something that bypassed
            # _start_turn_task is still reachable through the session.
            for sid in self.active_session_ids():
                sess = self.get(sid)
                task = getattr(sess, "task", None) if sess is not None else None
                if task is not None and not task.done() and task not in live:
                    live.append(task)
            if not live:
                return len(seen)
            seen.update(live)
            for task in live:
                task.cancel()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("%d agent task(s) still running at the drain deadline", len(live))
                return len(seen)
            try:
                await asyncio.wait_for(asyncio.gather(*live, return_exceptions=True), timeout=remaining)
            except asyncio.TimeoutError:
                logger.warning("%d agent task(s) did not stop within the drain window", len(live))
                return len(seen)

    def _reject_admission(
        self,
        execution: TurnExecution,
        session: AgentSession | None,
        session_id: str,
        reason: str,
    ) -> Admission:
        """Refuse a message and settle its handle so the caller sees why."""
        execution.settle(EXEC_REJECTED, error=reason)
        if session is not None:
            session.emit_event({"type": "session.prompt_rejected", "reason": reason})
        logger.info("Session %s prompt rejected: %s", session_id[:12], reason)
        return Admission(ADMIT_REJECTED, session_id, execution, reason=reason)

    def _register_pending_exec(self, session_id: str, msg_id: int | None, execution: TurnExecution) -> None:
        """Park an execution against the queued row that will eventually run it."""
        if msg_id is None:
            return
        execution.msg_id = msg_id
        self._pending_execs.setdefault(session_id, {})[msg_id] = execution

    def _take_pending_exec(self, session_id: str, msg_id: int | None) -> TurnExecution | None:
        by_id = self._pending_execs.get(session_id)
        if not by_id or msg_id is None:
            return None
        found = by_id.pop(msg_id, None)
        if not by_id:
            self._pending_execs.pop(session_id, None)
        return found

    def _reap_pending_execs(
        self,
        session: AgentSession,
        *,
        result: str = EXEC_DROPPED,
        error: str | None = None,
        msg_ids: list | None = None,
    ) -> None:
        """Settle executions whose queue entry is gone without having run.

        A queued message can leave the deque without a turn: the user cancels,
        a continuation is refused at dispatch, the pending-message endpoint
        removes it. Each of those is a terminal outcome for whoever admitted
        the work — leaving the handle unsettled would hang a waiting caller
        and, for cron, leave the run row reading 'running' forever.
        """
        by_id = self._pending_execs.get(session.session_id)
        if not by_id:
            return
        if msg_ids is None:
            queued: set[int] = set()
            for raw in session.pending_messages:
                try:
                    entry = PendingMessage.coerce(raw)
                except Exception:
                    continue
                if entry.msg_id is not None:
                    queued.add(entry.msg_id)
            msg_ids = [m for m in list(by_id) if m not in queued]
        for msg_id in list(msg_ids):
            if msg_id is None:
                continue
            found = by_id.pop(msg_id, None)
            if found is not None and found.settle(result, error=error):
                logger.info(
                    "Session %s: queued execution for msg %s settled as %s",
                    session.session_id[:12],
                    msg_id,
                    result,
                )
        if not by_id:
            self._pending_execs.pop(session.session_id, None)

    def _apply_execution(self, session: AgentSession, execution: TurnExecution | None) -> None:
        """Put one turn's execution options on the session, saving what they displace.

        Self-healing: a predecessor that left through one of _finalize_turn's
        early returns is released here first, so the baseline this turn saves
        is the session's own configuration and never the previous turn's pin.
        """
        sid = session.session_id
        stale = self._active_exec.pop(sid, None)
        if stale is not None:
            self._restore_session_settings(session, stale)
        if execution is None or execution.options is None or execution.options.is_empty():
            return
        opts = execution.options
        applied = _AppliedExec(
            execution,
            session.model_override,
            session.tool_allowlist,
            session.context_budget_override,
        )
        if opts.model:
            session.model_override = opts.model
        if opts.tool_allowlist:
            session.tool_allowlist = opts.tool_allowlist
        if opts.context_budget:
            session.context_budget_override = opts.context_budget
        self._active_exec[sid] = applied
        logger.info(
            "Session %s: turn running under %s options (model=%s, tools=%s)",
            sid[:12],
            execution.origin,
            opts.model or "session default",
            len(opts.tool_allowlist) if opts.tool_allowlist else "unrestricted",
        )

    def _release_execution(self, session: AgentSession, execution: TurnExecution | None) -> None:
        """Lift this turn's options, if they are still the ones in force."""
        if execution is None:
            return
        applied = self._active_exec.get(session.session_id)
        if applied is None or applied.execution is not execution:
            return  # a later turn already took over and saved its own baseline
        del self._active_exec[session.session_id]
        self._restore_session_settings(session, applied)

    def _restore_session_settings(self, session: AgentSession, applied: _AppliedExec) -> None:
        """Put back exactly the fields this execution overwrote.

        Assignment, not deletion: the old cleanup set model_override and
        tool_allowlist to None, which threw away a user's pinned model (the
        API sets it in memory only, so nothing restores it) and stripped a
        worker kind's confinement until the session was rehydrated from disk.
        """
        opts = applied.execution.options
        if opts is None:
            return
        if opts.model:
            session.model_override = applied.model_override
        if opts.tool_allowlist:
            session.tool_allowlist = applied.tool_allowlist
        if opts.context_budget:
            session.context_budget_override = applied.context_budget_override

    def _turn_in_flight(self, session: AgentSession) -> bool:
        """True when a live turn other than the caller's own owns this session.

        One turn per session is enforced nowhere by the state value alone:
        _finalize_turn transitions to IDLE_READY and then awaits several times
        before draining the queue, and ask_user parks a session in
        AWAITING_USER while its task is still settling post-hooks. A dispatcher
        that only reads the state can therefore start a second _run_agent_safe
        on a session whose first turn is still writing to the same transcript —
        both would call _finalize_turn, and session.task would point at only
        one of them, leaving the other un-cancellable through the API.

        The current-task comparison keeps the legitimate re-entry working:
        _finalize_turn drains the queue from inside the very task that owns
        session.task, and that dispatch must still be allowed.
        """
        task = session.task
        if task is None or task.done():
            return False
        try:
            return task is not asyncio.current_task()
        except RuntimeError:
            return True

    async def _dispatch_after_turn(
        self,
        session: AgentSession,
        task: asyncio.Task,
        ready_states: tuple,
    ) -> None:
        """Drain the queue once `task` — the turn that was in flight — is done.

        Callers that would have dispatched immediately queue instead when
        _turn_in_flight says a turn is still settling. A turn ending in
        IDLE_READY drains the queue itself, but one parked in AWAITING_USER or
        AWAITING_WORKERS never reaches that state, so the queued message (an
        ask_user answer, a worker-synthesis resume) would sit there
        indefinitely. Waiting on the task rather than awaiting it directly
        keeps a cancelled or failed turn from propagating into this one.
        """
        await asyncio.wait({task})
        await self._process_pending(session, ready_states=ready_states)

    def set_agent_runner(self, runner: Callable[..., Awaitable]) -> None:
        """Register the agent loop function. Called once at startup."""
        self._agent_runner = runner

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def get_or_create(self, session_id: str) -> AgentSession:
        """Get existing in-memory session or create from DB.

        Restores `_state_v2` and `_watched_worker_ids` from the DB row so
        a restart can resume sessions suspended in AWAITING_WORKERS."""
        if session_id in self._sessions:
            return self._sessions[session_id]

        db_session = db.get_session(session_id)
        if not db_session:
            raise ValueError(f"Session {session_id} not found in database")

        session = AgentSession(
            session_id=session_id,
            session_type=db_session.get("session_type", "normal"),
            parent_session_id=db_session.get("parent_session_id"),
        )
        _apply_space_fields(session, db_session.get("space_id"))
        _apply_incognito_fields(session, db_session.get("incognito_root"))

        # Restore the persisted state (migration v16+). A row written before
        # v16, or one carrying a value this build no longer knows, hydrates at
        # the AgentSession default of IDLE_READY.
        persisted_v2 = db_session.get("state_v2")
        if persisted_v2:
            try:
                session._state_v2 = sv2.SessionStateV2(persisted_v2)
            except ValueError:
                logger.warning(
                    "Unknown state_v2 value %r for session %s; defaulting to IDLE_READY",
                    persisted_v2,
                    session_id,
                )

        # Restore _turn_id from state_log so post-restart code that uses
        # `_turn_id > 0` as a "has started" signal still works. Without
        # this, reconcile_awaiting_workers can't tell completed workers
        # apart from never-started ones after rehydrate.
        try:
            session._turn_id = db.latest_turn_id(session_id)
        except Exception as e:
            logger.debug("latest_turn_id lookup failed for %s: %s", session_id, e)

        # Restore watch-set if persisted.
        watched_json = db_session.get("watched_worker_ids") or "[]"
        try:
            import json as _json

            ids = _json.loads(watched_json)
            if isinstance(ids, list):
                session._watched_worker_ids = set(ids)
        except (ValueError, TypeError) as e:
            logger.warning("Could not parse watched_worker_ids for %s: %s", session_id, e)

        # Restore a worker's persisted identity (migration v31): its pinned
        # model and its typed kind's exclusive tool allowlist. Without this a
        # rehydrated worker (restart, reap, resume_worker) silently ran on the
        # default model with the full tool surface — the kind's confinement
        # evaporated exactly when nobody was watching.
        session.model_override = db_session.get("model_override") or None
        session.reasoning_effort = db_session.get("reasoning_effort") or None
        if session.session_type == "worker":
            _kind_name = db_session.get("worker_kind")
            if _kind_name:
                try:
                    from core.extensions.orchestration.kinds import resolve_kind

                    _kind = resolve_kind(_kind_name)
                    if _kind is not None and _kind.tool_allowlist:
                        session.tool_allowlist = frozenset(_kind.tool_allowlist)
                except Exception as e:
                    logger.warning("Worker kind restore failed for %s: %s", session_id, e)

            # Terminal metadata (H09). The in-memory field dies with the
            # process, and every consumer downstream — the cap warning in
            # get_worker_result, the resume manifest, check_workers — reads it.
            # A round-capped worker that hydrates with None reads as a clean
            # one, and the parent is the one who pays for believing it.
            try:
                _recent = db.recent_termination_reasons(session_id, 1)
                if _recent:
                    session.termination_reason = _recent[0]
            except Exception as e:
                logger.debug("termination_reason restore failed for %s: %s", session_id, e)

            # Goal attribution. Workers never re-resolve a goal of their own
            # (they own none); they carry the one inherited at spawn, and it is
            # what the budget check shipped in b257532 guards on. Restore it
            # from the rows the spend was actually billed to.
            session.active_goal_id = _restore_worker_goal(session_id, db_session)
        else:
            # Which children this session owns is durable in
            # sessions.parent_session_id; worker_ids was only ever a cache of
            # it, and hydration used to leave that cache empty while telling
            # the parent to collect "every worker listed above".
            try:
                session.worker_ids = db.worker_child_ids(session_id)
            except Exception as e:
                logger.warning("Worker inventory restore failed for %s: %s", session_id, e)

        self._sessions[session_id] = session
        return session

    def worker_inventory(self, session: AgentSession) -> list[str]:
        """This session's worker children — memory first, durable rows behind.

        Read-only by design: `worker_ids` is mutated only on the event loop
        (spawn_worker marshals its append there), so the tool-thread and
        to_thread callers that need the full list take a copy instead of
        writing to it.
        """
        ids = list(session.worker_ids)
        try:
            for wid in db.worker_child_ids(session.session_id):
                if wid not in ids:
                    ids.append(wid)
        except Exception as e:
            logger.debug("worker inventory sweep failed for %s: %s", session.session_id, e)
        return ids

    async def reconcile_awaiting_workers(self) -> int:
        """Boot-time sweep: hydrate every session persisted in
        AWAITING_WORKERS and resume any whose watched workers already
        finished while the server was down.

        Returns the number of sessions resumed. Sessions whose workers
        are still running stay in AWAITING_WORKERS — the reaper's
        existing safety net + worker-timeout backstop will catch them.
        """
        try:
            rows = db.get_sessions_in_state_v2(
                sv2.SessionStateV2.AWAITING_WORKERS.value,
            )
        except Exception as e:
            logger.error("reconcile_awaiting_workers: DB sweep failed: %s", e)
            return 0
        resumed = 0
        for row in rows:
            sid = row["id"]
            try:
                parent = self.get_or_create(sid)
            except ValueError:
                continue  # row was deleted between sweep and hydrate
            watched = set(parent._watched_worker_ids)
            if not watched:
                # Boot reconcile finds an AWAITING_WORKERS session with an
                # empty watch-set — broken state. Push to IDLE_READY.
                logger.warning(
                    "Boot reconcile: %s in AWAITING_WORKERS with empty watch-set; force-resuming",
                    sid,
                )
                try:
                    sv2.transition(parent, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                except Exception as _e:
                    logger.error("reconcile force-resume failed: %s", _e)
                continue
            # Check whether any of the watched workers already finished.
            stale: set[str] = set()
            for wid in list(watched):
                # Worker may not be in memory after restart — hydrate it.
                try:
                    w = self.get_or_create(wid)
                except ValueError:
                    stale.add(wid)  # worker deleted while server was down
                    continue
                w_v2 = sv2._current_state(w)
                has_started = w.task is not None or getattr(w, "_turn_id", 0) > 0
                task_alive = w.task is not None and not w.task.done()
                if w_v2 is sv2.SessionStateV2.IDLE_READY:
                    if has_started or w.error or w.termination_reason:
                        stale.add(wid)
                elif not task_alive:
                    # A child persisted mid-turn with no task: the process died
                    # inside its turn. It is neither running nor finished, so
                    # the old sweep left it in the watch-set and the parent sat
                    # in AWAITING_WORKERS until the reaper's thirty-minute net.
                    # Classify the wreck and let the parent synthesize what
                    # actually exists.
                    logger.info(
                        "Boot reconcile: worker %s was interrupted mid-%s; releasing it",
                        wid[:12],
                        w_v2.value,
                    )
                    try:
                        sv2.transition(
                            w,
                            sv2.SessionStateV2.IDLE_READY,
                            "reaper-unstick",
                            termination_reason=sv2.TerminationReason.INTERRUPTED,
                        )
                    except Exception as _e:
                        logger.error("reconcile interrupted-child reset failed for %s: %s", wid, _e)
                    w.termination_reason = sv2.TerminationReason.INTERRUPTED.value
                    stale.add(wid)
            if stale:
                watched -= stale
                parent._watched_worker_ids = watched
                self._persist_watched(parent)
                logger.info(
                    "Boot reconcile: purged %d completed/missing worker(s) from %s's watch-set",
                    len(stale),
                    sid,
                )
            if not watched:
                logger.info(
                    "Boot reconcile: all watched workers for %s have completed; resuming",
                    sid,
                )
                try:
                    await self._resume_from_workers(parent)
                    resumed += 1
                except Exception as e:
                    logger.error("reconcile resume failed for %s: %s", sid, e)
        return resumed

    async def reconcile_processing_sessions(self) -> int:
        """Boot-time sweep: find sessions persisted in PROCESSING and reset to IDLE_READY.

        Any session in PROCESSING at startup has a dead agent task (the server
        restarted before the turn could complete). Reset them immediately so users
        can re-prompt rather than waiting up to 5 minutes for the reaper to fire.
        Mirrors reconcile_awaiting_workers() which handles the AWAITING_WORKERS case.
        Returns the count of sessions reset.
        """
        try:
            rows = db.get_sessions_in_state_v2(sv2.SessionStateV2.PROCESSING.value)
        except Exception as e:
            logger.error("reconcile_processing_sessions: DB sweep failed: %s", e)
            return 0
        # Also catch sessions where state_v2 was never persisted (server crashed
        # before the DB write completed) but legacy state='processing' was written.
        try:
            legacy_rows = db.get_sessions_in_legacy_processing_only()
            seen = {r["id"] for r in rows}
            rows = rows + [r for r in legacy_rows if r["id"] not in seen]
        except Exception:
            pass  # best-effort; the state_v2 sweep is the primary path

        reset = 0
        for row in rows:
            sid = row["id"]
            try:
                session = self.get_or_create(sid)
            except ValueError:
                continue
            current = sv2._current_state(session)
            is_legacy_null = row.get("state_v2") in (None, "")

            if current is sv2.SessionStateV2.PROCESSING:
                # Normal v2 path: state_v2='processing' was persisted and restored.
                logger.warning("Boot reconcile: resetting stuck PROCESSING session %s", sid[:12])
                try:
                    sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                except Exception as _e:
                    logger.error("reconcile_processing reset failed for %s: %s", sid, _e)
                    continue
            elif is_legacy_null and current is sv2.SessionStateV2.IDLE_READY:
                # Legacy path: state_v2 was NULL (crash before the v2 column was
                # written). get_or_create already defaults to IDLE_READY in memory
                # (correct end state), but the DB still has state='processing'.
                # Fix the stale DB row so subsequent restarts don't re-detect it.
                logger.warning(
                    "Boot reconcile: fixing stale legacy processing state for session %s (state_v2 was NULL)",
                    sid[:12],
                )
                try:
                    db.set_session_state_v2(sid, sv2.SessionStateV2.IDLE_READY.value)
                except Exception as _e:
                    logger.error("reconcile_processing legacy fix failed for %s: %s", sid, _e)
                    continue
            else:
                continue  # already recovered or in an unexpected state

            session.emit_event(
                {
                    "type": "system",
                    "content": (
                        "Session was stuck in processing (server restarted) and has been reset. "
                        "You can send a new message."
                    ),
                }
            )
            reset += 1
        return reset

    async def reconcile_interrupted_sessions(self) -> int:
        """Boot-time sweep for the remaining non-terminal v2 states.

        reconcile_processing_sessions/reconcile_awaiting_workers cover
        PROCESSING and AWAITING_WORKERS, but a crash during scout,
        compaction, cancel, pause, or finalize persists those states too.
        No asyncio task survives a restart, so resetting to IDLE_READY is
        always safe — without this, a new prompt queues behind a phantom
        turn (or is rejected for CANCELLING) until the reaper's 5-minute
        cadence catches up, 5-15 minutes of silent unresponsiveness.

        AWAITING_USER is deliberately NOT swept: a pending question
        legitimately survives restarts and the /answer endpoint
        transitions it out.
        """
        # Per-state reason that the transition table accepts toward IDLE_READY.
        sweep: list[tuple[sv2.SessionStateV2, str]] = [
            (sv2.SessionStateV2.SCOUTING, "reaper-unstick"),
            (sv2.SessionStateV2.PAUSE_REQUESTED, "reaper-unstick"),
            (sv2.SessionStateV2.PAUSED, "reaper-unstick"),
            (sv2.SessionStateV2.CANCELLING, "cancel-timeout"),
            (sv2.SessionStateV2.FINALIZING, "finalize-error"),
            (sv2.SessionStateV2.COMPACTING, "compaction-failed"),  # routes via FINALIZING
        ]
        reset = 0
        for target_state, reason in sweep:
            try:
                rows = db.get_sessions_in_state_v2(target_state.value)
            except Exception as e:
                logger.error("reconcile_interrupted: DB sweep failed for %s: %s", target_state.value, e)
                continue
            for row in rows:
                sid = row["id"]
                try:
                    session = self.get_or_create(sid)
                except ValueError:
                    continue
                if sv2._current_state(session) is not target_state:
                    continue  # already recovered
                logger.warning(
                    "Boot reconcile: resetting stuck %s session %s",
                    target_state.value,
                    sid[:12],
                )
                try:
                    session.cancel_requested = False
                    session.pause_event.set()  # IDLE_READY invariant; no task exists to wake
                    if reason == "compaction-failed":
                        sv2.transition(
                            session,
                            sv2.SessionStateV2.FINALIZING,
                            reason,
                            termination_reason=sv2.TerminationReason.COMPACTION_FAILED,
                        )
                    else:
                        sv2.transition(session, sv2.TRANSITIONS[(target_state, reason)], reason)
                    # COMPACTING lands in FINALIZING; finish the route home.
                    if sv2._current_state(session) is sv2.SessionStateV2.FINALIZING:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "finalize-error")
                except Exception as _e:
                    logger.error("reconcile_interrupted reset failed for %s: %s", sid, _e)
                    continue
                session.emit_event(
                    {
                        "type": "system",
                        "content": (
                            "Session was interrupted by a server restart and has been reset. "
                            "You can send a new message."
                        ),
                    }
                )
                reset += 1
        return reset

    # Prepended to a continuation whose predecessor died with the claim still
    # held. What it did — a shell command, a file write, an HTTP call — is
    # unknown, and the only safe move is to look before repeating anything.
    _RECOVERED_CONTINUATION_PREAMBLE = (
        "[recovered continuation] The server restarted while this continuation "
        "was running. Whatever it had started may have completed, may have "
        "half-completed, or may never have begun — the outcome was not "
        "recorded. Before doing anything: re-read the workspace, the files "
        "this task writes, and any command receipts or logs, and work out what "
        "the current state actually is. Do NOT re-run a command, re-apply a "
        "file write, or re-send an external request whose result you have not "
        "confirmed is missing. Then continue from the state you observed.\n"
        "{checkpoint_line}\n"
    )

    async def recover_goal_continuations(self) -> int:
        """Boot-time sweep for continuations a dead process left mid-flight.

        Nothing swept for these before. The debit was durable and the dispatch
        was an in-memory deque, and the two orphan sweeps that exist run only
        at turn finalization or inside prompt() — so an unattended goal drained
        its whole allowance across restarts without executing one continuation,
        and only a human sending a fresh message could dislodge it.

        Recovery is not replay. A row that was merely `pending` never started a
        turn and goes back out unchanged; a row that was `claimed` comes back
        marked recovered and carries an explicit instruction to verify state
        before repeating anything. Either way the user's standing intent is
        re-checked first: a goal that is no longer active, or a session with
        un-answered user direction waiting, settles the row instead of running
        it. Returns the number actually re-queued.
        """
        if not settings.goals_enabled:
            return 0
        try:
            rows = await asyncio.to_thread(db.recover_abandoned_continuations)
        except Exception as e:
            logger.error("Continuation outbox recovery failed: %s", e)
            return 0
        if not rows:
            return 0

        async def _abandon(cid: int, reason: str) -> None:
            logger.warning("Boot recovery: continuation %s dropped — %s", cid, reason)
            try:
                await asyncio.to_thread(db.settle_goal_continuation, cid, "abandoned", reason)
            except Exception as _e:
                logger.warning("Continuation %s abandon-settle failed: %s", cid, _e)

        requeued = 0
        for row in rows:
            cid = row["id"]
            goal = await asyncio.to_thread(db.get_goal, int(row["goal_id"]))
            if goal is None or goal.get("status") != "active":
                # A paused goal is the durable form of "the user stopped this".
                await _abandon(cid, f"goal is {goal.get('status') if goal else 'gone'}, not active")
                continue
            try:
                session = self.get_or_create(row["session_id"])
            except ValueError:
                await _abandon(cid, "session no longer exists")
                continue
            if session.cancel_requested or not session.pause_event.is_set():
                await _abandon(cid, "the session is cancelled or paused")
                continue
            if any(PendingMessage.coerce(e).continuation_id == cid for e in session.pending_messages):
                continue  # already queued in this process
            if self._find_db_orphans(session):
                await _abandon(cid, "un-answered user direction is waiting — the user's words come first")
                continue

            message = row["prompt"]
            if int(row.get("recovered") or 0):
                checkpoint_line = (
                    f"Checkpoint at the time it was dispatched: {row['checkpoint']}"
                    if row.get("checkpoint")
                    else "No checkpoint was recorded."
                )
                message = self._RECOVERED_CONTINUATION_PREAMBLE.format(checkpoint_line=checkpoint_line) + message
            session.pending_messages.append(
                PendingMessage(message, None, False, is_goal_continuation=True, continuation_id=cid)
            )
            requeued += 1
            logger.warning(
                "Boot recovery: re-queued continuation %s (%s) for %s",
                cid,
                "uncertain — was mid-dispatch" if row.get("recovered") else "never dispatched",
                row["session_id"][:12],
            )
            self._spawn_detached(self._process_pending(session), "process-pending")
        return requeued

    def _persist_watched(self, session: AgentSession) -> None:
        """Centralized helper: persist the watch-set after every mutation.

        Called from every site that mutates `_watched_worker_ids` so the
        DB stays in sync with memory. Without this, a restart in
        AWAITING_WORKERS loses the list of workers the parent was
        awaiting on, leaving it stuck (or relying on the reaper's empty-
        set safety net which doesn't fire while stale IDs remain)."""
        try:
            db.set_watched_workers(
                session.session_id,
                list(session._watched_worker_ids),
            )
        except Exception as e:
            logger.error("watched_worker_ids persist failed for %s: %s", session.session_id, e)

    def get(self, session_id: str) -> AgentSession | None:
        return self._sessions.get(session_id)

    def create_session(
        self,
        title: str = "New session",
        system_prompt: str = "",
        session_type: str = "normal",
        parent_session_id: str | None = None,
        space_id: str | None = None,
        incognito: bool = False,
    ) -> str:
        """Create a new session in both DB and memory.

        A session made under an incognito parent is incognito too; the DB
        layer reads the mark from the parent row. An incognito session never
        joins a space.
        """
        if incognito and space_id:
            raise ValueError("An incognito session cannot be in a space")
        if parent_session_id and space_id and db.incognito_root_of(parent_session_id):
            space_id = None
        sid = db.create_session(
            title=title,
            system_prompt=system_prompt,
            session_type=session_type,
            parent_session_id=parent_session_id,
            space_id=space_id,
            incognito=incognito,
        )
        incognito_root = db.incognito_root_of(sid) if (incognito or parent_session_id) else None
        session = AgentSession(
            session_id=sid,
            session_type=session_type,
            parent_session_id=parent_session_id,
        )
        _apply_space_fields(session, space_id)
        try:
            _apply_incognito_fields(session, incognito_root)
        except Exception:
            db.delete_session(sid)
            raise
        self._sessions[sid] = session
        from core.snooze import get_snooze

        if incognito_root:
            # No id in the log, and snooze does not hear about it.
            logger.info("Created an incognito session (type=%s)", session_type)
            return sid
        logger.info("Created session %s (type=%s)", sid, session_type)
        get_snooze().notify_activity()
        return sid

    async def _maybe_enqueue_goal_continuation(self, session: AgentSession) -> None:
        """Auto-continue a live goal after a qualifying turn end (plan 3b).

        Triggers on termination_reason ∈ {complete, round_ceiling,
        budget_exhausted} — the latter two ARE the long-running case (the
        turn ran out of rounds or LLM session budget mid-goal, not out of
        work). Never on cancelled/error/compaction_failed (a human is
        needed), and never on stuck_loop: the turn was force-broken out of a
        repetition loop, so handing it a fresh turn on the same approach is
        the one case where continuing reliably repeats the loop. Never in
        AWAITING_USER (waiting on a human is a legitimate block — push
        notifications alert them), never over queued user messages (the
        user's words outrank the machine's).
        """
        from sessions import state_v2 as sv2
        from sessions.state import PendingMessage

        if sv2._current_state(session) is not sv2.SessionStateV2.FINALIZING:
            return
        if session.termination_reason not in ("complete", "round_ceiling", "budget_exhausted", "reasoning_cap"):
            return
        if session.pending_messages:
            return

        goal = await asyncio.to_thread(db.get_active_goal, session.session_id)
        if not goal or goal["status"] != "active":
            return

        # Token/time budget enforcement: exhausted -> budget_limited + loud
        # notification, never a silent continuation.
        if goal.get("token_budget"):
            used = await asyncio.to_thread(db.goal_token_usage, goal["id"])
            if used >= int(goal["token_budget"]):
                await self._limit_goal(session, goal, f"token budget spent ({used:,}/{int(goal['token_budget']):,})")
                return
        if goal.get("time_budget_s") and goal.get("started_at"):
            from datetime import datetime, timezone

            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(goal["started_at"])).total_seconds()
            if elapsed >= int(goal["time_budget_s"]):
                await self._limit_goal(
                    session, goal, f"time budget spent ({int(elapsed)}s/{int(goal['time_budget_s'])}s)"
                )
                return

        budget = int(goal.get("continuation_budget") or 0)
        used_cont = int(goal.get("continuations_used") or 0)
        if budget <= 0:
            return  # auto-continuation never granted — goal stays live, user drives
        if used_cont >= budget:
            # Exhaustion is a budget event like token/time exhaustion — docs
            # promise "nothing fails silently", and continuations are the
            # budget most likely to run out. _limit_goal is one-shot by
            # construction: status flips to budget_limited, so the active-goal
            # gate above short-circuits on every later turn.
            await self._limit_goal(session, goal, f"continuation budget spent ({used_cont}/{budget})")
            return

        # Every continuation inherits the running LLM session clock, whatever
        # ended the turn before it: a synthetic message gets none of the reset
        # a real user row gets (_process_pending only resets for entry.msg_id,
        # and this entry has none by design). So the window has to be opened
        # here, for round_ceiling and complete as much as for budget_exhausted
        # — the old branch extended only the last of the three, and a
        # round-ceiling continuation started on a clock that was already spent.
        #
        # Clock-relative, not base-relative. extend_session_budget grants
        # headroom against the BASE timeout, so a fixed argument is idempotent:
        # three cycles of "extend by one base timeout" granted [1799s, 0s, 0s],
        # and a single prior spawn_worker had already installed a larger cap,
        # which swallowed even the first grant. The ceiling is what keeps this
        # from being an unlimited self-service bypass — one window per
        # authorized continuation plus one per worker, capped at 24h.
        self._renew_continuation_budget(session, budget)

        # Debit and enqueue in ONE transaction against the outbox. They used
        # to be a durable update_goal followed by an append to an in-memory
        # deque nothing persists, and no boot path swept for the difference —
        # a crash in between spent the allowance and ran nothing at all
        # (measured: three cycles, allowance drained, zero continuations
        # executed). The row is also what makes the dispatch claimable, so a
        # duplicate attempt cannot start a second turn for the same ordinal.
        checkpoint = self._continuation_checkpoint(session, goal)

        def _prompt_for(ordinal: int, cap: int) -> str:
            return (
                f"[goal continuation {ordinal}/{cap}] The goal is still active:\n"
                f"{goal['objective']}\n\n"
                f"Continue working toward it, or report blockage with host-observable "
                f"evidence — do not end the goal yourself. Use goal_complete only when "
                f"the objective is met and you have checked the result."
            )

        row = await asyncio.to_thread(
            db.enqueue_goal_continuation,
            session.session_id,
            goal["id"],
            budget,
            _prompt_for,
            checkpoint,
        )
        if row is None:
            logger.info(
                "Goal #%d: continuation refused at the outbox for %s (status/allowance changed)",
                goal["id"],
                session.session_id[:12],
            )
            return
        ordinal = row["ordinal"]
        session.pending_messages.append(
            PendingMessage(
                row["prompt"],
                None,
                False,
                is_goal_continuation=True,
                continuation_id=row["id"],
            )
        )
        session.emit_event({"type": "goal.continuation", "goal_id": goal["id"], "ordinal": ordinal, "budget": budget})
        logger.info(
            "Goal #%d: auto-continuation %d/%d enqueued for %s (termination=%s, outbox row %d)",
            goal["id"],
            ordinal,
            budget,
            session.session_id[:12],
            session.termination_reason,
            row["id"],
        )

    def _continuation_checkpoint(self, session: AgentSession, goal: dict) -> str:
        """A bounded record of where the work stood when the debit happened.

        A synthetic "continue working toward it" is an instruction, not a
        position. After a restart the recovering turn needs to know what the
        last durable thing was so it can re-read from there instead of
        guessing — and, when its predecessor died mid-flight, so it can tell
        what may already have happened.
        """
        try:
            tail = db.get_messages(session.session_id, last=1)
            last_id = tail[-1]["id"] if tail else None
        except Exception:
            last_id = None
        try:
            return json.dumps(
                {
                    "goal_id": goal["id"],
                    "last_message_id": last_id,
                    "termination_reason": session.termination_reason,
                    "workspace": str(settings.workspace_dir),
                    "worker_ids": [w[:12] for w in list(getattr(session, "worker_ids", ()) or ())[:10]],
                }
            )[:2000]
        except Exception:
            return ""

    def _renew_continuation_budget(self, session: AgentSession, continuation_budget: int) -> float:
        """Give the next goal continuation a real window. Returns its headroom.

        The ceiling is the whole point: an active goal is authorization to run
        `continuation_budget` more phases, not authorization to keep buying
        wall-clock forever. Once the cumulative cap is reached this grants
        nothing, the continuation dies on its own acquire, and that death is
        typed as a time-budget exhaustion rather than a provider failure.
        """
        base = float(settings.llm_session_timeout) if settings.llm_session_timeout > 0 else 0.0
        if base <= 0:
            return float("inf")  # 0 = unlimited; there is no window to renew
        try:
            from core.llm.client import phase_budget_ceiling, renew_phase_budget

            ceiling = phase_budget_ceiling(base, continuation_budget, len(getattr(session, "worker_ids", ()) or ()))
            headroom = renew_phase_budget(session.session_id, base, ceiling)
        except Exception as _e:
            logger.warning("Session budget renewal failed for goal continuation: %s", _e)
            return 0.0
        if headroom <= 0:
            logger.warning(
                "Session %s: goal continuation gets no headroom — cumulative budget ceiling of %.0fs reached",
                session.session_id[:12],
                ceiling,
            )
        else:
            logger.info(
                "Session %s: goal continuation window renewed — %.0fs headroom (ceiling %.0fs)",
                session.session_id[:12],
                headroom,
                ceiling,
            )
        return headroom

    async def _limit_goal(self, session: AgentSession, goal: dict, reason: str) -> None:
        await asyncio.to_thread(db.update_goal, goal["id"], status="budget_limited")
        # notify() never raises; it does the DB write (hence the thread) and
        # the SSE/push emission. The body is the full text — the old broadcast
        # carried only `reason`, the bell row the full sentence.
        await asyncio.to_thread(
            notices.notify,
            "sessions.goal_budget",
            f"Goal #{goal['id']} budget-limited",
            f"{reason}. The goal is paused at budget_limited — raise its budget "
            f"(goal_update) or complete it to proceed.",
            session_id=session.session_id,
            link={"kind": "session", "id": session.session_id},
            session_type=session.session_type,
        )
        logger.info("Goal #%d budget-limited for %s: %s", goal["id"], session.session_id[:12], reason)

    def remove(self, session_id: str) -> None:
        """Remove session from memory (does NOT delete from DB)."""
        session = self._sessions.pop(session_id, None)
        if session and session.task and not session.task.done():
            session.task.cancel()
        from core.llm.client import get_llm_client as _get_client

        _get_client().purge_session(session_id)
        # Kernel shutdown rides a daemon thread (plan 2b): the snapshot is
        # seconds of blocking IO and remove() runs on the event loop. The
        # snapshot preserves the namespace for revival if the session comes
        # back. No-op when the session never had a kernel.
        try:
            from core.kernel import get_kernel_registry

            get_kernel_registry().shutdown_session_detached(session_id, snapshot=True)
        except Exception as e:
            logger.warning("Kernel shutdown scheduling failed for %s: %s", session_id[:12], e)

    def control_session(self, session_id: str, action: str) -> dict:
        """Apply a loop-affine control command and return its actual disposition."""
        session = self.get(session_id)
        if session is None:
            return {"status": "rejected", "detail": "Session not found"}
        current = sv2._current_state(session)
        if not sv2.capabilities(session).get(action, False):
            return {"status": "rejected", "detail": f"Cannot {action} session in {current.value}"}
        if action == "pause":
            session.pause_event.clear()
            try:
                sv2.transition(session, sv2.S.PAUSE_REQUESTED, "pause-requested")
            except Exception:
                session.pause_event.set()
                raise
            detail = "Session will pause at next checkpoint"
        elif action == "resume":
            session.pause_event.set()
            if current is sv2.S.PAUSE_REQUESTED:
                try:
                    sv2.transition(session, sv2.S.PROCESSING, "resume")
                except Exception:
                    session.pause_event.clear()
                    raise
            detail = "Session resumed"
        else:
            return {"status": "rejected", "detail": f"Unsupported control: {action}"}
        return {
            "status": "pause_requested" if action == "pause" else "resumed",
            "detail": detail,
            "state": sv2._current_state(session).value,
            "capabilities": sv2.capabilities(session),
        }

    def cancel_session(self, session: AgentSession, *, cascade: bool = True, for_delete: bool = False) -> bool:
        """Stop a session's turn now: cooperative flag, queued prompts, child
        processes, and the asyncio task. Loop-affine (Task.cancel).

        Every cancel path used to do a different subset of this. The worker
        cascade and the cancel_worker tool only cancelled the task, so the
        worker's executor swallowed the CancelledError, the bash child ran
        on, and the loop's cancel_requested checkpoints never fired.
        Returns True when a running task was cancelled.

        for_delete skips the pending-row scan: the delete path is about to
        drop every one of those rows, so reading them to stamp a disposition
        nobody will ever read is pure cost on the loop.
        """
        session.cancel_requested = True
        self.drop_pending_for_cancel(session, scan_pending=not for_delete)
        kill_session_processes(session)
        if cascade:
            for wid in list(getattr(session, "worker_ids", []) or []):
                w = self.get(wid)
                if w is not None and w is not session:
                    self.cancel_session(w, cascade=False)
        if session.task and not session.task.done():
            session.task.cancel()
            return True
        if cascade and sv2._current_state(session) is sv2.SessionStateV2.AWAITING_WORKERS:
            # Nothing to cancel and nothing to finalize: a parent suspended on
            # await_workers owns no task, so the flag above is the whole of the
            # cancel and the session stays parked. Release it from a task of
            # our own — this method is synchronous and the release needs the
            # session lock, which the in-flight resume may still be holding.
            self._spawn_detached(
                self._settle_cancelled_awaiting_workers(session),
                "settle-cancelled-parent",
            )
        return False

    def drop_pending_for_cancel(self, session: AgentSession, *, scan_pending: bool = True) -> int:
        """Empty the queue and record, in the DB, that a cancel dropped it.

        Returns the number of queued messages dropped, for the caller's notice.

        Clearing pending_messages only retires the in-memory copy. The rows are
        still in the transcript, unanswered, so the next prompt()'s Window B
        sweep read them as work a restart had lost and dispatched them — the
        user's cancelled operation ran anyway, ahead of the unrelated request
        that triggered the sweep. The stamp gives them a disposition orphan
        recovery can see; the text stays, so the transcript still shows what
        was asked and that it was stopped.

        The running turn's own user row goes too, when nothing has answered it
        yet. That is the worse half of the same bug: cancel during scout or the
        first stream leaves a user row with no assistant row behind it, which is
        precisely the orphan shape, so the cancelled prompt itself came back.
        Once any assistant row exists the turn is on the record as having
        started, the sequence no longer reads as orphaned, and we leave it be.

        Both cancel paths (this manager's cancel_session and the /cancel route)
        call this, so neither can drift from the other again. The route uses
        drop_pending_for_cancel_async, which is the same work with the DB half
        on a thread; this synchronous form exists for the loop-affine callers
        (cancel_session, and the delete path, which passes scan_pending=False).
        """
        dropped, queued_ids, running = self._drain_pending_for_cancel(session)
        self._stamp_cancel_disposition(session.session_id, queued_ids, running, scan_pending=scan_pending)
        return dropped

    async def drop_pending_for_cancel_async(self, session: AgentSession) -> int:
        """drop_pending_for_cancel with the DB half off the event loop.

        The queue drain mutates loop-affine state and stays here; the stamp is
        SQLite writes and a query, which the /cancel route has no reason to
        hold the loop for.
        """
        dropped, queued_ids, running = self._drain_pending_for_cancel(session)
        await asyncio.to_thread(
            self._stamp_cancel_disposition,
            session.session_id,
            queued_ids,
            running,
            scan_pending=True,
        )
        return dropped

    def _drain_pending_for_cancel(self, session: AgentSession) -> tuple[int, list[int], int | None]:
        """Loop-affine half: empty the queue, settle the executions it owed,
        and report (count dropped, the row ids behind them, the running turn's
        row id). The running id is read here rather than in the blocking half
        so nothing off the loop reads session state the loop is still
        mutating."""
        # Synthetic entries (worker resume, worker timeout) carry no row, and
        # neither does anything in the deque that isn't a PendingMessage at
        # all; one odd entry must not cost the caller its cancel.
        queued_ids: list[int] = []
        for raw in session.pending_messages:
            try:
                entry = PendingMessage.coerce(raw)
            except Exception:
                continue
            if entry.msg_id is not None:
                queued_ids.append(entry.msg_id)
        dropped = len(session.pending_messages)
        session.pending_messages.clear()
        # Whoever admitted that queued work is owed the outcome, not silence.
        self._reap_pending_execs(session, result=EXEC_CANCELLED, error="queued work cancelled")
        return dropped, queued_ids, session.current_turn_user_msg_id

    def _stamp_cancel_disposition(
        self,
        session_id: str,
        queued_ids: list[int],
        running: int | None,
        *,
        scan_pending: bool,
    ) -> None:
        """Blocking half: mark the dropped rows cancelled.

        Reads ids, never rows. get_orphaned_user_messages materialises every
        message in the session, content and all, and JSON-parses each one —
        on the event loop, once per session, so a bulk purge of N sessions
        paid for N full transcripts. get_pending_user_message_ids asks SQLite
        the one question this path has.
        """
        dropped_ids = list(queued_ids)
        try:
            if scan_pending:
                for mid in db.get_pending_user_message_ids(session_id):
                    if mid != running and mid not in dropped_ids:
                        dropped_ids.append(mid)
            if running is not None:
                # The running turn's row stays 'pending' until the delivery
                # acknowledge lands, which is *after* the assistant row is
                # saved — so a cancel arriving in that window found it in the
                # scan and stamped an answered message as cancelled, guard and
                # all. The guard decides this row, and the scan does not get a
                # second vote. Queued rows are deliberately not guarded: the
                # running turn's assistant rows sit after them by id, so the
                # same question would answer "answered" for work that never
                # ran.
                if not db.turn_has_assistant_row(session_id, running):
                    dropped_ids.append(running)
            if dropped_ids:
                db.mark_messages_cancelled(dropped_ids)
                db.set_message_delivery(session_id, dropped_ids, "cancelled")
        except Exception as e:
            logger.warning("Cancel stamp failed for %s: %s", session_id[:12], e)

    def delete_session(self, session_id: str) -> None:
        """Delete session from both memory and DB (cascades workers).

        Synchronous form: both phases run inline on the caller's thread.
        Prefer `delete_session_async` from the event loop — phase 2 is a
        DB cascade plus filesystem work that must not run on the loop, and
        phase 1 touches loop-affine state that must not run off it.
        """
        ids = self._delete_session_phase1(session_id)
        self._delete_session_phase2(ids)

    async def delete_session_async(self, session_id: str) -> None:
        """Loop-side delete: stop the turn and drop the in-memory session
        now, then do the DB/filesystem cleanup on a worker thread."""
        ids = self._delete_session_phase1(session_id)
        await asyncio.to_thread(self._delete_session_phase2, ids)

    def _delete_session_phase1(self, session_id: str) -> list[str]:
        """Loop-affine half: cancel the turn (flag, processes, task), pop the
        session and its in-memory workers. Returns the ids to purge, workers
        first. Deleting used to cancel only the task, so a bash child kept
        running against the deleted workspace until its own timeout."""
        ids: list[str] = []
        session = self._sessions.get(session_id)
        if session:
            self.cancel_session(session, cascade=False, for_delete=True)
            for wid in list(session.worker_ids):
                ids.extend(self._delete_session_phase1(wid))
        self._sessions.pop(session_id, None)
        ids.append(session_id)
        return ids

    def _delete_session_phase2(self, ids: list[str]) -> None:
        """Blocking half: summary file, scheduler budget, RLM artifacts,
        kernel state, DB row — for each id in order."""
        from pathlib import Path as _P

        from core import incognito as _incognito
        from core.llm.client import get_llm_client as _get_client

        # An incognito root: the whole family goes, loaded or not, and the
        # rows and folder are removed by incognito.purge after the live
        # programs below have been stopped. A delete that cannot tell whether
        # the session is incognito stops here: the ordinary path would leave
        # the folder and most of the rows behind.

        incognito_roots = [sid for sid in ids if db.incognito_root_of(sid) == sid]
        private: set[str] = set()
        for root_id in incognito_roots:
            db.mark_purging(root_id)
            private.update(db.incognito_family(root_id))
        ids = list(dict.fromkeys([*ids, *sorted(private)]))

        # A detached job outlives its turn by design, but not its session:
        # with nobody left to read it, it would run on for ever. Workers not
        # loaded in memory are found through the parent tree, before their
        # rows go. Archive keeps jobs running; only delete stops them.
        try:
            from core.tools.builtin.jobs_tool import kill_for_sessions as _kill_jobs

            family: list[str] = list(ids)
            for sid in ids:
                family.extend(db.descendant_ids(sid))
            _kill_jobs(list(dict.fromkeys(family)))
        except Exception as e:
            logger.warning("Job cleanup failed during delete: %s", type(e).__name__)

        for session_id in ids:
            worker_summary = _P(settings.workspace_dir) / f".worker_{session_id[:12]}_summary.md"
            worker_summary.unlink(missing_ok=True)
            # Same scheduler cleanup remove() does. Without it the per-provider
            # wall-clock budget maps keep an entry for a session that no longer
            # exists, for the life of the process.
            try:
                _get_client().purge_session(session_id)
            except Exception as e:
                # Bookkeeping only. It must not stop a delete halfway, least
                # of all the delete of an incognito session.
                logger.warning("LLM budget cleanup failed during delete: %s", type(e).__name__)
            self._purge_rlm_artifacts(session_id)
            # Session deletion purges kernel state entirely — no snapshot; there
            # is no session left to revive into (plan 2b).
            try:
                from core.kernel import get_kernel_registry

                if session_id in private:
                    # Not detached: the kernel must be gone before its folder is.
                    get_kernel_registry().shutdown_session(session_id, snapshot=False, purge_state=True)
                else:
                    get_kernel_registry().shutdown_session_detached(session_id, snapshot=False, purge_state=True)
            except Exception as e:
                logger.warning("Kernel purge scheduling failed for %s: %s", session_id[:12], e)
            # Live programs and pages the session opened have nobody left to
            # drive them; without this they run on until their idle timeout.
            try:
                from core.tools.builtin.terminal_tool import close_for_session as _close_terminals

                _close_terminals(session_id)
            except Exception as e:
                logger.warning("Terminal cleanup failed for %s: %s", session_id[:12], e)
            try:
                from core.extensions.web.browser_session import close_for_session as _close_pages

                _close_pages(session_id)
            except Exception as e:
                logger.warning("Browser page cleanup failed for %s: %s", session_id[:12], e)
            if session_id in private:
                continue  # rows and files go together, below
            db.delete_session(session_id)
            logger.info("Deleted session %s", session_id)

        for root_id in incognito_roots:
            _incognito.purge(root_id)

    def _purge_rlm_artifacts(self, session_id: str) -> None:
        """Deleting an RLM view session (or a parent holding some) also removes
        the backing run dir + rows — the session is just the sidebar anchor, and
        without this the run would linger headless until retention.

        Must run BEFORE db.delete_session (it needs the child rows to find the
        runs). Running runs are skipped: the engine holds the dir open and the
        row is still being written; retention reaps them later. Grandchildren
        (a worker's own RLM runs) are handled when the worker itself passes
        through delete_session; non-resident workers deleted via the DB cascade
        leave their dirs to the retention sweep — acceptable residue.
        """
        import shutil
        from pathlib import Path as _P

        try:
            row = db.get_session(session_id)
            candidates = []
            if row and row.get("session_type") == "rlm":
                candidates.append(session_id)
            candidates.extend(
                child["id"] for child in db.get_worker_sessions(session_id) if child.get("session_type") == "rlm"
            )
            for view_sid in candidates:
                run = db.get_rlm_run_by_ui_session(view_sid)
                if not run or run.get("status") == "running":
                    continue
                run_dir = _P(settings.workspace_dir) / run["run_dir"]
                if run_dir.exists():
                    shutil.rmtree(run_dir, ignore_errors=True)
                db.delete_rlm_run(run["run_id"])
        except Exception:
            logger.exception("RLM artifact purge failed for session %s", session_id)

    # ------------------------------------------------------------------
    # Prompt routing
    # ------------------------------------------------------------------

    async def steer(self, session_id: str, message: str, *, origin: str = "user") -> dict:
        """Deliver a correction to this run, or admit it as a separate request.

        Browser and worker steering share this path. The durable pending stamp
        remains until a successful model response used the row; finalization
        requeues corrections that arrived too late for another round.
        """
        session = self.get_or_create(session_id)
        async with session.lock:
            current = sv2._current_state(session)
            if self.shutting_down or session.cancel_requested or current is sv2.S.CANCELLING:
                reason = "shutting_down" if self.shutting_down else "cancelling"
                self._reject_admission(TurnExecution(session_id, origin=origin), session, session_id, reason)
                return {"status": "rejected", "session_id": session_id, "reason": reason}
            live = session.task is not None and not session.task.done()
            # A parent parked on its workers has no live loop to read a
            # correction. A person's message there runs at once as an
            # interjection turn (prompt() below); a worker's message keeps
            # the pending row, read when the parent resumes.
            if (
                live
                and current in {sv2.S.SCOUTING, sv2.S.PROCESSING, sv2.S.COMPACTING, sv2.S.PAUSE_REQUESTED, sv2.S.PAUSED}
            ) or (current is sv2.S.AWAITING_WORKERS and origin != "user"):
                # origin tells a worker's message apart from a person's: both
                # are corrections to the live turn, but only one came from the
                # user, and the readers that judge the user's intent need that.
                meta = {
                    "injected": True,
                    "delivery_kind": "correction",
                    "delivery_status": "pending",
                    "origin": origin,
                }
                if session.current_turn_user_msg_id is not None:
                    meta["parent_user_msg_id"] = session.current_turn_user_msg_id
                mid = db.add_message(session_id, "user", message, metadata=json.dumps(meta))
                session.turn.user_row_version += 1
                if origin == "user":
                    session.user_steer_seq += 1
                session.emit_event(
                    {
                        "type": "message.injected",
                        "message_id": mid,
                        "source": origin,
                        "content": message[:100],
                        "delivery_status": "pending",
                    }
                )
                return {"status": "injected", "session_id": session_id, "message_id": mid}
        admission = await self.prompt(session_id, message, origin=origin)
        return {
            "status": admission.outcome,
            "session_id": session_id,
            "message_id": admission.msg_id,
            "reason": admission.reason,
        }

    async def prompt(
        self,
        session_id: str,
        message: str,
        system_prompt: str = "",
        idempotency_key: str | None = None,
        *,
        exec_options: ExecOptions | None = None,
        origin: str = "user",
        question_id: str | None = None,
        question_answer: str | None = None,
    ) -> Admission:
        """Send a message to a session.

        Events are delivered via the persistent SSE connection.
        If the session is busy, message is queued and 'session.queued' event emitted.

        idempotency_key, when provided, is persisted on the user message row
        so a concurrent re-submission with the same key is caught by the
        chat-router dedup check (api/routers/chat.py).

        exec_options are the settings THIS message's turn runs under. They are
        carried with the message and applied when its own turn starts, so a
        message that queues behind a live turn cannot reconfigure that turn.

        origin names the producer ("user", "scheduled", ...). Scheduled work
        is never folded into another message's row: the machine's instructions
        would end up appended to a human's turn, and the job that "ran" would
        never have run at all.

        Returns an Admission: what was decided about the message, plus the
        stable TurnExecution handle that will eventually carry its outcome.
        Admission is not outcome — `accepted` means the work was taken on,
        never that it succeeded.
        """

        async def save_prompt(*args, **kwargs):
            if question_id is not None:
                # Question resolution and its durable delivery commit together.
                # No await between admission's final checks and this write.
                metadata = json.loads(kwargs.get("metadata") or "{}")
                metadata["question_id"] = question_id
                kwargs["metadata"] = json.dumps(metadata)
                return db.add_message(*args, question_id=question_id, question_answer=question_answer, **kwargs)
            return await asyncio.to_thread(db.add_message, *args, **kwargs)

        execution = TurnExecution(session_id, exec_options, origin)
        if exec_options is not None and not message:
            # Options with nothing to run: there would be no row to hang the
            # execution on and no turn to apply them to.
            return self._reject_admission(execution, self.get(session_id), session_id, "empty_message")
        # Admission closes before the shutdown drain snapshots anything. Every
        # start path funnels through here, including the orchestration tool
        # threads that hop onto the loop with run_coroutine_threadsafe and are
        # not cancelled by shutdown at all.
        if self.shutting_down:
            return self._reject_admission(execution, self.get(session_id), session_id, "shutting_down")
        # Cancel Snooze if running (user work takes priority).
        from core.snooze import get_snooze

        get_snooze().request_cancel()
        get_snooze().notify_activity()

        session = self.get_or_create(session_id)

        async with session.lock:
            # Recheck under the lock: admission can close while this coroutine
            # waits for it, and by then the drain has taken its snapshot.
            if self.shutting_down:
                return self._reject_admission(execution, session, session_id, "shutting_down")
            # v2 state-aware prompt acceptance. IDLE_READY / AWAITING_USER
            # accept immediately (AWAITING_USER routes the prompt as
            # "answer-received" via _run_agent_safe's start-state detection).
            # CANCELLING rejects outright — the queue is cleared during cancel,
            # re-prompting should be an explicit user act. Other mid-turn
            # states queue, subject to MAX_PENDING_MESSAGES.
            current_v2 = sv2._current_state(session)
            # A person's message to a parent parked on its workers runs now,
            # as an interjection: the workers keep running and the parent
            # parks again afterwards if they still are. Scheduled and worker
            # messages still wait for the resume.
            interject = current_v2 is sv2.SessionStateV2.AWAITING_WORKERS and origin == "user"
            # A turn whose task is still alive owns the session even when the
            # state already reads IDLE_READY / AWAITING_USER — see
            # _turn_in_flight. Treat that as busy so the message queues instead
            # of opening a second concurrent turn on the same transcript.
            settling = self._turn_in_flight(session) and (
                current_v2 in (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER) or interject
            )
            if current_v2 is sv2.SessionStateV2.CANCELLING:
                return self._reject_admission(execution, session, session_id, "cancelling")
            if settling or (
                current_v2 not in (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER) and not interject
            ):
                # Backpressure: reject if queue is full
                if len(session.pending_messages) >= MAX_PENDING_MESSAGES:
                    session.emit_event(
                        {
                            "type": "session.queue_full",
                            "pending": len(session.pending_messages),
                            "max": MAX_PENDING_MESSAGES,
                        }
                    )
                    logger.warning(
                        "Session %s queue full (%d), rejecting message", session_id, len(session.pending_messages)
                    )
                    return self._reject_admission(execution, session, session_id, "queue_full")
                # Session is busy. If the most recent user message (running
                # OR queued) landed within the rapid-fire window, fold this
                # message into that DB row instead of opening a new turn.
                # session.last_user_msg_id tracks the running turn's user msg
                # too — so three messages within the window collapse to one
                # turn even when the first one started running before the
                # rest arrived.
                # Never fold into a turn that is merely settling: its agent
                # loop has stopped re-reading the row, so the appended text
                # would be lost silently.
                now = time.monotonic()
                # Only a human's own follow-up may be folded into a human's
                # row. A cron job firing within the window had its prompt
                # appended to whatever the user had just typed — the machine's
                # instructions injected into the human's turn, the job never
                # run, and (with the job's model pin and tool charter also
                # applied session-wide) that human turn executed under the
                # job's charter. Scheduled work always gets its own turn.
                absorbable = origin == "user" and exec_options is None
                if (
                    message
                    and absorbable
                    and not settling
                    and session.last_user_msg_id is not None
                    and (now - session.last_user_msg_at) <= RAPID_FIRE_WINDOW_SECONDS
                ):
                    target_id = session.last_user_msg_id
                    existing = db.get_message(target_id)
                    if existing is not None and self._can_absorb_rapid_fire(session, target_id):
                        combined = _combine_rapid_fire(existing.get("content", "") or "", message)
                        db.update_message_content(target_id, combined)
                        if target_id == session.current_turn_user_msg_id:
                            # Under the session lock, so the agent either
                            # compiled before this bump or sees it. The loop
                            # re-reads the row each tool round; the version is
                            # what tells a turn already writing its final
                            # answer that the row moved beneath it.
                            session.turn.user_row_version += 1
                        session.last_user_msg_at = now
                        # If the target is a queued entry (not the running one),
                        # update its in-memory tuple too so the agent runs with
                        # the combined content if it ever pops.
                        for i, entry in enumerate(session.pending_messages):
                            entry = PendingMessage.coerce(entry)
                            if entry.msg_id == target_id:
                                session.pending_messages[i] = entry._replace(message=combined, queued_at=now)
                                break
                        session.emit_event(
                            {
                                "type": "session.message_combined",
                                "message_id": target_id,
                                # The running turn's scout planned against the
                                # pre-combine text; only the agent loop re-reads
                                # the row. Surfaced so the UI can say so.
                                "scout_stale": target_id == session.current_turn_user_msg_id,
                            }
                        )
                        logger.debug(
                            "Rapid-fire combined into msg %d for session %s",
                            target_id,
                            session_id,
                        )
                        # Absorbed, not run: no turn of its own will ever
                        # start for this message.
                        execution.settle(EXEC_ABSORBED)
                        return Admission(ADMIT_ABSORBED, session_id, execution, msg_id=target_id)
                    # Fall through: the running turn can no longer pick this up.
                    # Queue it as its own turn below rather than writing into a
                    # row nothing will re-read.

                # Persist the message immediately so it's visible in the UI
                # while waiting, then queue for later processing.
                msg_id = None
                if message:
                    msg_id = await save_prompt(
                        session_id,
                        "user",
                        message,
                        idempotency_key=idempotency_key,
                        metadata=json.dumps({"delivery_kind": origin, "delivery_status": "pending"}),
                    )
                    # Only a person's row may become the rapid-fire fold
                    # target: a user message folded into a worker's
                    # notification would read as the worker's words.
                    if origin == "user":
                        session.last_user_msg_id = msg_id
                        session.last_user_msg_at = now
                session.pending_messages.append(PendingMessage(message, system_prompt, True, now, msg_id))
                # The options and the outcome handle ride with the row, not
                # with the session: they come back out when _process_pending
                # pops this entry, and only then.
                self._register_pending_exec(session_id, msg_id, execution)
                session.emit_event(
                    {
                        "type": "session.queued",
                        "queue_depth": len(session.pending_messages),
                        # Lets the UI tag the queued bubble so it can offer
                        # removal via DELETE /pending/{message_id}.
                        "message_id": msg_id,
                    }
                )
                logger.debug("Message queued for busy session %s (depth=%d)", session_id, len(session.pending_messages))
                if settling:
                    logger.warning(
                        "Session %s: message queued behind a turn that is still "
                        "settling in %s — dispatching once it exits",
                        session_id[:12],
                        current_v2.value,
                    )
                    # A turn settling in AWAITING_USER never reaches IDLE_READY
                    # on its own, so it will not drain the queue; the answer
                    # that resumes it has to be dispatched from here.
                    self._spawn_detached(
                        self._dispatch_after_turn(
                            session,
                            session.task,
                            (
                                (
                                    sv2.SessionStateV2.IDLE_READY,
                                    sv2.SessionStateV2.AWAITING_USER,
                                    sv2.SessionStateV2.AWAITING_WORKERS,
                                )
                                if interject
                                else (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER)
                            ),
                        ),
                        "dispatch-after-turn",
                    )
                if msg_id is None:
                    # Nothing durable to pop later; nobody can be left waiting.
                    execution.settle(EXEC_DROPPED, error="no message to run")
                return Admission(ADMIT_QUEUED, session_id, execution, msg_id=msg_id)

            # Start agent task — reset state for new user turn.
            # post_hooks_complete and waiting_for_input are now derived from
            # the v2 state machine (state.py properties), so no explicit
            # resets are needed here — the SCOUTING transition inside
            # _run_agent_safe will auto-flip them.
            session.touch()
            session.cancel_requested = False
            # One assignment retires the whole per-turn scratchpad (reflect,
            # eval, gate history, tool summary, hook delta-markers).
            session.turn = _next_turn_state(session)
            session.goal_continuation_active = False
            # Clear stale error / termination_reason from a prior turn —
            # otherwise _finalize_worker's fallback branch can mis-classify
            # a clean turn as errored based on last-turn state.
            session.error = None
            session.termination_reason = None
            # Reset the LLM wall-clock budget for this fresh user turn.
            # Without this, the budget tracks wall-clock time from the
            # session's FIRST EVER acquire and never resets, so a user
            # who chats for >llm_session_timeout seconds (default 1800)
            # gets "LLM time budget exhausted — turn aborted before scout"
            # on every subsequent message even though most of that time
            # was them typing. New user message = fresh budget window.
            try:
                from core.llm.client import reset_session_budget as _reset_budget

                _reset_budget(session_id)
            except Exception as _e:
                logger.debug("Budget reset failed for %s: %s", session_id, _e)
            if self._agent_runner is None:
                session.emit_event(
                    {
                        "type": "stream.error",
                        "error": "Agent runner not initialized",
                    }
                )
                # Nothing ran. An SSE error alone left every non-interactive
                # caller believing its work had been done.
                return self._reject_admission(execution, session, session_id, "no_agent_runner")

            # Window B recovery: before dispatching the new message, check the
            # DB for any user message that was orphaned by a prior restart (i.e.,
            # the server restarted after IDLE_READY was written but before
            # _process_pending ran for the orphan's turn). If found, queue the
            # orphan(s) first so they are processed in chronological order, then
            # queue the incoming message behind them. _process_pending handles
            # the whole sequence after the lock is released.
            #
            # A live agent task cannot reach here any more — `settling` queues
            # that case above — so the only remaining skip is AWAITING_USER:
            # this is an ask_user answer resuming the session, not a Window B
            # restart scenario. Running _find_db_orphans here incorrectly
            # detects rapid-fire prior answers as orphans, then routes via
            # _process_pending which immediately returns (state ≠ IDLE_READY),
            # leaving the answer message queued but never run.
            import time as _time

            # An interjection skips it too: a correction an older client left
            # pending on the parked parent is injected and is read by this
            # turn's context, not re-run as a turn of its own.
            _orphans = (
                []
                if current_v2 in (sv2.SessionStateV2.AWAITING_USER, sv2.SessionStateV2.AWAITING_WORKERS)
                else self._find_db_orphans(session)
            )
            # Filter orphans already swept — same guard as _sweep_db_pending.
            _orphans = [_o for _o in _orphans if _o["id"] not in session.swept_orphan_ids]
            if _orphans:
                _now_m = _time.monotonic()
                for _o in _orphans:
                    _oid = _o["id"]
                    db.requeue_message_delivery(session.session_id, _oid)
                    session.swept_orphan_ids.add(_oid)
                    if not any(PendingMessage.coerce(_e).msg_id == _oid for _e in session.pending_messages):
                        session.pending_messages.append(PendingMessage(_o.get("content", ""), "", True, _now_m, _oid))
                        logger.warning(
                            "Session %s: Window B recovered orphaned message %d",
                            session_id[:12],
                            _oid,
                        )
                if message:
                    _new_id = await save_prompt(
                        session.session_id,
                        "user",
                        message,
                        idempotency_key=idempotency_key,
                        metadata=json.dumps({"delivery_kind": origin, "delivery_status": "pending"}),
                    )
                    if origin == "user":
                        session.last_user_msg_id = _new_id
                        session.last_user_msg_at = _time.monotonic()
                    session.pending_messages.append(
                        PendingMessage(message, system_prompt, True, _time.monotonic(), _new_id)
                    )
                    self._register_pending_exec(session_id, _new_id, execution)
                else:
                    execution.settle(EXEC_DROPPED, error="no message to run")
                # Dispatch via _process_pending (pops oldest entry — the orphan)
                self._spawn_detached(self._process_pending(session), "process-pending")
                return Admission(ADMIT_QUEUED, session_id, execution, msg_id=execution.msg_id)

            # Pre-save the user message inline so a concurrent re-submission
            # with the same idempotency_key sees the row and the chat router
            # short-circuits to "duplicate". Without inline persistence, the
            # second call's SELECT runs before _run_agent_safe writes the row.
            _started_id = None
            if message:
                _new_id = await save_prompt(
                    session.session_id,
                    "user",
                    message,
                    idempotency_key=idempotency_key,
                    metadata=json.dumps({"delivery_kind": origin, "delivery_status": "pending"}),
                )
                if origin == "user":
                    session.last_user_msg_id = _new_id
                    session.last_user_msg_at = _time.monotonic()
                session.current_turn_user_msg_id = _new_id
                _started_id = _new_id
            # Last gate, after the persistence hop and still under the lock:
            # nothing awaits between here and create_task, so a shutdown that
            # has not closed admission by now cannot miss this task. The row
            # stays on disk unanswered — the orphan sweep re-offers it after
            # the restart rather than the message being silently lost.
            if self.shutting_down:
                return self._reject_admission(execution, session, session_id, "shutting_down")
            execution.msg_id = _started_id
            execution.mark_running()
            session.task = self._start_turn_task(
                session,
                self._run_agent_safe(
                    session,
                    message,
                    system_prompt,
                    pre_saved=bool(message),
                    execution=execution,
                    **({"interjection": True} if interject else {}),
                ),
            )
            return Admission(ADMIT_STARTED, session_id, execution, msg_id=_started_id)

    def _can_absorb_rapid_fire(self, session: AgentSession, target_id: int) -> bool:
        """Can a follow-up still be folded into message `target_id`?

        Combining rewrites an existing user row in place and returns without
        queueing anything. That is only safe while something will still READ
        that row:

          * a queued entry — read when it eventually pops. Always safe.
          * the running turn's row — read by compile_context at the top of
            each tool round, so safe only while the agent loop has rounds
            left. Once it has emitted its final text answer, nothing re-reads
            the row and the appended text is lost silently: the combined row
            has an assistant message after it, so get_orphaned_user_messages
            never flags it either.

        Returns False for that last case so the caller queues a fresh turn
        instead. Errors resolve to False — an extra turn is recoverable, a
        dropped message is not.
        """
        if target_id != session.current_turn_user_msg_id:
            return True  # a queued entry; it has not been consumed yet
        try:
            if db.turn_has_final_answer(session.session_id, target_id):
                logger.info(
                    "Session %s: rapid-fire follow-up arrived after turn %d answered "
                    "— queueing a new turn instead of combining",
                    session.session_id[:12],
                    target_id,
                )
                session.emit_event(
                    {
                        "type": "session.message_combine_skipped",
                        "message_id": target_id,
                        "reason": "turn_already_answered",
                    }
                )
                return False
        except Exception as e:
            logger.warning(
                "Session %s: rapid-fire absorb check failed (%s) — queueing a new turn",
                session.session_id[:12],
                e,
            )
            return False
        return True

    async def _run_agent_safe(
        self,
        session: AgentSession,
        message: str,
        system_prompt: str,
        pre_saved: bool = False,
        execution: TurnExecution | None = None,
        interjection: bool = False,
    ) -> None:
        """Wrapper: runs scout → agent loop → post-task hooks, routed through
        the v2 state machine. State mutations go through sv2.transition() which
        writes a session_state_log row and emits session.state_changed SSE for
        every transition.

        `execution` is the handle for the admitted work this turn is running.
        Its options go on at the turn boundary and come off when the turn ends;
        its terminal result is recorded here, because this is the only frame
        that sees every way a turn can end. Failures are recorded rather than
        raised, which is exactly why callers could not tell a failed turn from
        a finished one."""
        run_message_id = session.current_turn_user_msg_id
        _was_cancelled = False
        try:
            # The single turn boundary. Every path into a turn passes through
            # here — immediate prompt, queued-popped, answer-resumed and
            # worker-resumed — so this is the one place per-turn state dies.
            #
            # Defense in depth: a turn launched directly by
            # _resume_from_workers (synthesis turn after AWAITING_WORKERS)
            # can race with the suspended turn's finally block that's
            # still settling post-hooks on a separate task. If reflect on
            # the suspended truncated transcript sets reflect_retry_requested
            # AFTER _resume_from_workers' lock-protected reset, the stale
            # True leaks into this fresh turn and causes a spurious retry
            # despite reflect=pass.
            #
            # It also catches the queued-popped path: a verdict=retry from the
            # prior turn that the gate refused (because a queued user message
            # was waiting) must not leak its "previous attempt failed" lessons
            # into the popped turn's scout. prompt() already clears state for
            # the immediate-acceptance path; queued-popped turns enter via
            # _process_pending → _run_agent_safe and bypass it entirely.
            #
            # Deliberately NOT reset here: session.error,
            # session.termination_reason and session.cancel_requested. In the
            # racing case above, the previous turn's _finalize_turn is still
            # reading all three to classify its own completion; clearing them
            # from the incoming turn would make a failed turn look clean.
            # The three dispatch sites clear them under the session lock
            # instead, where no prior turn can still be in flight: prompt(),
            # _process_pending (the queued-popped path) and
            # _resume_from_workers.
            _entry_state = sv2._current_state(session)
            _continues = (
                _entry_state is sv2.SessionStateV2.AWAITING_USER
                or (_entry_state is sv2.SessionStateV2.AWAITING_WORKERS and not interjection)
                or (
                    isinstance(message, str)
                    and (message.startswith(_WORKER_RESUME_PREFIX) or message.startswith(_WORKER_TIMEOUT_PREFIX))
                )
            )
            session.turn = _next_turn_state(session, continues_parked=_continues)
            session.turn.interjection = interjection
            # A turn that continues the task ends the park. An interjection
            # does not: the task is still parked behind it, and its wait
            # ceiling keeps counting from the original park.
            if not interjection:
                session._awaiting_workers_since = None
            elif session._awaiting_workers_since is None:
                session._awaiting_workers_since = time.monotonic()

            # This turn's own execution options go on HERE — at the boundary of
            # the turn that owns them, not when their message was admitted. A
            # message that queued behind someone else's turn no longer changes
            # the model or the tool surface that turn runs under.
            self._apply_execution(session, execution)

            # --- Scout phase ---
            # Distinguish an answer-resumed turn from a fresh user prompt and
            # from a worker-resumed one: the entry state (AWAITING_USER /
            # AWAITING_WORKERS / IDLE_READY) names the true cause, so the
            # state log records it and can chain turns via parent_turn_id.
            start_state = sv2._current_state(session)
            start_reason = (
                "answer-received"
                if start_state is sv2.SessionStateV2.AWAITING_USER
                else (
                    "workers-complete"
                    if start_state is sv2.SessionStateV2.AWAITING_WORKERS and not interjection
                    else "prompt-arrived"
                )
            )

            # Persist the user message immediately so it's visible in the DB
            # during the scout phase — navigating away before scouting finishes
            # would otherwise show an empty chat on return.
            # Only for fresh IDLE_READY turns not already persisted by the caller.
            _pre_saved = pre_saved
            if (start_state is sv2.SessionStateV2.IDLE_READY or interjection) and message and not pre_saved:
                _new_id = await asyncio.to_thread(db.add_message, session.session_id, "user", message)
                # Track for the rapid-fire combiner — if more messages arrive
                # within RAPID_FIRE_WINDOW_SECONDS of this turn starting, they
                # fold into this row rather than queue as a new turn.
                session.last_user_msg_id = _new_id
                session.last_user_msg_at = time.monotonic()
                # Lock in this turn's user msg id NOW, before any later prompt
                # can overwrite session.last_user_msg_id. compile_context and
                # reflect read this to scope to this turn only.
                session.current_turn_user_msg_id = _new_id
                run_message_id = _new_id
                _pre_saved = True

            if session.current_turn_user_msg_id is not None and not _is_worker_timeout(PendingMessage(message or "")):
                session.last_user_turn_started_at = time.monotonic()
            if interjection and session.current_turn_user_msg_id is not None:
                # Marked on the row, so the parked task's record can leave
                # this turn's model calls out of its own window.
                try:
                    await asyncio.to_thread(
                        db.mark_message_interjection, session.session_id, session.current_turn_user_msg_id
                    )
                except Exception as _e:
                    logger.warning("interjection mark failed for %s: %s", session.session_id[:12], _e)
            sv2.transition(session, sv2.SessionStateV2.SCOUTING, start_reason)
            await self._run_scout_and_process(
                session,
                message,
                pre_saved=_pre_saved,
                # Answer-resumed and worker-resumed turns continue the same
                # task — reuse the suspended turn's scout report instead of
                # re-scouting. The 2026-08-28 scout audit measured resume
                # scouts at 17-25s each, and every sampled plan just restated
                # the action the resume message already mandates (call
                # get_worker_result for the listed workers). Gap-1 resumes
                # (parent already idle when workers finished, resume queued
                # as a pending message) enter as "prompt-arrived", so they
                # are recognized by the fixed prefix _build_resume_message
                # stamps. Reuse falls back to a fresh scout whenever
                # last_scout_report is None (restart-lost).
                reuse_scout=not interjection
                and (
                    start_reason in ("answer-received", "workers-complete")
                    or (isinstance(message, str) and message.startswith(_WORKER_RESUME_PREFIX))
                ),
            )

        except asyncio.CancelledError:
            _was_cancelled = True
            session.termination_reason = "cancelled"
            _clear_parked(session)
            current = sv2._current_state(session)
            if current != sv2.SessionStateV2.CANCELLING:
                # Use "cancel-during-pause" for the two paused states — that's
                # the reason name the graph defines for those edges. All other
                # states use the standard "cancel-requested".
                _cancel_reason = (
                    "cancel-during-pause"
                    if current in (sv2.SessionStateV2.PAUSED, sv2.SessionStateV2.PAUSE_REQUESTED)
                    else "cancel-requested"
                )
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.CANCELLING,
                        _cancel_reason,
                        termination_reason=sv2.TerminationReason.CANCELLED,
                    )
                except Exception as _e:
                    logger.error("Cancel transition failed for %s: %s", session.session_id, _e)
            # Cascade cancel to any workers this session is watching. They
            # have no other reason to stop, and leaving them running would
            # both waste tokens and orphan their entries in any other
            # parent's watch-set.
            watched = list(getattr(session, "_watched_worker_ids", set()))
            if watched:
                logger.info(
                    "Parent %s cancelled — cascading to %d watched worker(s)",
                    session.session_id,
                    len(watched),
                )
                for wid in watched:
                    w = self._sessions.get(wid)
                    if w is not None:
                        self.cancel_session(w, cascade=False)
                session._watched_worker_ids.clear()
                self._persist_watched(session)
            session._awaiting_workers_since = None
            logger.info("Session %s agent task cancelled", session.session_id)
        except Exception as e:
            logger.error("Agent error in session %s: %s", session.session_id, e, exc_info=True)
            session.error = str(e)
            # Budget-exhaustion is a special class of error: the user can
            # recover by sending a new message (which resets the wall-clock
            # budget). Classify it before the state transition, because what
            # this turn is called decides whether the goal driving it may
            # continue. A continuation that died on its FIRST acquire was
            # filed as scout_error — not one of the reasons
            # _maybe_enqueue_goal_continuation accepts — so the goal stalled
            # at status=active with its allowance already debited and nothing
            # left to spend it. The wall it hit was the clock, not the scout.
            try:
                from core.llm.semaphore import LLMSessionTimeoutError

                is_budget_exhausted = isinstance(e, LLMSessionTimeoutError)
            except Exception:
                is_budget_exhausted = False

            current = sv2._current_state(session)
            if current == sv2.SessionStateV2.SCOUTING:
                session.termination_reason = "budget_exhausted" if is_budget_exhausted else "scout_error"
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.FINALIZING,
                        # The edge is still "the turn died during scout" —
                        # only the classification of WHY changes.
                        "scout-error",
                        termination_reason=(
                            sv2.TerminationReason.BUDGET_EXHAUSTED
                            if is_budget_exhausted
                            else sv2.TerminationReason.SCOUT_ERROR
                        ),
                    )
                except Exception as _e:
                    logger.error("Scout-error transition failed: %s", _e)
            else:
                session.termination_reason = "budget_exhausted" if is_budget_exhausted else "error"
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.FINALIZING,
                        "agent-error",
                        termination_reason=(
                            sv2.TerminationReason.BUDGET_EXHAUSTED
                            if is_budget_exhausted
                            else sv2.TerminationReason.ERROR
                        ),
                    )
                except Exception as _e:
                    logger.error("Agent-error transition failed: %s", _e)
            session.emit_event({"type": "stream.error", "error": str(e)})

            # Notify the user so they know which session needs a nudge, rather
            # than leaving them to wonder why their conversation went quiet.
            # Worker sessions record nothing: the sessions.timeout category
            # drops them (the orchestrator owns those).
            if is_budget_exhausted:
                _broadcast_session_timeout_notification(session)
        finally:
            # This task owns the run until verification, retries and cleanup
            # have finished. Settle its handle before dispatching another run:
            # reading session.error after queue dispatch reads the next run.
            try:
                await self._finalize_turn(session, message, system_prompt, _was_cancelled)
            except asyncio.CancelledError:
                session.termination_reason = "cancelled"
                session.cancel_requested = False
                session.pause_event.set()
                if sv2._current_state(session) is not sv2.SessionStateV2.IDLE_READY:
                    sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "cancel-timeout")
            except Exception as exc:
                logger.exception("Turn finalization failed for %s", session.session_id)
                session.error = str(exc)
                session.termination_reason = "error"
                current = sv2._current_state(session)
                if current is not sv2.SessionStateV2.IDLE_READY:
                    reason = finalize_failure_reason(current)
                    sv2.transition(session, sv2.SessionStateV2.IDLE_READY, reason)
            finally:
                if run_message_id is not None:
                    try:
                        db.set_message_delivery(session.session_id, [run_message_id], "settled")
                    except Exception:
                        logger.exception("Could not settle message delivery for %s", session.session_id)
                self._restore_agent_model(session)
                self._release_execution(session, execution)
                if execution is not None:
                    termination = session.termination_reason
                    if termination == "cancelled" or session.cancel_requested:
                        result = EXEC_CANCELLED
                    elif session.error or termination in {"error", "scout_error", "compaction_failed", "interrupted"}:
                        result = EXEC_FAILED
                    else:
                        result = EXEC_COMPLETED
                    execution.settle(result, error=session.error, termination_reason=termination)
            if sv2._current_state(session) is not sv2.SessionStateV2.AWAITING_WORKERS:
                # Not parked on workers any more, however the turn ended: a
                # park time left behind would shorten the next park's ceiling.
                session._awaiting_workers_since = None
            if sv2._current_state(session) is sv2.SessionStateV2.AWAITING_WORKERS:
                # Re-parked after an interjection: a message queued meanwhile
                # (or a resume) is dispatched from the parked state.
                await self._process_pending(
                    session,
                    ready_states=(sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_WORKERS),
                )
            else:
                await self._process_pending(session)

    async def _finalize_turn(
        self,
        session: AgentSession,
        message: str,
        system_prompt: str,
        was_cancelled: bool,
    ) -> None:
        """Run post-hooks, verification retries and worker settlement.

        The owning _run_agent_safe frame restores overrides and settles the
        execution before dispatching pending work. Parked user/worker waits
        retain their state; completed turns return to IDLE_READY.
        """
        session.touch()

        # If cancelled, close out via CANCELLING → IDLE_READY, skip post-hooks.
        if was_cancelled or session.cancel_requested:
            session.termination_reason = "cancelled"
            session.pause_event.set()
            current = sv2._current_state(session)
            cancel_reason = "cancel-complete"
            # Clear the cancel flag before every IDLE_READY transition —
            # the invariant check fires if cancel_requested is True on entry.
            session.cancel_requested = False
            if current == sv2.SessionStateV2.CANCELLING:
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.IDLE_READY,
                        "cancel-complete",
                    )
                except Exception as _e:
                    logger.error("Cancel-complete transition failed: %s", _e)
            elif current != sv2.SessionStateV2.IDLE_READY:
                # Race: cancel flag set but we never reached CANCELLING.
                # Use an explicit cancel-timeout edge to IDLE_READY.
                cancel_reason = "cancel-timeout"
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.IDLE_READY,
                        "cancel-timeout",
                    )
                except Exception as _e:
                    logger.error("Cancel-timeout fallback failed: %s", _e)
            # Record a transcript-visible marker so readers see the turn
            # ended in cancellation (not silently dropped). The "notice"
            # role is filtered from LLM context by core/context/compiler.py
            # so it doesn't leak into the next turn's prompt.
            try:
                db.add_message(
                    session.session_id,
                    "notice",
                    f"[turn cancelled — {cancel_reason}]",
                )
            except Exception as _e:
                logger.debug("Cancel notice insert skipped: %s", _e)
            # The /cancel API endpoint already drains pending_messages and
            # writes a "[N queued message(s) dropped]" notice when the
            # queue had entries. We don't redo that here — by the time the
            # agent task's CancelledError reaches this finally, the queue
            # has already been cleared.
            # Clear the turn-scoped user-msg id on cancel.
            session.current_turn_user_msg_id = None
            session.emit_event({"type": "turn.complete"})
            # Even on cancel, if this is a worker, the parent may be
            # watching us via _watched_worker_ids. Without firing the
            # callback here, a parent waiting on a single cancelled
            # worker deadlocks — _on_watched_worker_done is the only
            # path that empties the watch-set and resumes the parent.
            if session.session_type == "worker" and session.parent_session_id:
                self.emit(
                    session.parent_session_id,
                    {
                        "type": "worker.done",
                        "worker_id": session.session_id,
                        "termination_reason": session.termination_reason,
                        "error": session.error,
                    },
                )
                try:
                    await self._on_watched_worker_done(session)
                except Exception as _e:
                    logger.error("Cancel-path watcher notify failed: %s", _e)
                await self._stamp_cancelled_worker(session)
            # A prompt that landed between the cancel endpoint clearing the
            # queue and the task unwinding is a new request, not part of
            # the cancelled turn; without this it sat in an IDLE_READY
            # session's queue until the user's next send.
            return

        # Normal path: if the agent loop returned cleanly we're still in
        # PROCESSING. Transition to FINALIZING with a termination reason
        # derived from what agent.py left in session.termination_reason.
        # If we ended inside COMPACTING (unexpected — compact paths always
        # transition back), route via compaction-failed so reflect
        # classifies honestly.
        current = sv2._current_state(session)
        if current == sv2.SessionStateV2.PAUSE_REQUESTED:
            # A final response has no next round at which to park. Finishing
            # wins over a pause that has not been observed.
            session.pause_event.set()
        if current in TERMINATION_ROUTED_STATES:
            v2_reason, v2_term = _map_termination_to_v2_reason(session.termination_reason)
            try:
                sv2.transition(
                    session,
                    sv2.SessionStateV2.FINALIZING,
                    v2_reason,
                    termination_reason=v2_term,
                )
            except Exception as _e:
                logger.error("Loop-complete transition failed: %s", _e)
        elif current == sv2.SessionStateV2.COMPACTING:
            try:
                sv2.transition(
                    session,
                    sv2.SessionStateV2.FINALIZING,
                    "compaction-failed",
                    termination_reason=sv2.TerminationReason.COMPACTION_FAILED,
                )
            except Exception as _e:
                logger.error("COMPACTING→FINALIZING fallback failed: %s", _e)

        # Post-hooks + Reflect retry loop (same control flow as before)
        reflect_retry_cap = (
            settings.reflect_max_retries_worker if session.session_type == "worker" else settings.reflect_max_retries
        )
        try:
            while True:
                await self._run_post_hooks(session)

                # A user message queued mid-reflect pre-empts any retry (user
                # work takes priority) and the next turn deliberately clears
                # reflect_lessons. Don't let the failed-verification signal
                # vanish silently: drop the retry here with a transcript-
                # visible notice ("notice" rows are filtered from LLM context
                # by the compiler, so nothing leaks into the next turn).
                _turn = session.turn
                if _turn.reflect_retry_requested and session.pending_messages:
                    _turn.reflect_retry_requested = False
                    try:
                        db.add_message(
                            session.session_id,
                            "notice",
                            "[reflect verdict was 'retry', but a queued message pre-empted the retry "
                            "— this turn's outcome is unverified; see the reflect entry above for details]",
                        )
                    except Exception as _e:
                        logger.debug("Dropped-retry notice insert skipped: %s", _e)
                    logger.info(
                        "reflect retry for session %s dropped — queued message takes priority",
                        session.session_id,
                    )

                in_finalizing = sv2._current_state(session) == sv2.SessionStateV2.FINALIZING
                if (
                    _turn.reflect_retry_requested
                    and _turn.reflect_count < reflect_retry_cap
                    and not session.pending_messages
                    and in_finalizing
                ):
                    _turn.reflect_retry_requested = False
                    logger.info("Reflect retry #%d for session %s", _turn.reflect_count, session.session_id)
                    await self._run_agent_retry(session, message, system_prompt)
                    continue
                break
        except asyncio.CancelledError:
            session.termination_reason = "cancelled"
            session.pause_event.set()
            # A cancel arrived during a retry (_run_agent_retry
            # already transitioned the session to CANCELLING and re-raised).
            # Complete the CANCELLING → IDLE_READY arc here so the session
            # doesn't linger in CANCELLING waiting for the 30s reaper timeout.
            _cur = sv2._current_state(session)
            if _cur == sv2.SessionStateV2.CANCELLING:
                try:
                    session.cancel_requested = False  # satisfy IDLE_READY invariant
                    sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "cancel-complete")
                except Exception as _e:
                    logger.error("Cancel-complete (retry cancel) failed for %s: %s", session.session_id, _e)
            elif _cur != sv2.SessionStateV2.IDLE_READY:
                try:
                    session.cancel_requested = False  # satisfy IDLE_READY invariant
                    sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "cancel-timeout")
                except Exception as _e:
                    logger.error("Cancel-timeout (retry cancel) failed for %s: %s", session.session_id, _e)
            session.emit_event({"type": "turn.complete"})
            # Mirror the primary cancel branch: notify any watching parent
            # so it doesn't deadlock waiting on this cancelled worker.
            if session.session_type == "worker" and session.parent_session_id:
                self.emit(
                    session.parent_session_id,
                    {
                        "type": "worker.done",
                        "worker_id": session.session_id,
                        "termination_reason": session.termination_reason,
                        "error": session.error,
                    },
                )
                try:
                    await self._on_watched_worker_done(session)
                except Exception as _e:
                    logger.error("Retry-cancel watcher notify failed: %s", _e)
                await self._stamp_cancelled_worker(session)
            return

        # Stamp the worker's terminal summary file AFTER all reflect retries.
        # Skip when the worker is paused on ask_user — stamping now would
        # write the "I've asked you a question" placeholder as the
        # terminal summary, and the second pass (after the user answers)
        # short-circuits because the file already exists. The real final
        # answer would never make it into the summary file.
        if session.session_type == "worker" and sv2._current_state(session) is not sv2.SessionStateV2.AWAITING_USER:
            try:
                await self._finalize_worker(session)
            except Exception as _fin_err:
                logger.error("Worker finalize failed for %s: %s", session.session_id, _fin_err)

        # Goal continuation (plan 3b): enqueued ONLY here — after the reflect
        # retry loop broke, while still FINALIZING, before pending dispatch.
        # An earlier enqueue would suppress reflect (_run_post_hooks early-
        # returns on pending) or cancel a requested retry.
        # Cron sessions may carry goals too (audit P5): the "overnight
        # unattended" story previously required a human to start a normal
        # session — a scheduled job could never auto-continue its goal.
        # Not after an interjection that leaves watched workers behind: the
        # task it interrupted is parked, not finished. The re-parked parent
        # would pop the continuation as if it were the workers' resume; the
        # turn that does resume the task reaches this check itself.
        _interrupts_parked_task = bool(
            getattr(session.turn, "interjection", False) and getattr(session, "_watched_worker_ids", None)
        )
        if settings.goals_enabled and session.session_type in ("normal", "cron") and not _interrupts_parked_task:
            try:
                await self._maybe_enqueue_goal_continuation(session)
            except Exception as _e:
                logger.warning("Goal continuation check failed for %s: %s", session.session_id[:12], _e)

        # FINALIZING → IDLE_READY — turn fully done. An interjection that
        # ends while watched workers still run parks the parent again.
        _reparked = False
        if sv2._current_state(session) == sv2.SessionStateV2.FINALIZING:
            if self._should_repark(session):
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.AWAITING_WORKERS,
                        "workers-still-pending",
                    )
                    # The same park goes on: its start time is kept, so a
                    # run of interjections cannot push the ceiling out.
                    if session._awaiting_workers_since is None:
                        session._awaiting_workers_since = time.monotonic()
                    _reparked = True
                except Exception as _e:
                    logger.error("Workers-still-pending transition failed: %s", _e)
            if sv2._current_state(session) == sv2.SessionStateV2.FINALIZING:
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.IDLE_READY,
                        "turn-complete",
                    )
                except Exception as _e:
                    logger.error("Turn-complete transition failed: %s", _e)

        # A leg that parked wrote no row: keep its tools for the leg that
        # continues the task. A re-parked interjection wrote its own row.
        if not _reparked and sv2._current_state(session) in (
            sv2.SessionStateV2.AWAITING_USER,
            sv2.SessionStateV2.AWAITING_WORKERS,
        ):
            _park_leg(session)
            if sv2._current_state(session) is sv2.SessionStateV2.AWAITING_WORKERS:
                # A new park (await_workers with suspend): its wait starts now.
                session._awaiting_workers_since = time.monotonic()

        # Clear the turn-scoped user-msg id; the next turn will set its own.
        # Capture it first — the sweep uses it to exclude the just-completed
        # turn's user message from the orphan list (agents that don't write
        # assistant messages, e.g. stubs, would otherwise look like orphans).
        _completed_turn_msg_id = session.current_turn_user_msg_id
        session.current_turn_user_msg_id = None
        session.emit_event({"type": "turn.complete"})

        # Window A recovery: if pending_messages is empty, check the DB for
        # any user message that arrived during post-hooks but was lost from
        # the in-memory queue (e.g., server restarted between the
        # FINALIZING→IDLE_READY write and _process_pending running).
        # Everything below runs after IDLE_READY; an exception here escaped
        # _run_agent_safe's finally and left queued prompts undrained until
        # the next send. Each step is best-effort so _process_pending runs.
        try:
            await self._sweep_db_pending(session, exclude_msg_id=_completed_turn_msg_id)
        except Exception as _e:
            logger.error("Post-turn DB pending sweep failed for %s: %s", session.session_id, _e)

        # Worker-specific: notify the parent session that this worker
        # turn has fully settled. Frontend listens for `worker.done`
        # to close progress indicators on the parent's worker panel.
        # Skip for AWAITING_USER — the worker is paused on ask_user, not
        # done. Without this guard, the parent's _on_watched_worker_done
        # auto-resumes it prematurely, then get_worker_result returns the
        # worker's "I've asked you a question" suspension placeholder
        # instead of the real final answer once the user replies.
        cur_v2 = sv2._current_state(session)
        if (
            session.session_type == "worker"
            and session.parent_session_id
            and cur_v2 is not sv2.SessionStateV2.AWAITING_USER
        ):
            self.emit(
                session.parent_session_id,
                {
                    "type": "worker.done",
                    "worker_id": session.session_id,
                    "termination_reason": session.termination_reason,
                    "error": session.error,
                },
            )
            # Gap 1+2: wake parent if it's watching this worker.
            try:
                await self._on_watched_worker_done(session)
            except asyncio.CancelledError:
                # The parent's cancel cascade reaches this worker's task while
                # the resume it just triggered is mid-transcript-read. The
                # parent's release is already scheduled by _resume_from_workers;
                # re-raise so this task still ends as cancelled rather than
                # looking like a clean finish.
                logger.info(
                    "Post-turn watcher notify cancelled for %s — parent release scheduled",
                    session.session_id[:12],
                )
                raise
            except Exception as _e:
                logger.error("Post-turn watcher notify failed for %s: %s", session.session_id, _e)

        # The owning _run_agent_safe settles its outcome before queue dispatch.

    def _restore_agent_model(self, session: AgentSession) -> None:
        """Release an agent's temporary model choice on every exit, including cancel."""
        # Restore per-session model override AFTER all retries complete.
        if session._model_before_agent_switch is not None:
            before = session._model_before_agent_switch
            session._model_before_agent_switch = None
            # Capture the model that was active during this turn BEFORE restoring
            previous_override = session.model_override
            active_during_turn = previous_override or settings.llm_model
            session.model_override = before if before != "" else None
            before_budget = session._budget_before_agent_switch
            session._budget_before_agent_switch = None
            session.context_budget_override = before_budget if before_budget not in (None, -1) else None
            restored_to = session.model_override or settings.llm_model
            logger.info("Restored per-session model override after agent turn and retries (was: %s)", before or "none")
            session.emit_event(
                {
                    "type": "model.override",
                    "from": active_during_turn,
                    "to": session.model_override,
                    "active": session.model_override is not None,
                }
            )
            # Persist a model_divider so the switch-back is visible after reload.
            # Only write it if the model actually changed (skip no-op restores).
            if active_during_turn != restored_to:
                import json as _json

                try:
                    db.record_model_selection(
                        session.session_id,
                        previous_override,
                        session.model_override,
                        source="turn_restore",
                        persist=False,
                    )
                    db.add_message(
                        session.session_id,
                        "model_divider",
                        "",
                        metadata=_json.dumps(
                            {
                                "from": active_during_turn,
                                "to": restored_to,
                                "active": False,
                                "baseline": settings.llm_model,
                            }
                        ),
                    )
                except Exception as _e:
                    logger.debug("model_divider restore persist failed: %s", _e)

    # Cap on the last-assistant-message slice we persist in an auto-stamp.
    # Set to 2–3× `get_worker_result`'s 3000-char read cap so a future reader-side
    # bump doesn't require re-stamping. Values above this are truncated with a
    # trailing marker to keep the file from ballooning for verbose workers.
    _STAMP_MAX_CHARS = 8000

    def _may_stamp(self, session: AgentSession) -> bool:
        """False once the worker is being deleted or its incognito family is
        being purged. Delete pops the session before its cancel unwinds and
        unlinks the summary file; a stamp written after that would put the
        worker's last text back on disk, past the purge."""
        if self._sessions.get(session.session_id) is not session:
            return False
        try:
            row = db.get_session(session.session_id)
            if row is None:
                return False
            root = row.get("incognito_root")
            if root:
                root_row = row if root == session.session_id else db.get_session(root)
                if root_row is None or root_row.get("purging_at"):
                    return False
        except Exception as e:  # noqa: BLE001 — unknown means do not write
            logger.debug("stamp check failed for %s: %s", session.session_id[:12], e)
            return False
        return True

    async def _stamp_cancelled_worker(self, session: AgentSession) -> None:
        """Write a cancelled worker's stamp: a CANCELLED header, its last
        text and the files it wrote. Runs after the cancel settled and the
        parent was told, never before, so a failure here cannot hold either
        up. A report the worker wrote itself is left alone."""
        if not self._may_stamp(session):
            return
        try:
            await self._finalize_worker(session)
        except asyncio.CancelledError:
            logger.info("Cancelled-worker stamp interrupted for %s", session.session_id[:12])
            raise
        except Exception as _e:
            logger.error("Cancelled-worker stamp failed for %s: %s", session.session_id, _e)

    async def _finalize_worker(self, session: AgentSession) -> None:
        """Ensure a worker's run ends with a report at the path its record names.

        If the worker wrote its own report, leave it alone. Otherwise write a
        sentinel-prefixed file containing the last assistant message so
        `get_worker_result` has something reliable to return.

        The path comes from the run record, not from `settings.workspace_dir`:
        a worker in a space writes its report into the space home, and stamping
        the global root instead fabricated a second "report" out of the last
        chat line while the real one sat unread (H08).
        """
        from pathlib import Path as _P

        from core.extensions.orchestration import report as _wreport
        from core.extensions.orchestration import worker_trust as _worker_trust

        reason = session.termination_reason

        existing = await asyncio.to_thread(_wreport.resolve_report, session.session_id)
        if existing is not None:
            # The worker wrote its own report: leave the bytes alone, but bind
            # this run's grade to them. That binding is what lets a later read
            # say "this changed after it was graded" instead of serving an
            # edited artifact under an old verdict (H10).
            _trust = await asyncio.to_thread(
                _worker_trust, session.session_id, term_reason=reason, include_history=False
            )
            await asyncio.to_thread(
                _wreport.record_grade,
                session.session_id,
                verdict=_trust.verdict,
                verification=_trust.verification,
                artifact=existing.path,
            )
            return

        _run = await asyncio.to_thread(_wreport.load_run, session.session_id)
        summary_path = _P(
            (_run or {}).get("report_path")
            or (
                _P(session.workspace_override or session.workspace_home or settings.workspace_dir)
                / _wreport.report_name(session.session_id)
            )
        )
        workspace = summary_path.parent

        # Grab the last assistant message as the best-available content.
        last_text = ""
        try:
            messages = await asyncio.to_thread(db.get_messages, session.session_id, last=100)
            for m in reversed(messages):
                if m["role"] == "assistant" and m.get("content"):
                    last_text = m["content"]
                    break
        except Exception as e:
            logger.debug("Worker finalize: could not read messages for %s: %s", session.session_id, e)

        # The header is the SAME record-derived state get_worker_result and the
        # parent's resume manifest read. Three independently-written headers is
        # how a cancelled run came to be stamped under an earlier run's pass.
        # termination_reason survives the turn's return to IDLE_READY; the
        # state itself says nothing by now.
        trust = await asyncio.to_thread(
            _worker_trust,
            session.session_id,
            term_reason=reason,
            error=session.error or "",
            include_history=False,
        )
        header = trust.interruption_note() + trust.verification_note()
        if trust.verdict == "escalate":
            header += (
                "# Output below is the last assistant message — may not be the "
                "actual deliverable. Use get_worker_transcript for the full stream.\n"
            )
        if not header:
            # A clean result. This file is ours and says so — and says which
            # record it rests on: deterministic checks, or (legacy) a grade.
            if trust.source == "checks":
                basis = "checks passed" if trust.verdict == "pass" else "no automated checks applied"
            else:
                basis = f"reflect={trust.verdict}" if trust.verdict else "no grade"
            # Neutral wording: "AUTO-STAMPED" read to models as a warning.
            header = _wreport.stamp_header(basis)

        truncated = len(last_text) > self._STAMP_MAX_CHARS
        body = last_text[: self._STAMP_MAX_CHARS] if last_text else "(no assistant output)"
        if truncated:
            body += "\n[truncated]"
        # The last message alone did not say what the worker produced: a
        # parent read "(no assistant output)" over a run that had written its
        # files, and redid them. The stamp names the files this run wrote.
        from core.extensions.orchestration import written_files_block as _files_block

        files_block = await asyncio.to_thread(_files_block, session.session_id)
        if files_block:
            body += "\n\n" + files_block

        # A cancelled worker is stamped after its cancel settled, so a
        # resume_worker can have opened the next run meanwhile. Writing now
        # would put this run's stamp at the new run's report path.
        _run_now = await asyncio.to_thread(_wreport.load_run, session.session_id)
        if (_run or {}).get("seq") != (_run_now or {}).get("seq"):
            logger.info("Worker %s: stamp skipped — a new run opened meanwhile", session.session_id[:12])
            return
        # A delete or purge can start during the awaits above.
        if not await asyncio.to_thread(self._may_stamp, session):
            logger.info("Worker %s: stamp skipped — the session is being deleted", session.session_id[:12])
            return

        def _write() -> None:
            workspace.mkdir(parents=True, exist_ok=True)
            summary_path.write_text(header + body)

        try:
            await asyncio.to_thread(_write)
            # Record that WE wrote this header, over these exact bytes. That
            # record is what makes the stamp recognizable without trusting the
            # file's first line — the line a worker can author itself.
            await asyncio.to_thread(_wreport.record_stamp, session.session_id, artifact=summary_path, header=header)
            await asyncio.to_thread(
                _wreport.record_grade,
                session.session_id,
                verdict=trust.verdict,
                verification=trust.verification,
                artifact=summary_path,
            )
            logger.info(
                "Auto-stamped worker summary for %s (reason=%s, truncated=%s)",
                session.session_id,
                reason,
                truncated,
            )
        except Exception as e:
            logger.error("Failed to auto-stamp worker summary for %s: %s", session.session_id, e)

    async def _run_scout_and_process(
        self,
        session: AgentSession,
        message: str,
        *,
        pre_saved: bool = False,
        is_retry: bool = False,
        reuse_scout: bool = False,
    ) -> None:
        """Shared scout → PROCESSING → agent runner pipeline.

        Caller must have already transitioned the session to SCOUTING. This
        coroutine handles everything from emitting scout.start through calling
        _agent_runner. Exceptions propagate to the caller's except/finally
        block unchanged.

        reuse_scout: skip the scout run and reuse session.last_scout_report
        (answer-resumed turns — same task, same tool surface; a full re-scout
        only adds latency to the most interactive path). Falls back to a
        normal scout when no prior report exists (e.g. server restarted while
        the question was pending).
        """
        session.emit_event({"type": "scout.start"})
        _check_session_budget_or_raise(session.session_id)

        from core.scout.runner import build_session_brief, run_scout

        retry_directive = _build_retry_directive(session)

        reused_prior = False
        if reuse_scout and session.last_scout_report is not None:
            scout_report = session.last_scout_report
            reused_prior = True
        else:
            effective_budget = session.context_budget_override or settings.context_budget
            # Off-loop: the brief loads and tokenizes the full message history.
            brief = await asyncio.to_thread(build_session_brief, session.session_id, context_budget=effective_budget)

            scout_message = message
            if retry_directive:
                scout_message = f"{message}\n\n{retry_directive}"

            scout_report = await run_scout(
                session.session_id,
                scout_message,
                brief,
                emit=session.emit_event,
                is_retry=is_retry,
            )
            session.last_scout_report = scout_report

        # Scheduled-job allow-list (C1): drop recommendations the schema will
        # mechanically refuse anyway, so the plan the agent reads and the tool
        # surface it gets never contradict. Applied to every report source —
        # LLM, cache, fallback, reused-prior — at this single choke point.
        allowlist = getattr(session, "tool_allowlist", None)
        if allowlist and scout_report.recommended_tools:
            dropped = [t for t in scout_report.recommended_tools if t not in allowlist]
            if dropped:
                scout_report.recommended_tools = [t for t in scout_report.recommended_tools if t in allowlist]
                logger.info(
                    "Scout recommendations outside job allow-list dropped for %s: %s",
                    session.session_id[:12],
                    ", ".join(sorted(dropped)),
                )

        # Stamp the corrective signal onto the report the AGENT reads. Routing
        # it through the scout's message alone meant it survived only if the
        # scout LLM echoed it into approach_guidance — and scout bypass (which
        # fires on retries of short messages), timeout, the deterministic
        # fallback and cache hits all skip that LLM entirely, so the retry
        # re-ran a byte-identical turn. Always assigned, including the empty
        # case: reports are cached and reused, and a stale directive must not
        # outlive the retry that produced it.
        scout_report.retry_directive = retry_directive

        import json

        scout_event = {
            "type": "scout.done",
            "reused_prior": reused_prior,
            "tools": scout_report.recommended_tools,
            "tool_rationale": scout_report.tool_rationale,
            "approach": scout_report.approach_guidance,
            "memory": scout_report.memory_context[:500] if scout_report.memory_context else "",
            "model": scout_report.recommended_model,
            "model_rationale": scout_report.model_rationale,
            "identity": scout_report.identity[:200] if scout_report.identity else "",
            "skills": scout_report.recommended_skills,
            "skill_rationale": scout_report.skill_rationale,
            "injected_skill_name": scout_report.injected_skill_name,
            # A keyword-matched pointer when the scout named no skill (not auto-loaded).
            "suggested_skill": getattr(scout_report, "suggested_skill", "") or "",
            "suggested_skill_source": getattr(scout_report, "suggested_skill_source", "") or "",
            "from_cache": scout_report.from_cache,
            "from_fallback": scout_report.from_fallback,
            # Why the deterministic report was used — "bypass" (cheap turn,
            # skipped on purpose) or "degraded" (scout ran and produced nothing
            # usable); None for a real scout report. Lets the box count them.
            "fallback_reason": (
                (getattr(scout_report, "fallback_reason", "") or "degraded") if scout_report.from_fallback else None
            ),
            "latency_ms": scout_report.scout_latency_ms,
            "scout_model": scout_report.scout_model,
            # Observability fields (2026-08-28 scout audit): these existed on
            # the report but never reached the event, so the UI and every
            # audit had to reconstruct them from post-mortems.
            "task_type": getattr(scout_report, "task_type", ""),
            "execution_mode": scout_report.execution_mode,
            "viability": scout_report.viability,
            "scout_rounds": getattr(scout_report, "scout_rounds", 0),
            "scout_prompt_tokens": scout_report.scout_tokens.prompt_tokens,
            "scout_completion_tokens": scout_report.scout_tokens.completion_tokens,
        }
        session.emit_event(scout_event)
        db.add_message(session.session_id, "scout", json.dumps(scout_event))

        sv2.transition(session, sv2.SessionStateV2.PROCESSING, "scout-done")

        await self._agent_runner(
            session_id=session.session_id,
            message=message,
            session=session,
            pre_saved=pre_saved,
            is_retry=is_retry,
        )

    async def _run_agent_retry(
        self,
        session: AgentSession,
        message: str,
        system_prompt: str,
    ) -> None:
        """Run scout → agent for a retry. Entered while the caller's session
        is in FINALIZING; exits back in FINALIZING so the caller's post-hooks
        loop can re-run."""
        session.error = None  # Clear previous error for fresh retry
        try:
            # FINALIZING → SCOUTING (new retry_index for the state log)
            sv2.transition(session, sv2.SessionStateV2.SCOUTING, "reflect-retry")

            await self._run_scout_and_process(session, message, is_retry=True)

        except asyncio.CancelledError:
            session.termination_reason = "cancelled"
            logger.info("Reflect retry cancelled for session %s", session.session_id)
            # Route through CANCELLING — outer _run_agent_safe cancel-finally
            # will terminate cleanly. COMPACTING is included because the retry's
            # agent runner can enter that sub-state during context compaction.
            # PAUSED/PAUSE_REQUESTED use "cancel-during-pause" (the graph's
            # reason name for those from-states).
            current = sv2._current_state(session)
            if current in (
                sv2.SessionStateV2.SCOUTING,
                sv2.SessionStateV2.PROCESSING,
                sv2.SessionStateV2.COMPACTING,
            ):
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.CANCELLING,
                        "cancel-requested",
                        termination_reason=sv2.TerminationReason.CANCELLED,
                    )
                except Exception as _e:
                    logger.error("Retry cancel transition failed: %s", _e)
            elif current in (sv2.SessionStateV2.PAUSED, sv2.SessionStateV2.PAUSE_REQUESTED):
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.CANCELLING,
                        "cancel-during-pause",
                        termination_reason=sv2.TerminationReason.CANCELLED,
                    )
                except Exception as _e:
                    logger.error("Retry cancel (pause) transition failed: %s", _e)
            raise  # outer finally handles the terminal IDLE_READY transition
        except Exception as e:
            logger.error("Reflect retry error in session %s: %s", session.session_id, e)
            session.error = str(e)
            current = sv2._current_state(session)
            try:
                if current == sv2.SessionStateV2.SCOUTING:
                    session.termination_reason = "scout_error"
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.FINALIZING,
                        "scout-error",
                        termination_reason=sv2.TerminationReason.SCOUT_ERROR,
                    )
                else:
                    session.termination_reason = "error"
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.FINALIZING,
                        "agent-error",
                        termination_reason=sv2.TerminationReason.ERROR,
                    )
            except Exception as _e:
                logger.error("Retry error transition failed: %s", _e)
            session.emit_event({"type": "stream.error", "error": str(e)})
        finally:
            # Caller expects us to end in FINALIZING so post-hooks can re-run.
            current = sv2._current_state(session)
            if current == sv2.SessionStateV2.PAUSE_REQUESTED:
                session.pause_event.set()
            if current in TERMINATION_ROUTED_STATES:
                v2_reason, v2_term = _map_termination_to_v2_reason(session.termination_reason)
                try:
                    sv2.transition(
                        session,
                        sv2.SessionStateV2.FINALIZING,
                        v2_reason,
                        termination_reason=v2_term,
                    )
                except Exception as _e:
                    logger.error("Retry→FINALIZING transition failed: %s", _e)

    async def _on_watched_worker_done(self, worker_session: AgentSession) -> None:
        """Called when a worker completes its turn. If the parent is watching
        this worker, removes it from the watch-set and resumes the parent when
        the set empties."""
        from sessions import state_v2 as sv2

        parent_id = worker_session.parent_session_id
        if not parent_id:
            return
        parent = self.get(parent_id)
        if parent is None:
            # Reaped from memory while the worker flew on (idle parent, tab
            # closed). The row still exists, so revive it the same way boot
            # reconcile does — otherwise the finished result landed nowhere.
            row = await asyncio.to_thread(db.get_session, parent_id)
            if row is None:
                return
            parent = self.get_or_create(parent_id)
        watched: set = getattr(parent, "_watched_worker_ids", set())
        if worker_session.session_id not in watched and _purge_claimed(parent, worker_session.session_id):
            # A purge (the reaper, a re-parking interjection, a sibling's
            # callback) saw this worker settled, took it out of the watch
            # set and fired the resume itself. This callback is the same
            # completion arriving second: another resume would run twice.
            logger.info(
                "Worker %s finished: already counted by a watch-set purge on %s — no second resume",
                worker_session.session_id[:12],
                parent_id[:12],
            )
            return
        if worker_session.session_id not in watched:
            # Unwatched worker (spawned without auto_resume_parent). If the
            # parent is watching nothing and already sits idle — typically a
            # turn that hit the round cap and ended while the worker flew on
            # (field case: cd82 parent 41e10cf3c7bd, worker ef7758503a20) —
            # the finished result would otherwise land nowhere: no resume,
            # no notification, the parent never learns. Route it through the
            # documented Gap-1 idle-resume instead. A parent that is mid-turn,
            # awaiting the user, or deliberately watching OTHER workers keeps
            # the old semantics.

            if worker_session.termination_reason == "cancelled":
                # A cancelled worker has nothing to synthesize. This is also
                # the tail of the parent's own cancel: the cascade fires,
                # the parent finalizes to IDLE_READY (resetting the
                # cancel_requested flag _resume_from_workers guards on), and
                # only THEN do the workers unwind and land here — resuming
                # would start a fresh turn re-planning what the user stopped.
                return
            if not watched and sv2._current_state(parent) is sv2.SessionStateV2.IDLE_READY:
                logger.info(
                    "Unwatched worker %s finished with parent %s idle — Gap-1 resume",
                    worker_session.session_id[:12],
                    parent_id[:12],
                )
                await self._resume_from_workers(parent)
            return
        watched.discard(worker_session.session_id)
        getattr(parent, "_purged_watch_at", {}).pop(worker_session.session_id, None)
        _mark_finished_watch(parent, (worker_session.session_id,))
        self._persist_watched(parent)
        if watched:
            # Purge any stale IDs for workers that already completed but were
            # added to the watch-set after they fired (race condition). Without
            # this, a non-empty set of stale IDs permanently blocks resume.
            stale = set()
            for wid in list(watched):
                w = self.get(wid)
                if w is None:
                    stale.add(wid)  # reaped = done
                    continue
                # Started-then-settled OR a never-started worker that was
                # marked errored by spawn-time cleanup. Either way it will
                # never fire its own callback, so purge it.
                if _resident_worker_settled(w):
                    stale.add(wid)
            if stale:
                watched -= stale
                _mark_finished_watch(parent, stale)
                _mark_purged_watch(parent, (self.get(wid) for wid in stale))
                self._persist_watched(parent)
            if watched:
                return  # other workers still outstanding
        if (
            worker_session.termination_reason == "cancelled"
            and sv2._current_state(parent) is not sv2.SessionStateV2.AWAITING_WORKERS
        ):
            # The set drained on a cancel and the parent is not parked
            # waiting for it: nothing to resume (see the unwatched branch).
            return
        # Hand off to resume — extends LLM budget and starts/queues the
        # synthesis turn.
        await self._resume_from_workers(parent)

    def _should_repark(self, session: AgentSession) -> bool:
        """True when a finishing interjection turn must park on its workers
        again: watched workers are still running and the turn ended clean.

        Purges settled workers from the watch set first (their callback may
        have been missed). If that empties a non-empty set, the resume is
        scheduled here, since nothing else would fire it."""
        if not getattr(session.turn, "interjection", False):
            return False
        if session.error or session.cancel_requested or session.termination_reason == "cancelled":
            return False
        watched = session._watched_worker_ids
        if not watched:
            return False
        stale = {wid for wid in watched if (w := self.get(wid)) is None or _resident_worker_settled(w)}
        if stale:
            watched -= stale
            _mark_finished_watch(session, stale)
            _mark_purged_watch(session, (self.get(wid) for wid in stale))
            self._persist_watched(session)
            if not watched:
                self._spawn_detached(self._resume_from_workers(session), "resume-from-workers")
                return False
        return bool(watched)

    def _worker_results_already_collected(self, parent: AgentSession) -> bool:
        """True when the parent's current turn already read every worker's
        result, so a resume message would only ask it to repeat itself.

        Scans the assistant rows since the last real (non-resume) user message
        for get_worker_result calls naming each id the resume message would
        list. Blocking DB read — callers run it off the loop.
        """
        import json as _json

        from core.llm.types import is_rejected_call

        ids = list(parent.worker_ids or [])
        if not ids:
            return False
        try:
            rows = db.get_messages(parent.session_id, last=200)
        except Exception as e:
            logger.debug("resume-skip check failed for %s: %s", parent.session_id, e)
            return False
        start = 0
        for idx in range(len(rows) - 1, -1, -1):
            row = rows[idx]
            if row.get("role") == "user" and not str(row.get("content") or "").startswith(_WORKER_RESUME_PREFIX):
                start = idx
                break
        collected: set[str] = set()
        for row in rows[start:]:
            if row.get("role") != "assistant" or not row.get("tool_calls"):
                continue
            try:
                raw = row["tool_calls"]
                calls = _json.loads(raw) if isinstance(raw, str) else raw
            except (ValueError, TypeError):
                continue
            for call in calls or []:
                if not isinstance(call, dict) or is_rejected_call(call):
                    continue
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                if (fn.get("name") or call.get("name")) != "get_worker_result":
                    continue
                args = fn.get("arguments") if fn else call.get("arguments")
                text = args if isinstance(args, str) else _json.dumps(args or {})
                collected.update(wid for wid in ids if wid in text)
        return all(wid in collected for wid in ids)

    def _build_resume_message(self, parent: AgentSession) -> str:
        """Compose the synthetic message a parent receives on resume.

        Includes a per-worker terminal status (reflect verdict, error,
        cancellation) so the LLM is forced to acknowledge non-pass outcomes
        instead of having to discover them by reading get_worker_result()."""
        # The inventory is the durable one. worker_ids is memory-only, so a
        # restarted parent used to be handed "0 total" and then ordered to
        # collect every worker "listed above".
        inventory = self.worker_inventory(parent)
        # Only what the parent still has to read: the watched workers that
        # just finished and any worker whose result was never collected. The
        # whole inventory used to be listed with "MUST read every worker
        # listed", so a parent on its third batch re-read the first two.
        listed, running, rows = self._resume_worker_sets(parent, inventory)
        earlier = len(inventory) - len(listed) - len(running)
        lines = [
            f"{_WORKER_RESUME_PREFIX} — {len(listed)} to read, {len(running)} still running, {len(inventory)} total]",
        ]
        if not listed:
            lines.append("No finished worker has an unread result.")
        status_lines, problem_workers = self._worker_status_lines(listed, rows)
        lines.extend(status_lines)
        if running:
            lines.append(
                f"{len(running)} worker(s) are still running and are not listed: {', '.join(running)}. "
                "Do not call get_worker_result on them; use check_workers or await_workers."
            )
        if earlier > 0:
            lines.append(f"{earlier} earlier worker(s) already read: not listed.")
        if listed:
            lines.append(
                "Call get_worker_result(worker_id) for each worker (use the full id "
                "exactly as listed above) to read its full output."
            )
        if problem_workers:
            lines.append(f"⚠ Inspect transcripts before proceeding for: {', '.join(problem_workers)}.")
        lines.append(
            "\n⚠ TASK PRIORITY: This message resumes your active task. You MUST call "
            "get_worker_result() for every worker listed above before addressing any "
            "other messages in context. Complete the original task first — any injected "
            "messages are secondary and should be handled only after the primary "
            "deliverable is done."
        )
        return "\n".join(lines)

    def _build_timeout_message(self, parent: AgentSession, waited: int, reason: str, stall: int = 0) -> str:
        """The note a parent gets when its worker wait times out.

        Lists what is ready to read and what is still running (with how
        long each has gone without progress), and which rule fired. Blocking
        DB reads — callers run it off the loop."""
        inventory = self.worker_inventory(parent)
        watched = set(getattr(parent, "_watched_worker_ids", ()) or ())
        listed, running, rows = self._resume_worker_sets(parent, inventory)
        why = (
            f"no watched worker made progress for {stall}s"
            if reason == "stall"
            else f"the wait reached its {waited}s ceiling while workers were still working"
        )
        lines = [
            f"{_WORKER_TIMEOUT_PREFIX} after {waited}s — {why}; "
            f"{len(listed)} to read, {len(running)} still running]",
        ]
        status_lines, problem_workers = self._worker_status_lines(listed, rows)
        lines.extend(status_lines)
        for wid in running:
            w = self.get(wid)
            tag = " (watched)" if wid in watched else ""
            if w is not None:
                lines.append(f"  - {wid}{tag}: still running, {int(worker_stall_seconds(w))}s without progress")
            else:
                lines.append(f"  - {wid}{tag}: still running")
        if listed:
            lines.append("Call get_worker_result(worker_id) for each finished worker listed above.")
        if problem_workers:
            lines.append(f"⚠ Inspect transcripts before proceeding for: {', '.join(problem_workers)}.")
        lines.append(
            "Running workers are still watched: a resume arrives when they finish. Use check_workers() "
            "to inspect them, and decide whether to wait, cancel, or proceed without them."
        )
        return "\n".join(lines)

    async def _queue_worker_timeout(self, session: AgentSession, waited: int, reason: str, stall: int) -> None:
        """Build the worker-timeout note off the loop, queue it and drain."""
        finished_snap = frozenset(session._finished_watch_ids)
        try:
            msg = await asyncio.to_thread(self._build_timeout_message, session, waited, reason, stall)
        except Exception as e:
            logger.error("worker-timeout note failed for %s: %s", session.session_id, e)
            msg = (
                f"{_WORKER_TIMEOUT_PREFIX} after {waited}s]\n"
                "Use check_workers() to inspect your workers and call get_worker_result(worker_id) "
                "for any that finished."
            )
        _consume_finished_watch(session, finished_snap)
        watched = frozenset(session._watched_worker_ids)
        if any(_is_worker_timeout(e) for e in session.pending_messages):
            return  # one note is enough
        # The timeout moved the session to IDLE_READY before this note was
        # built, so a prompt that arrived in between has already started a
        # turn. That turn, like a real message still waiting in the queue,
        # gets the note as an injected harness row: queued behind it, the
        # note would run as a turn of its own, answering an outdated question.
        live = self._turn_in_flight(session)
        if live or any(PendingMessage.coerce(e).msg_id is not None for e in session.pending_messages):
            meta = {
                "injected": True,
                "delivery_kind": "correction",
                "delivery_status": "pending",
                "origin": "harness",
            }
            try:
                await asyncio.to_thread(db.add_message, session.session_id, "user", msg, metadata=json.dumps(meta))
                if live and self._turn_in_flight(session):
                    session.turn.user_row_version += 1
            except Exception as e:
                logger.error("worker-timeout note insert failed for %s: %s", session.session_id, e)
        else:
            session.pending_messages.append(
                PendingMessage(msg, None, False, time.monotonic(), watch_key=watched or None)
            )
        await self._process_pending(session)

    def _worker_settled(self, wid: str, row: dict | None = None) -> bool:
        """True when worker `wid` ran (or failed) and has settled: it will
        not produce more output without a new prompt. Resident workers are
        read from memory; others from the durable row and state log, the
        same test check_workers uses. Blocking DB read for non-resident ids."""
        w = self.get(wid)
        if w is not None:
            return _resident_worker_settled(w)
        if row is None:
            row = db.get_session(wid) or {}
        if (row.get("state_v2") or "idle_ready") != sv2.SessionStateV2.IDLE_READY.value:
            return False
        try:
            return db.latest_turn_id(wid) > 0 or bool(db.recent_termination_reasons(wid, 1))
        except Exception:
            return False

    def _resume_worker_sets(self, parent: AgentSession, inventory: list[str]):
        """Split the inventory for a resume or timeout note.

        Returns (listed, running, rows). `listed` is the settled workers the
        parent still has to read: never consumed, or finished again after
        the last read. `running` is the workers that have not settled.
        Blocking DB reads — callers run it off the loop."""
        finished = frozenset(getattr(parent, "_finished_watch_ids", ()) or ())
        finished_at = dict(getattr(parent, "_finished_watch_at", None) or {})
        rows: dict[str, dict] = {}
        listed: list[str] = []
        running: list[str] = []
        for wid in inventory:
            row = db.get_session(wid) or {}
            rows[wid] = row
            if not self._worker_settled(wid, row):
                if not row.get("abandoned_at"):
                    running.append(wid)
                continue
            if row.get("abandoned_at"):
                continue
            consumed = row.get("result_consumed_at")
            if not consumed:
                listed.append(wid)
                continue
            if wid in finished:
                fin = finished_at.get(wid)
                cons = _iso_to_epoch(consumed)
                if fin is not None and cons is not None and fin > cons:
                    listed.append(wid)
        return listed, running, rows

    def _worker_status_lines(self, listed: list[str], rows: dict) -> tuple[list[str], list[str]]:
        """One status line per listed worker, plus the ids that need a look."""
        lines: list[str] = []
        problem_workers: list[str] = []
        for wid in listed:
            w = self.get(wid)
            row = rows.get(wid) or {}
            # Run-scoped: a grade recorded below this run's message boundary
            # graded earlier output, so it does not certify what the parent is
            # about to synthesize (H10). The same scoping get_worker_result and
            # the finalize stamp use — three readers, one record.
            verdict: str | None = None
            verification = ""
            try:
                from core.extensions.orchestration import report as _wreport

                _current, _stale, _stale_seq = _wreport.run_scoped_reflect(wid)
                verdict = (_current or {}).get("verdict")
                verification = (_current or {}).get("verification") or ""
                if verdict is None and _stale:
                    verdict = "stale"
            except Exception as _e:
                logger.debug("resume manifest verdict lookup failed for %s: %s", wid, _e)
            # Terminal metadata comes from the durable log whenever memory has
            # none — a hydrated worker's object is real but incomplete, and the
            # old `w is None` test could never reach the durable answer.
            tr = (w.termination_reason if w is not None else None) or _durable_termination(wid) or "unknown"
            err = w.error if w is not None else None
            # Model and kind say who produced the output being synthesized.
            ident = ", ".join(x for x in ((row.get("worker_kind") or ""), (row.get("model_override") or "")) if x)
            suffix = f" [{ident}]" if ident else ""
            # Use the full worker id in the listing — earlier versions truncated
            # to wid[:8] for readability, but the agent then passed that short
            # form to get_worker_result and matched no row, returning a bogus
            # "no output" for workers that had real transcripts.
            if err:
                lines.append(f"  - {wid}{suffix}: ERROR — {err[:80]}")
                problem_workers.append(wid)
            elif tr == "cancelled":
                lines.append(f"  - {wid}{suffix}: CANCELLED")
                problem_workers.append(wid)
            elif tr == "interrupted":
                lines.append(f"  - {wid}{suffix}: INTERRUPTED (the server restarted mid-turn)")
                problem_workers.append(wid)
            elif verdict == "flagged":
                _why = ((_current or {}).get("reasoning") or "")[:160]
                lines.append(f"  - {wid}{suffix}: CHECKS FLAGGED — {_why}")
                problem_workers.append(wid)
            elif verdict == "unchecked" and tr == "complete":
                lines.append(f"  - {wid}{suffix}: complete (no automated checks applied)")
            elif verdict == "escalate":
                lines.append(f"  - {wid}{suffix}: ESCALATED — needs review")
                problem_workers.append(wid)
            elif verdict == "retry":
                lines.append(f"  - {wid}{suffix}: UNVERIFIED (retries exhausted)")
                problem_workers.append(wid)
            elif verdict == "stale":
                lines.append(f"  - {wid}{suffix}: UNVERIFIED (its last grade was of an earlier run)")
                problem_workers.append(wid)
            elif tr in ("round_ceiling", "stuck_loop", "budget_exhausted", "compaction_failed", "reasoning_cap"):
                lines.append(f"  - {wid}{suffix}: INCOMPLETE ({tr} — a hard cap, not completion)")
                problem_workers.append(wid)
            elif verdict == "pass" and verification and verification != "verified":
                # A downgraded grade is pass for control flow only (H11).
                lines.append(f"  - {wid}{suffix}: pass but UNVERIFIED (verification={verification})")
                problem_workers.append(wid)
            elif verdict == "pass":
                lines.append(f"  - {wid}{suffix}: pass")
            elif tr == "complete":
                lines.append(f"  - {wid}{suffix}: complete (no reflect verdict)")
            else:
                lines.append(f"  - {wid}{suffix}: {tr}")
        return lines, problem_workers

    async def _settle_cancelled_awaiting_workers_locked(self, parent: AgentSession) -> bool:
        """Release a parent parked in AWAITING_WORKERS whose turn was cancelled.

        Caller holds `parent.lock`. Returns True when it did the release.

        A parent suspended on await_workers has no task of its own, so every
        cancel path's `task.cancel()` is a no-op for it and nothing walks it
        back to IDLE_READY. Until this existed the only exit was the reaper's
        empty-watch-set safety net, thirty minutes later, and a prompt sent
        meanwhile queued behind a session that was never going to run.
        """
        if sv2._current_state(parent) is not sv2.SessionStateV2.AWAITING_WORKERS:
            return False
        try:
            sv2.transition(
                parent,
                sv2.SessionStateV2.CANCELLING,
                "cancel-requested",
                termination_reason=sv2.TerminationReason.CANCELLED,
            )
            sv2.transition(
                parent,
                sv2.SessionStateV2.IDLE_READY,
                "cancel-complete",
            )
        except Exception as _e:
            logger.error(
                "Cancel-after-workers transition failed for %s: %s",
                parent.session_id,
                _e,
            )
        # The watch-set is what a later worker callback resumes against, and
        # what the reaper reads to decide a parked session is stuck. A
        # cancelled turn wants neither.
        parent._watched_worker_ids.clear()
        _clear_finished_watch(parent)
        parent._awaiting_workers_since = None
        _clear_parked(parent)
        self._persist_watched(parent)
        parent.emit_event({"type": "turn.complete"})
        try:
            await asyncio.to_thread(
                db.add_message,
                parent.session_id,
                "notice",
                "[turn cancelled — workers cascade-cancelled by user]",
            )
        except Exception as _e:
            logger.debug("Cascade-cancel notice insert skipped: %s", _e)
        return True

    async def _settle_cancelled_awaiting_workers(self, parent: AgentSession) -> bool:
        """Lock-taking form of _settle_cancelled_awaiting_workers_locked.

        Idempotent: whichever of the cancel routes, the resume path and the
        finishing worker gets there first does the release, the rest see a
        state that is no longer AWAITING_WORKERS and no-op.
        """
        async with parent.lock:
            return await self._settle_cancelled_awaiting_workers_locked(parent)

    async def _resume_from_workers(self, parent: AgentSession) -> None:
        """Re-enter the parent session after all watched workers have completed.
        Handles two cases: parent suspended in AWAITING_WORKERS (Gap 2), or
        parent already returned to IDLE_READY and the result arrives async (Gap 1).

        If the parent has cancel_requested set, we skip the resume entirely.
        The cancel cascade fires worker cancels which then trigger this callback
        via _on_watched_worker_done — without this guard, the parent would
        re-enter SCOUTING and start a NEW turn (commonly spawning fresh workers
        to redo the cancelled work), defeating the user's cancel intent."""
        if self.shutting_down:
            return
        if parent.cancel_requested:
            logger.info(
                "Resume-from-workers skipped for %s — cancel_requested is set",
                parent.session_id,
            )
            # Honor the cancel: drive the parent back to IDLE_READY if it's
            # still suspended in AWAITING_WORKERS (no other path will).
            await self._settle_cancelled_awaiting_workers(parent)
            return

        # Workers may have run for a long time, draining the parent's LLM
        # budget. Extend it before the synthesis turn so scout doesn't
        # immediately raise LLMSessionTimeoutError. Mirrors the spawn-time
        # extension in core/extensions/orchestration/spawn_worker.
        try:
            from core.llm.client import extend_session_budget as _extend

            base = float(settings.llm_session_timeout) if settings.llm_session_timeout > 0 else 0.0
            if base > 0:
                _extend(parent.session_id, base * 2)
        except Exception as _ext_err:
            logger.debug("Resume-from-workers budget extend failed: %s", _ext_err)

        deferred_task: asyncio.Task | None = None
        try:
            async with parent.lock:
                current_v2 = sv2._current_state(parent)
                # Gap 1 only: the parent went idle on its own, which usually means
                # its turn already collected everything. Field case (session
                # 3dc5a307d751): it had called get_worker_result for all four
                # workers and answered, and the resume injected the "[Watched
                # workers have completed" message anyway — a redundant turn that
                # re-read the same results, and whose grade then superseded the
                # real turn's. A parked (AWAITING_WORKERS) parent is never skipped:
                # it is waiting precisely because it has not collected them.
                if current_v2 is sv2.SessionStateV2.IDLE_READY and await asyncio.to_thread(
                    self._worker_results_already_collected, parent
                ):
                    logger.info(
                        "Session %s: worker resume skipped — results already collected this turn",
                        parent.session_id[:12],
                    )
                    parent._watched_worker_ids.clear()
                    _clear_finished_watch(parent)
                    self._persist_watched(parent)
                    parent.emit_event(
                        {
                            "type": "workers.resume_skipped",
                            "workers": list(parent.worker_ids),
                            "reason": "results-already-collected",
                        }
                    )
                    return
                # Off-loop: one 100-row transcript read per worker, under the
                # parent lock — an orchestrator with 20 workers stalled every
                # SSE stream for the duration when this ran inline.
                finished_snap = frozenset(parent._finished_watch_ids)
                resume_msg = await asyncio.to_thread(self._build_resume_message, parent)
                _consume_finished_watch(parent, finished_snap)
                watch_key = finished_snap or None
                # Re-validate before dispatching. Both awaits above are
                # to_thread hops, and neither cancel route takes this lock, so a
                # cancel that landed during the transcript read is invisible to
                # every check made before it. Launching anyway restarted the work
                # the user had just stopped and cleared the flag that said so.
                # A live turn (an interjection) moving through its own states
                # is not a reason to abandon: the resume is queued behind it.
                if parent.cancel_requested or (
                    sv2._current_state(parent) is not current_v2 and not self._turn_in_flight(parent)
                ):
                    logger.info(
                        "Session %s: worker resume abandoned — cancelled or state moved during prep",
                        parent.session_id[:12],
                    )
                    await self._settle_cancelled_awaiting_workers_locked(parent)
                    return
                # A fast worker can finish while the parent's suspended turn is
                # still settling its post-hooks. Starting the synthesis turn now
                # would run two turns against one transcript, so queue it and
                # dispatch when the parent's task exits.
                if self._turn_in_flight(parent):
                    logger.warning(
                        "Session %s: worker resume queued — the suspended turn is still settling",
                        parent.session_id[:12],
                    )
                    parent.pending_messages.append(PendingMessage(resume_msg, None, False, watch_key=watch_key))
                    deferred_task = parent.task
                elif current_v2 is sv2.SessionStateV2.AWAITING_WORKERS:
                    # Parent is suspended waiting — start a new agent turn directly.
                    # _run_agent_safe detects AWAITING_WORKERS and uses reason="workers-complete".
                    if self.shutting_down:
                        logger.info(
                            "Session %s: worker resume abandoned — admission is closed",
                            parent.session_id[:12],
                        )
                        return
                    parent.cancel_requested = False
                    parent.turn = _next_turn_state(parent)
                    parent.error = None
                    parent.termination_reason = None
                    parent.task = self._start_turn_task(parent, self._run_agent_safe(parent, resume_msg, None))
                elif current_v2 is sv2.SessionStateV2.IDLE_READY:
                    # Parent already returned to idle; push as a pending message so
                    # it's processed on the next available slot (Gap 1 auto-resume).
                    parent.pending_messages.append(PendingMessage(resume_msg, None, False, watch_key=watch_key))
                    # _process_pending acquires lock itself, so release first.
        except asyncio.CancelledError:
            # The ordinary resume runs inside the finishing worker's own
            # task, and a cancel cascades worker.task.cancel() — which lands
            # on the transcript read above. CancelledError is not an
            # Exception, so _finalize_turn's handler let it through and the
            # parent stayed parked in AWAITING_WORKERS with cancel_requested
            # set, an empty watch-set and no notice; only the reaper's
            # 30-minute safety net would ever have released it. Settle from a
            # task of our own — this one is being torn down.
            if parent.cancel_requested and not self.shutting_down:
                self._spawn_detached(
                    self._settle_cancelled_awaiting_workers(parent),
                    "settle-cancelled-parent",
                )
            raise

        # Outside the lock: drain pending for the IDLE_READY case.
        if deferred_task is not None:
            self._spawn_detached(
                self._dispatch_after_turn(
                    parent,
                    deferred_task,
                    (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_WORKERS),
                ),
                "resume-after-turn",
            )
            return
        current_v2 = sv2._current_state(parent)
        if current_v2 is sv2.SessionStateV2.IDLE_READY:
            await self._process_pending(parent)

    async def _process_pending(self, session: AgentSession, *, ready_states: tuple | None = None) -> None:
        """Process queued messages after agent completes.

        ready_states widens the set of states this will dispatch from, and is
        used only by _dispatch_after_turn — a turn that parked in AWAITING_USER
        or AWAITING_WORKERS never returns to IDLE_READY, so the message that
        resumes it has to be dispatched from that state.
        """
        if self.shutting_down:
            return
        async with session.lock:
            # Recheck under the lock — admission may have closed while this
            # coroutine waited for it, after the drain snapshot was taken.
            if self.shutting_down:
                return
            # Anything that left the queue without running (the pending-message
            # endpoint, a purge) settles its handle here rather than leaving a
            # caller waiting on work that no longer exists.
            self._reap_pending_execs(session)
            if not session.pending_messages:
                return
            # Dispatch only from an explicitly ready state. The pre-v2 enum
            # collapsed AWAITING_USER/FINALIZING/CANCELLING into "idle", so a
            # readiness check against it passed while the session wasn't truly
            # ready — queued messages went out mid-turn (and were misrouted as
            # "answer-received" in the AWAITING_USER case).
            if sv2._current_state(session) not in (ready_states or (sv2.SessionStateV2.IDLE_READY,)):
                return
            if session.session_id not in self._sessions:
                return
            # One turn per session. IDLE_READY is written by _finalize_turn
            # several awaits before it drains the queue here, so a concurrent
            # caller can observe a ready state while the previous turn is still
            # running. Leave the message queued — the turn that owns
            # session.task reaches this same drain from its own finally block.
            if self._turn_in_flight(session):
                logger.warning(
                    "Session %s: pending dispatch skipped — a turn is still in flight",
                    session.session_id[:12],
                )
                return
            # A resume built for one batch of workers that waited in the queue
            # while the parent parked on a NEW batch describes the old batch.
            # Starting it now would open a turn on a parent that is waiting on
            # live workers. Dropped: the new batch's own resume lists any of
            # the old batch's results that are still unread.
            if self._drop_stale_resumes(session):
                if not session.pending_messages:
                    return
            if await self._drop_answered_timeout_notes(session):
                if not session.pending_messages:
                    return
            # A resume queued while the turn was still running (it was blocked
            # in await_workers, watching the same workers) is redundant once
            # that turn read every result — the same check the idle path in
            # _resume_from_workers makes before it queues anything.
            if (
                sv2._current_state(session) is sv2.SessionStateV2.IDLE_READY
                and _is_worker_resume(session.pending_messages[0])
                and await asyncio.to_thread(self._worker_results_already_collected, session)
            ):
                _keep = [e for e in session.pending_messages if not _is_worker_resume(e)]
                session.pending_messages.clear()
                session.pending_messages.extend(_keep)
                session._watched_worker_ids.clear()
                _clear_finished_watch(session)
                self._persist_watched(session)
                logger.info(
                    "Session %s: queued worker resume dropped — results already collected this turn",
                    session.session_id[:12],
                )
                session.emit_event(
                    {
                        "type": "workers.resume_skipped",
                        "workers": list(session.worker_ids),
                        "reason": "results-already-collected",
                    }
                )
                if not session.pending_messages:
                    return
            # A durably debited continuation is claimed here, immediately
            # before the turn that spends it starts, and settled immediately
            # after. Anything the claim refuses — the goal was paused or
            # completed while this sat in the queue, the user cancelled, the
            # row was already dispatched by someone else — is dropped and the
            # next entry considered, so a refused continuation cannot block a
            # real user message behind it.
            # From a parent parked on its workers, only the workers' own
            # resume (or timeout note) and a person's message may start a
            # turn. Anything else in the queue (a scheduled job, a worker's
            # notification, a goal continuation) stays where it is and runs
            # after the resume: it must not interrupt the parked task, and
            # it is not the workers' resume either.
            parked = sv2._current_state(session) is sv2.SessionStateV2.AWAITING_WORKERS
            entry = None
            index = 0
            while index < len(session.pending_messages):
                candidate = PendingMessage.coerce(session.pending_messages[index])
                if parked and not self._runs_while_parked(session, candidate):
                    index += 1
                    continue
                del session.pending_messages[index]
                if await self._admit_continuation(session, candidate):
                    entry = candidate
                    break
                self._reap_pending_execs(session, msg_ids=[candidate.msg_id], error="continuation refused")
            if entry is None:
                return

            # Per-turn transparency: only a goal auto-continuation turn is
            # snooze-transparent. A real user message dispatched from the
            # queue clears the flag (audit polish review — it used to stick).
            session.goal_continuation_active = bool(entry.is_goal_continuation)

            # Lock in this turn's user msg id from the queue entry (the
            # manager pre-saved it at queue-add time and stored its id on
            # the entry). compile_context and reflect scope to this id.
            # Synthetic entries (worker resume, worker timeout) have none.
            if entry.msg_id is not None:
                session.current_turn_user_msg_id = entry.msg_id
                # A queued user message is still a new user turn: give it the
                # same fresh LLM budget window prompt() grants on immediate
                # dispatch (manager.py "Reset the LLM wall-clock budget"
                # block). Without this, a message queued behind a long turn —
                # or one that pre-empted a reflect retry — runs on the prior
                # turn's clock; session a45fa830cef9 lost three RLM runs to a
                # cap whose window opened two turns earlier. Synthetic entries
                # keep the running clock on purpose: they continue the same
                # piece of work, and a self-triggered turn must not be able to
                # refresh its own budget.
                try:
                    from core.llm.client import reset_session_budget as _reset_budget

                    _reset_budget(session.session_id)
                except Exception as _e:
                    logger.debug("Budget reset failed for %s: %s", session.session_id, _e)

            # Retire the previous turn's outcome. session.error and
            # session.termination_reason are session-scoped, and prompt()
            # clears both before an immediately dispatched turn; a queued
            # turn entered here and inherited them. A turn that drained the
            # queue behind a failed one then finished clean still read as
            # errored: reflect and evaluate both return at their
            # `if session.error` guard, the round-cap auto-continuation
            # refuses to continue, and /status plus worker.done report the
            # dead turn's error. The previous turn is done classifying
            # itself by now — _turn_in_flight above says so — so this is the
            # same safe point prompt() uses. cancel_requested is deliberately
            # left alone: prompt() clears it because the user's new message
            # is itself the intent to proceed, whereas a cancel that lands
            # while this queue drains is a stop this turn must still honour.
            session.error = None
            session.termination_reason = None

            # Start a new agent task for the pending message while lock is held.
            # The entry's own execution — its options and its outcome handle —
            # comes back out of the pending registry here, so the turn that
            # runs the message is the turn its options are applied to.
            _exec = self._take_pending_exec(session.session_id, entry.msg_id)
            if _exec is not None:
                _exec.mark_running()
            # A real message popped while the parent is parked on its
            # workers runs as an interjection, not as their resume.
            _interject = entry.msg_id is not None and sv2._current_state(session) is sv2.SessionStateV2.AWAITING_WORKERS
            session.task = self._start_turn_task(
                session,
                self._run_agent_safe(
                    session,
                    entry.message,
                    entry.system_prompt,
                    pre_saved=entry.pre_saved,
                    execution=_exec,
                    **({"interjection": True} if _interject else {}),
                ),
            )
            # Settle the claim now that the turn exists. A crash before this
            # leaves the row 'claimed', and boot recovery re-offers it with a
            # verify-before-repeating preamble rather than replaying it: the
            # turn may already have run a command or written a file, and
            # durable dispatch is not exactly-once side effects.
            if entry.continuation_id is not None:
                try:
                    await asyncio.to_thread(
                        db.settle_goal_continuation, entry.continuation_id, "dispatched", "turn started"
                    )
                except Exception as _e:
                    logger.warning("Continuation %s settle failed: %s", entry.continuation_id, _e)

    def _runs_while_parked(self, session: AgentSession, entry: PendingMessage) -> bool:
        """Whether a queued entry may start a turn on a parent parked on its workers.

        The workers' resume and their timeout note continue the parked task.
        A message a person sent runs as an interjection. Everything else
        waits for the resume: a scheduled job, a worker's notification, a
        goal continuation. An entry with a stored row and no registered
        execution was recovered from the database, where only the row's own
        delivery kind says who sent it."""
        if _is_worker_resume(entry) or _is_worker_timeout(entry):
            return True
        if entry.msg_id is None or entry.is_goal_continuation or entry.continuation_id is not None:
            return False
        pending = self._pending_execs.get(session.session_id, {}).get(entry.msg_id)
        if pending is not None:
            return pending.origin == "user"
        try:
            meta = json.loads((db.get_message(entry.msg_id) or {}).get("metadata") or "{}") or {}
        except Exception:
            meta = {}
        kind = meta.get("delivery_kind") if isinstance(meta, dict) else None
        origin = meta.get("origin") if isinstance(meta, dict) else None
        return kind in (None, "", "user", "correction") and origin in (None, "", "user")

    def _drop_stale_resumes(self, session: AgentSession) -> int:
        """Drop queued worker resumes whose watch-set is no longer the one
        the parent waits on. Only when the parent is parked in
        AWAITING_WORKERS on a different, non-empty set: that set will
        produce its own resume, so nothing is left without one."""
        if sv2._current_state(session) is not sv2.SessionStateV2.AWAITING_WORKERS:
            return 0
        watching = frozenset(session._watched_worker_ids)
        if not watching:
            return 0
        # A resume still describes the parent's wait if it shares any worker
        # with what is watched or finished-but-unlisted: after an
        # interjection re-parks on a subset, the earlier resume still covers
        # it. Only a resume about a wholly different batch is dropped.
        relevant = watching | frozenset(session._finished_watch_ids)
        kept, dropped = [], []
        for raw in session.pending_messages:
            entry = PendingMessage.coerce(raw)
            if _is_worker_resume(entry) and entry.watch_key is not None and entry.watch_key.isdisjoint(relevant):
                dropped.append(entry)
            else:
                kept.append(raw)
        if not dropped:
            return 0
        session.pending_messages.clear()
        session.pending_messages.extend(kept)
        for entry in dropped:
            logger.info(
                "Session %s: queued worker resume dropped — built for %s, parent now waits on %s",
                session.session_id[:12],
                sorted(w[:8] for w in entry.watch_key),
                sorted(w[:8] for w in watching),
            )
            session.emit_event(
                {
                    "type": "workers.resume_skipped",
                    "workers": sorted(entry.watch_key),
                    "reason": "stale-watch-set",
                }
            )
        return len(dropped)

    async def _drop_answered_timeout_notes(self, session: AgentSession) -> bool:
        """Drop queued worker-timeout notes that no longer say anything new:
        every worker they waited on has settled (its resume covers it), or a
        user turn started after the note was queued (it was answered there).
        Caller holds the lock. Returns True when something was dropped."""
        notes = [PendingMessage.coerce(e) for e in session.pending_messages if _is_worker_timeout(e)]
        if not notes:
            return False
        drop = []
        for note in notes:
            if note.queued_at and note.queued_at < session.last_user_turn_started_at:
                drop.append(note)
                continue
            ids = list(note.watch_key or ())
            if ids and await asyncio.to_thread(lambda ids=ids: all(self._worker_settled(w) for w in ids)):
                drop.append(note)
        if not drop:
            return False
        kept = [e for e in session.pending_messages if PendingMessage.coerce(e) not in drop]
        session.pending_messages.clear()
        session.pending_messages.extend(kept)
        logger.info("Session %s: dropped %d answered worker-timeout note(s)", session.session_id[:12], len(drop))
        return True

    async def _admit_continuation(self, session: AgentSession, entry: PendingMessage) -> bool:
        """Claim a durable continuation immediately before it runs.

        False means do not dispatch this entry. Anything without a
        continuation_id — every real user message, every synthetic worker
        resume — passes straight through.

        The re-checks here are the ones that can change while an entry waits
        in the queue: an explicit user stop, a goal that was paused or
        completed in the meantime, and queued user direction, which outranks
        the machine's own continuation the same way it does at enqueue time.
        """
        if entry.continuation_id is None:
            return True
        cid = entry.continuation_id

        async def _abandon(reason: str) -> bool:
            logger.info("Continuation %s not dispatched: %s", cid, reason)
            try:
                await asyncio.to_thread(db.settle_goal_continuation, cid, "abandoned", reason)
            except Exception as _e:
                logger.warning("Continuation %s abandon-settle failed: %s", cid, _e)
            return False

        if session.cancel_requested:
            return await _abandon("the user cancelled the session")
        if not session.pause_event.is_set():
            return await _abandon("the session is paused")
        try:
            row = await asyncio.to_thread(db.get_goal_continuation, cid)
            goal = await asyncio.to_thread(db.get_goal, int(row["goal_id"])) if row else None
        except Exception as _e:
            logger.warning("Continuation %s lookup failed: %s", cid, _e)
            return await _abandon(f"outbox lookup failed: {_e}")
        if goal is None or goal.get("status") != "active":
            return await _abandon(f"goal is {goal.get('status') if goal else 'gone'}, not active")
        if any(PendingMessage.coerce(e).msg_id is not None for e in session.pending_messages):
            return await _abandon("a queued user message supersedes it")

        claimed = await asyncio.to_thread(db.claim_goal_continuation, cid)
        if claimed is None:
            # Not an error: a duplicate dispatch attempt losing the race is
            # exactly what the claim exists to make safe.
            logger.info("Continuation %s already claimed or settled — not dispatching twice", cid)
            return False
        return True

    def _find_db_orphans(self, session: AgentSession) -> list[dict]:
        """Return DB user messages that have no subsequent assistant response.

        Uses db.get_orphaned_user_messages which walks the message sequence and
        returns any user message immediately followed by another user message (or
        end-of-session) with no assistant message between them. Worker sessions
        recover only explicitly pending deliveries, not inferred assignments.
        """
        try:
            rows = db.get_orphaned_user_messages(session.session_id)
            if session.session_type == "worker":
                # Workers recover explicit unread deliveries, never infer a new
                # run from their original assignment's transcript shape.
                return [
                    row for row in rows if json.loads(row.get("metadata") or "{}").get("delivery_status") == "pending"
                ]
            return rows
        except Exception as e:
            logger.warning("_find_db_orphans error for %s: %s", session.session_id[:12], e)
            return []

    async def _sweep_db_pending(
        self,
        session: AgentSession,
        exclude_msg_id: int | None = None,
    ) -> None:
        """Re-queue any DB-orphaned user messages into pending_messages.

        Called at turn finalization, including when normal prompts are already
        queued. Recovers deliveries missed by the last context compilation.
        The duplicate-ID guard prevents double-queuing if the in-memory path
        already captured the same message.

        exclude_msg_id: the user message ID for the turn that just completed.
        Excluded so that agents which don't write an assistant message (e.g.
        test stubs) don't cause the just-processed message to re-queue itself.
        """
        orphans = self._find_db_orphans(session)
        if exclude_msg_id is not None:
            orphans = [o for o in orphans if o["id"] != exclude_msg_id]
        # Skip IDs already swept in this server run. Consecutive ask_user
        # answer chains produce user→user→user rows with no assistant between
        # them, so get_orphaned_user_messages finds them every sweep. Without
        # this guard the sweep loops forever re-queuing the same messages.
        orphans = [o for o in orphans if o["id"] not in session.swept_orphan_ids]
        # A worker-timeout note injected into a turn that had no round left
        # to read it stays in the transcript, where the next turn sees it.
        # Re-queued, it would run as a turn of its own after the user's.
        late_notes = [o for o in orphans if _is_harness_timeout_row(o)]
        if late_notes:
            ids = [o["id"] for o in late_notes]
            try:
                db.set_message_delivery(session.session_id, ids, "consumed")
            except Exception as e:
                logger.warning("late worker-timeout note not settled for %s: %s", session.session_id[:12], e)
            session.swept_orphan_ids.update(ids)
            orphans = [o for o in orphans if o["id"] not in ids]
        if not orphans:
            return
        logger.warning(
            "Session %s: sweep recovered %d orphaned message(s) — re-queueing",
            session.session_id[:12],
            len(orphans),
        )
        now = time.monotonic()
        for o in orphans:
            msg_id = o["id"]
            if any(PendingMessage.coerce(e).msg_id == msg_id for e in session.pending_messages):
                continue
            db.requeue_message_delivery(session.session_id, msg_id)
            session.swept_orphan_ids.add(msg_id)
            session.pending_messages.append(PendingMessage(o.get("content", ""), "", True, now, msg_id))
        # Only advance the watermark — never regress it. A concurrent prompt()
        # running without the lock may have already set last_user_msg_id to a
        # higher value (a freshly-queued normal message). Overwriting it with a
        # lower orphan ID would corrupt the rapid-fire combiner, causing new
        # user messages to be folded into an already-processed orphan DB row.
        if orphans[-1]["id"] > (session.last_user_msg_id or 0):
            session.last_user_msg_id = orphans[-1]["id"]
            session.last_user_msg_at = now

    async def _run_post_hooks(self, session: AgentSession) -> None:
        """Run post-task hooks (auto-title, distillation, worker checks, turn close)."""
        # Only run when the session is in FINALIZING — that's the only state
        # where the agent loop has completed and post-hooks are appropriate.
        # All other states (SCOUTING, PROCESSING, AWAITING_USER, AWAITING_WORKERS,
        # IDLE_READY) must not trigger post-hooks — a distinction the pre-v2
        # enum could not express, since it collapsed FINALIZING, AWAITING_USER
        # and AWAITING_WORKERS into one "idle" value.
        if sv2._current_state(session) is not sv2.SessionStateV2.FINALIZING:
            return
        # Real queued work (a user message, a goal continuation) goes first,
        # but it no longer cancels this turn's record. The hooks run in
        # superseded mode: distill is scheduled, the worker checks run and
        # the outcome row is written (none of them waits on a model), while
        # the title call and the check retry are left out. Skipping the
        # hooks outright left such a turn with no outcome row and a worker
        # with no result header. A queued worker-resume is the harness's own
        # follow-up to THIS turn and supersedes nothing (field case, session
        # 810bc5142b05).
        superseded = any(not (_is_worker_resume(e) or _is_worker_timeout(e)) for e in session.pending_messages)

        from sessions.hooks import run_post_task_hooks

        session.add_background_ref()
        try:
            await run_post_task_hooks(
                session.session_id,
                emit=session.emit_event,
                session_obj=session,
                superseded=superseded,
            )
        except Exception as e:
            logger.error("Post-task hooks failed for %s: %s", session.session_id, e)
        finally:
            session.remove_background_ref()

    # ------------------------------------------------------------------
    # Event helpers
    # ------------------------------------------------------------------

    def emit(self, session_id: str, event: dict) -> None:
        """Emit an event to a session's subscribers."""
        session = self._sessions.get(session_id)
        if session:
            session.emit_event(event)

    def broadcast(self, event: dict) -> int:
        """Emit an event to ALL global notification subscribers AND all
        sessions with active SSE subscribers.

        Returns the number of clients reached.
        """
        from core.events import run_on_loop

        reached = 0

        # Global notification subscribers (connected regardless of session).
        # Delivery is marshaled to the event loop — broadcast() is called
        # from tool threads (ask_user, notify_user) and asyncio.Queue is not
        # thread-safe. The reached count is computed from the snapshot since
        # delivery may complete after we return.
        reached += len(self._global_subscribers)
        run_on_loop(self._deliver_global, dict(event, _global=True))

        # Session-specific subscribers (emit_event marshals internally).
        # Snapshot: broadcast() is called from tool threads (ask_user,
        # notify_user) while spawn_worker — also on a tool thread — inserts
        # into _sessions via create_session. Iterating the live dict raced
        # that insert and raised "dictionary changed size during iteration",
        # which surfaced to the user as a bogus error from ask_user.
        for session in list(self._sessions.values()):
            if session.subscribers:
                session.emit_event(dict(event))
                reached += 1
        return reached

    def _deliver_global(self, event: dict) -> None:
        """Push an event to global subscriber queues. Must run on the loop."""
        dead = []
        for q in self._global_subscribers:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            from core.events import mark_queue_dropped

            mark_queue_dropped(q)
            if q in self._global_subscribers:
                self._global_subscribers.remove(q)

    def subscribe(self, session_id: str) -> asyncio.Queue:
        """Subscribe to a session's events."""
        session = self.get_or_create(session_id)
        return session.subscribe()

    def subscribe_global(self) -> asyncio.Queue:
        """Subscribe to global notification events (no session required)."""
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._global_subscribers.append(q)
        return q

    def unsubscribe_global(self, q: asyncio.Queue) -> None:
        try:
            self._global_subscribers.remove(q)
        except ValueError:
            pass

    def unsubscribe(self, session_id: str, queue: asyncio.Queue) -> None:
        session = self._sessions.get(session_id)
        if session:
            session.unsubscribe(queue)

    # ------------------------------------------------------------------
    # Status and listing
    # ------------------------------------------------------------------

    def get_status(self, session_id: str) -> dict:
        session = self._sessions.get(session_id)
        if not session:
            return {"status": "unknown", "session_id": session_id}
        v2_state = sv2._current_state(session)
        return {
            "session_id": session_id,
            # Legacy "status" field — preserved for CLI/external clients.
            # Maps v2 state to the old 3-value set via COMPAT_STATUS.
            "status": sv2.compat_status(v2_state),
            # The authoritative state (one of the 10 SessionStateV2 values).
            "state": v2_state.value,
            "compat_status": sv2.compat_status(v2_state),
            "capabilities": sv2.capabilities(session),
            "session_type": session.session_type,
            "error": session.error,
            "termination_reason": session.termination_reason,
            "turn_id": getattr(session, "_turn_id", 0),
            "retry_index": getattr(session, "_retry_index", 0),
            "idle_seconds": int(session.idle_seconds),
            "pending_messages": len(session.pending_messages),
            "subscribers": len(session.subscribers),
            "worker_ids": list(session.worker_ids),
            "has_background_tasks": session.has_background_tasks,
            # Kept for backwards compat (now computed properties).
            "waiting_for_input": session.waiting_for_input,
            "post_hooks_complete": session.post_hooks_complete,
            "event_seq": session.event_seq,
            "model_override": session.model_override,
            "reasoning_effort": session.reasoning_effort,
            "incognito": bool(session.incognito_root),
        }

    def active_session_ids(self) -> list[str]:
        return list(self._sessions.keys())

    def active_count(self) -> int:
        return len(self._sessions)

    def _working_sessions(self, strict: bool = False, transparent: bool = True):
        """Yield the in-memory sessions that are actually doing something.

        The single definition of "busy", so the question "is anything
        running?" and the question "how many things are running?" can never
        answer from two different rules.

        strict=True ignores goal-continuation transparency. Mutating snooze work (memory-store surgery,
        skill-file applies) uses this so it never runs while a goal turn is
        mid-flight — a mid-turn memory mutation changes the very turn that
        is reading it.

        transparent=False drops the exemption: nothing is invisible. The
        exemption answers a scheduling question; asked as proof that nothing
        is WRITING to SQLite, the answer must count every turn (3.2.2 audit
        S07).

        Uses the v2 state machine directly. AWAITING_USER and AWAITING_WORKERS
        are excluded (agent genuinely suspended); FINALIZING is caught by the
        has_background_tasks check below (post-hooks hold a ref).
        """
        _idle_v2 = (
            sv2.SessionStateV2.IDLE_READY,
            sv2.SessionStateV2.AWAITING_USER,
            sv2.SessionStateV2.AWAITING_WORKERS,
        )
        # Snapshot — a tool thread can insert into _sessions (spawn_worker ->
        # create_session) while this runs on the event loop.
        from core.snooze import snooze_transparent

        for session in list(self._sessions.values()):
            if transparent and not strict and snooze_transparent(session):
                continue
            if sv2._current_state(session) not in _idle_v2:
                yield session
            elif session.has_background_tasks:
                yield session

    def has_active_work(self, strict: bool = False) -> bool:
        """True if any in-memory session is non-idle (see _working_sessions).

        Used by snooze to skip cycles while real work is happening; the
        generator is lazy, so this still stops at the first busy session.
        """
        return next(self._working_sessions(strict), None) is not None

    def has_database_writers(self) -> bool:
        """True if any in-memory session is mid-turn — no exemptions.

        What a database-exclusive operation has to ask. `has_active_work()`
        answers the idle-SCHEDULING question, and its default level looks
        through a goal-continuation turn, which writes to the same file as
        any other turn. See _working_sessions(transparent=False).
        """
        return next(self._working_sessions(transparent=False), None) is not None

    def busy_count(self, strict: bool = False) -> int:
        """How many in-memory sessions are non-idle (see _working_sessions).

        The same rule has_active_work asks, counted rather than
        short-circuited. This — not active_count — is what "sessions active"
        means to a reader: a session stays loaded for up to half an hour
        after its last turn (reap_idle_sessions), so the loaded count
        reported nine busy sessions on a box where every one of them was
        sitting idle waiting to be reaped.
        """
        return sum(1 for _ in self._working_sessions(strict))

    # ------------------------------------------------------------------
    # Maintenance
    # ------------------------------------------------------------------

    def reap_idle_sessions(self, max_idle: int = 1800, protected_ids: set | None = None) -> int:
        """Remove truly-idle sessions, unstick stuck PROCESSING/COMPACTING,
        force-terminate stuck CANCELLING/FINALIZING, and apply state-specific
        timeouts per the plan's reaper rules table (10-state version).

        Rules (from the state-machine migration plan):
          - IDLE_READY:        reap if idle > max_idle, no subscribers, no background refs
          - SCOUTING:          reap if idle > 2*max_idle, no subscribers
          - PROCESSING:        unstick if idle > 300s and no background refs (agent died)
          - COMPACTING:        unstick (to FINALIZING via compaction-failed) at 120s, only if task dead
          - PAUSE_REQUESTED:   unstick at 60s, only if task dead (live loop pauses at next round gate)
          - PAUSED:            safety net at 24h OR parent deleted (orphan pause)
          - CANCELLING:        force unstick (cancel-timeout) at 30s
          - FINALIZING:        force unstick (finalize-error) at 120s
          - AWAITING_USER:     never reap for inactivity
        """
        protected = protected_ids or set()
        to_reap = []
        unstuck = 0
        processing_timeout = min(max_idle, 300)
        for sid, session in list(self._sessions.items()):
            if sid in protected:
                continue

            v2 = sv2._current_state(session)
            idle = session.idle_seconds

            if v2 is sv2.SessionStateV2.PROCESSING:
                # Only unstick if the agent task is actually gone. A single
                # round (LLM stream + tool execution) can legitimately exceed
                # processing_timeout without touching the session — slow local
                # models and 300s tool timeouts both cross the reaper tick.
                # Force-idling a live turn lets a second prompt spawn a
                # concurrent turn that interleaves writes into the same
                # transcript (same guard the SCOUTING branch uses below).
                task_alive = session.task is not None and not session.task.done()
                if task_alive:
                    continue
                if idle >= processing_timeout and not session.has_background_tasks:
                    logger.warning("Unsticking stuck PROCESSING session %s (idle=%ds)", sid, int(idle))
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("reaper-unstick failed for %s: %s", sid, _e)
                    session.touch()
                    session.emit_event(
                        {
                            "type": "system",
                            "content": "Session was stuck in processing and has been reset. You can send a new message.",
                        }
                    )
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.COMPACTING:
                # Same live-task guard as PROCESSING: compact_with_llm summarizes
                # a large transcript and only touch()es afterward, so on a slow
                # model the session can sit "idle" >120s while compaction is
                # genuinely in flight. Unsticking a live task here races its
                # eventual compact-done transition (FINALIZING → PROCESSING
                # invariant violation) and can let a second prompt start a
                # concurrent turn on the same transcript.
                task_alive = session.task is not None and not session.task.done()
                if task_alive:
                    continue
                if idle >= 120:
                    logger.warning("Unsticking stuck COMPACTING session %s (idle=%ds)", sid, int(idle))
                    # Route through FINALIZING(compaction-failed) — matches what
                    # agent.py does when compaction hard-fails, so post-hooks
                    # classify it honestly.
                    try:
                        sv2.transition(
                            session,
                            sv2.SessionStateV2.FINALIZING,
                            "compaction-failed",
                            termination_reason=sv2.TerminationReason.COMPACTION_FAILED,
                        )
                    except Exception as _e:
                        logger.error("compaction-failed unstick failed for %s: %s", sid, _e)
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.PAUSE_REQUESTED:
                # Live-task guard: the pause checkpoint only exists at the top
                # of a tool round, so a slow round (LLM stream on a local
                # model, or a tool call running up to its 300s timeout) can
                # legitimately keep the loop away from the checkpoint for
                # minutes. The user asked to PAUSE — cancelling their live
                # turn here destroys exactly the work they wanted to keep.
                # While the task is alive, the loop WILL observe the pause at
                # its next pre-round gate; only a dead task needs unsticking.
                task_alive = session.task is not None and not session.task.done()
                if task_alive:
                    continue
                if idle >= 60:
                    logger.warning("Unsticking stuck PAUSE_REQUESTED session %s (idle=%ds)", sid, int(idle))
                    # Mirror the PAUSED unstick pattern: set cancel_requested so the
                    # agent loop exits cooperatively if it wakes normally, set
                    # pause_event so the task unblocks from pause_event.wait()
                    # (satisfying the IDLE_READY invariant), then cancel the task
                    # as a backstop in case the loop doesn't reach its checkpoint.
                    session.cancel_requested = True
                    session.pause_event.set()
                    if session.task and not session.task.done():
                        session.task.cancel()
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("pause-requested unstick failed for %s: %s", sid, _e)
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.CANCELLING:
                if idle >= 30:
                    logger.warning("Force-unsticking stuck CANCELLING session %s (idle=%ds)", sid, int(idle))
                    try:
                        sv2.transition(
                            session,
                            sv2.SessionStateV2.IDLE_READY,
                            "cancel-timeout",
                            termination_reason=sv2.TerminationReason.CANCELLED,
                        )
                    except Exception as _e:
                        logger.error("cancel-timeout unstick failed for %s: %s", sid, _e)
                    session.touch()
                    session.emit_event(
                        {
                            "type": "system",
                            "content": "Session cancel timed out and has been force-reset.",
                        }
                    )
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.FINALIZING:
                if idle >= 120 and not session.has_background_tasks:
                    logger.warning("Force-unsticking stuck FINALIZING session %s (idle=%ds)", sid, int(idle))
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "finalize-error")
                    except Exception as _e:
                        logger.error("finalize-error unstick failed for %s: %s", sid, _e)
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.PAUSED:
                # Never reap for inactivity while intentionally paused.
                # Safety net: > 24h OR parent session deleted (orphan).
                # "Gone" means deleted, not merely reaped from memory: an
                # idle parent with its tab closed is evicted after max_idle,
                # and that used to read as deleted and kill a worker the
                # user had deliberately paused.
                parent_gone = session.parent_session_id is not None and (
                    session.parent_session_id not in self._sessions
                    and db.get_session(session.parent_session_id) is None
                )
                if idle >= 86400 or parent_gone:
                    logger.warning(
                        "Force-cancelling orphan/stale PAUSED session %s (idle=%ds, parent_gone=%s)",
                        sid,
                        int(idle),
                        parent_gone,
                    )
                    # Set cancel_requested first so the agent exits on resume.
                    session.cancel_requested = True
                    # Wake the pause gate so the running task can observe the cancel.
                    session.pause_event.set()
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("paused unstick failed for %s: %s", sid, _e)
                    # Also cancel the asyncio task so it terminates even if the
                    # agent loop doesn't reach the cancel_requested check quickly.
                    if session.task and not session.task.done():
                        session.task.cancel()
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.AWAITING_USER:
                # Invariant check: a question row must exist for this session.
                try:
                    questions = db.get_questions(sid)
                except Exception:
                    questions = []
                if not questions and idle >= max_idle:
                    logger.warning(
                        "AWAITING_USER session %s has no question row (idle=%ds); force unstuck", sid, int(idle)
                    )
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("awaiting-user unstick failed for %s: %s", sid, _e)
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.AWAITING_WORKERS:
                # Never reap for inactivity alone — workers can take a long time.
                watched = getattr(session, "_watched_worker_ids", set())

                # Purge stale IDs from non-empty watch-sets every tick:
                # workers that have completed (or errored) but never fired
                # the watch callback (cancelled, deleted, or whose _start()
                # raised before they reached PROCESSING). Without this,
                # stale IDs both block the resume callback and hide the
                # parent from the empty-set safety net below.
                if watched:
                    stale = set()
                    for wid in list(watched):
                        w = self.get(wid)
                        if w is None:
                            stale.add(wid)  # reaped from memory = done
                            continue
                        # IDLE_READY-after-start = ran and settled.
                        # IDLE_READY without start but with error/term
                        # reason = spawn-time failure that already cleaned
                        # up. Either way, no longer pending.
                        if _resident_worker_settled(w):
                            stale.add(wid)
                    if stale:
                        watched -= stale
                        _mark_purged_watch(session, (self.get(wid) for wid in stale))
                        self._persist_watched(session)
                        logger.info(
                            "Reaper purged %d stale watched worker(s) from %s",
                            len(stale),
                            sid,
                        )
                        # If purge emptied the set, fire resume directly
                        # rather than waiting for the timeout. Mirrors
                        # _on_watched_worker_done's resume path.
                        if not watched:
                            self._spawn_detached(self._resume_from_workers(session), "resume-from-workers")
                            session.touch()
                            unstuck += 1
                            continue

                # Empty watch-set safety net (kept from the original logic).
                if not watched and idle >= max_idle:
                    logger.warning(
                        "AWAITING_WORKERS session %s has no watched workers (idle=%ds); force unstuck",
                        sid,
                        int(idle),
                    )
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("awaiting-workers unstick failed for %s: %s", sid, _e)
                    session.touch()
                    unstuck += 1
                    continue

                # Worker-wait timeout. Measured on the WORKERS, not on the
                # parent: a parked parent never touches itself, so its own
                # idle time fired the timeout a fixed time after parking
                # whatever the workers were doing. The stall rule fires when
                # no watched worker has progressed for WORKER_STALL_S; the
                # ceiling bounds the whole park.
                now_mono = time.monotonic()
                if getattr(session, "_awaiting_workers_since", None) is None:
                    session._awaiting_workers_since = now_mono
                workers_timeout = WORKER_STALL_S
                ceiling = _worker_wait_ceiling()
                waited = now_mono - session._awaiting_workers_since
                resident = [w for w in (self.get(wid) for wid in watched) if w is not None]
                stall = min((worker_stall_seconds(w) for w in resident), default=idle)
                reason = None
                if watched and stall >= workers_timeout:
                    reason = "stall"
                elif watched and waited >= ceiling:
                    reason = "ceiling"
                if reason:
                    logger.warning(
                        "AWAITING_WORKERS session %s timed out (%s, waited=%ds, stall=%ds, watched=%d); "
                        "firing worker-timeout",
                        sid,
                        reason,
                        int(waited),
                        int(stall),
                        len(watched),
                    )
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "worker-timeout")
                    except Exception as _e:
                        logger.error("worker-timeout transition failed for %s: %s", sid, _e)
                    session._awaiting_workers_since = None
                    # The watch set is kept: a worker that finishes later
                    # takes the Gap-1 route (_on_watched_worker_done ->
                    # _resume_from_workers from IDLE_READY). The note tells
                    # the LLM what timed out; it is built off the loop.
                    self._spawn_detached(
                        self._queue_worker_timeout(session, int(waited), reason, int(stall)),
                        "worker-timeout",
                    )
                    session.touch()
                    unstuck += 1
                continue

            if v2 is sv2.SessionStateV2.SCOUTING:
                # Unstick if the in-memory task is gone — typically means the
                # server restarted while scout was running. Without this the
                # session sits in SCOUTING forever and any new prompt the user
                # sends just queues behind a phantom turn that will never
                # finish. The same processing_timeout used for PROCESSING is a
                # reasonable bound — scout itself is capped at 180s by config.
                task_alive = session.task is not None and not session.task.done()
                if not task_alive and idle >= processing_timeout:
                    logger.warning(
                        "Unsticking stuck SCOUTING session %s (idle=%ds, no live task)",
                        sid,
                        int(idle),
                    )
                    try:
                        sv2.transition(session, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
                    except Exception as _e:
                        logger.error("scouting unstick failed for %s: %s", sid, _e)
                    session.touch()
                    session.emit_event(
                        {
                            "type": "system",
                            "content": "Session was stuck in scouting (likely a server restart) and has been reset. You can send a new message.",
                        }
                    )
                    unstuck += 1
                    # Drain any queued prompts that piled up behind the phantom turn.
                    if session.pending_messages:
                        self._spawn_detached(self._process_pending(session), "process-pending")
                    continue
                # Long-stuck scouts with no subscribers fall through to the
                # original reap path so we don't keep dead sessions forever.
                if idle >= max_idle * 2 and not session.subscribers:
                    logger.warning("Reaping stuck SCOUTING session %s (idle=%ds)", sid, int(idle))
                    to_reap.append(sid)
                continue

            # IDLE_READY — truly idle, eligible for reap
            if v2 is sv2.SessionStateV2.IDLE_READY:
                if session.subscribers:
                    continue
                if session.has_background_tasks:
                    continue
                if idle < max_idle:
                    continue
                to_reap.append(sid)

        for sid in to_reap:
            self.remove(sid)
            logger.debug("Reaped idle session %s", sid)

        return len(to_reap) + unstuck

    def reap_dead_subscribers(self) -> int:
        """Remove subscriber queues that are full (dead clients)."""
        reaped = 0
        for session in list(self._sessions.values()):
            dead = [q for q in session.subscribers if q.full()]
            for q in dead:
                session.subscribers.remove(q)
                reaped += 1
        return reaped


# Module singleton
_manager: SessionManager | None = None


def get_manager() -> SessionManager:
    global _manager
    if _manager is None:
        _manager = SessionManager()
    return _manager
