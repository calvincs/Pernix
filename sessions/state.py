"""Pernix — AgentSession dataclass. The state machine itself lives in
sessions/state_v2.py; this module only carries the per-session data it
mutates."""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, NamedTuple

# Monotonic source of unique subprocess handles. count() is atomic under the
# GIL, so concurrent tool threads registering at once still get distinct keys.
_process_handle_counter = itertools.count()


class PendingMessage(NamedTuple):
    """One entry on AgentSession.pending_messages.

    Producers used to append two different tuple shapes — a 5-tuple from the
    normal queue and orphan-sweep paths, and a bare 3-tuple from the worker
    resume and worker-timeout paths. _process_pending coped via
    `entry[4] if len(entry) >= 5`, but the rapid-fire combiner and the orphan
    sweep guarded with `len(e) >= 5 and e[4] == ...` and therefore skipped
    short entries silently. That was only harmless because synthetic resume
    messages have no DB row to match against — a shape waiting to be tripped
    over by the next producer.

    Fields:
        message:       the user-visible text handed to the agent
        system_prompt: per-turn system prompt override (None for synthetic)
        pre_saved:     True when the DB row already exists, so run_agent
                       must not insert a second one
        queued_at:     time.monotonic() at enqueue; feeds the rapid-fire window
        msg_id:        DB row id, or None for synthetic messages that were
                       never persisted (worker resume, worker timeout)
    """

    message: str
    system_prompt: str | None = ""
    pre_saved: bool = False
    queued_at: float = 0.0
    msg_id: int | None = None
    # True only for goal auto-continuation prompts: the dispatch path uses
    # this to set/clear session.goal_continuation_active per turn, so a real
    # user message queued behind a continuation never runs snooze-transparent.
    is_goal_continuation: bool = False
    # goal_continuations row id for a continuation that was durably debited.
    # The dispatcher claims that row before starting the turn and settles it
    # after, so a crash between the debit and the dispatch is recoverable at
    # boot instead of silently spending the goal's allowance on nothing.
    continuation_id: int | None = None
    # For a synthetic worker resume: the finished watch-set it was built
    # for. A resume that waited in the queue while its parent parked on a
    # NEW set of workers describes the old set and is dropped at dispatch;
    # the new set's own resume follows. None = never dropped on this ground.
    watch_key: frozenset | None = None

    @classmethod
    def coerce(cls, entry) -> "PendingMessage":
        """Accept a legacy plain tuple and normalize it.

        Defensive: keeps older callers and test fixtures that append raw
        tuples working, so consumers can use attribute access unconditionally.
        """
        if isinstance(entry, cls):
            return entry
        return cls(*entry)


@dataclass
class TurnState:
    """State whose lifetime is exactly one turn.

    Everything here used to live on AgentSession and be hand-reset in three
    separate places (prompt()'s fresh-turn path, _run_agent_safe's turn-start
    path, _resume_from_workers' direct-dispatch path). The three blocks had
    drifted out of sync — retry_count was cleared in all three, another
    counter in only two — which is how a stale retry_requested once leaked across
    a turn boundary and forced a spurious retry despite reflect=pass. Now a
    turn boundary is one assignment: `session.turn = TurnState()`.

    Four of these fields were not fields at all: the retired gates module, sessions/hooks.py
    and the (since retired) telos anomaly hook monkey-patched them onto the AgentSession dataclass
    from outside its class body, so the object's real shape was invisible from
    its definition. tests/test_state_machine_invariants.py pins that shut.

    A retry (check-retry) is NOT a new turn: it re-enters the
    agent via _run_agent_retry, which deliberately does not touch this object.
    retry_count and tool_summary accumulate across a turn's
    attempts on purpose — that accumulation is what bounds the retry ladder and
    what turn close records.

    Deliberately NOT here: error, termination_reason and cancel_requested.
    They stay session-scoped because the previous turn's _finalize_turn may
    still be reading them while the next turn's TurnState has already been
    installed — see the comment in SessionManager._run_agent_safe.
    """

    # --- Check retries (a failing gate or worker check re-runs the turn) ---
    retry_count: int = 0  # retries used this turn
    retry_lessons: str = ""  # lessons carried into the next attempt
    retry_requested: bool = False
    # Tools mechanically disabled for the current retry attempt (reflect's
    # retry_without_tools effector). Enforced twice: removed from the schema in
    # core/agent.py, and refused in core/tools/executor.py.
    retry_excluded_tools: set = field(default_factory=set)

    # --- Tool bookkeeping ---
    # Cumulative per-tool execution summary (LogAct-inspired). Accumulated by
    # the agent loop across every attempt of the turn; turn close writes it
    # into the post-mortem at turn end.
    tool_summary: dict = field(default_factory=dict)
    # Per-attempt view of the same calls (C2): list indexed by attempt-1, each
    # a {tool: {"calls": n, "failures": n}} dict. Exists because reflect's
    # scope-sensitive rules (thrashing's distinct-tool count, per-attempt
    # honesty) misgrade when they read multi-attempt totals — the cumulative
    # dict above stays authoritative for the turn summary and the retry ladder.
    tool_summary_attempts: list = field(default_factory=list)

    # --- Owned by other subsystems, declared here so the shape is visible ---

    # --- Late edits to this turn's user row ---
    # Bumped by the manager's rapid-fire combiner every time it rewrites the
    # running turn's user message in place. The agent loop re-reads that row
    # when it compiles a round, so a combine mid-loop is picked up for free —
    # but a text-only final answer needs no further round, and the appended
    # text was read by nobody. Comparing this against the version the agent
    # last compiled is how that case is caught.
    user_row_version: int = 0

    # --- Interjection ---
    # True for a user turn that started while the session was parked on its
    # workers. When it ends with watched workers still running, the session
    # parks again (FINALIZING -> AWAITING_WORKERS, workers-still-pending).
    interjection: bool = False

    # --- Multi-leg tasks ---
    # A task that parked (ask_user, await_workers) and resumed runs as several
    # legs; the row written when it finishes covers all of them. root_msg_id
    # is the user row that started the first leg, legs the number of legs.
    root_msg_id: int | None = None
    legs: int = 1


def turn_state(session_obj) -> TurnState:
    """Read a session-like object's TurnState, tolerating objects that have none.

    The peripheral hooks (the executor's retry-exclusion guard,
    the job test runner) accept duck-typed or partially-built session objects and
    used `getattr(session, "<field>", <default>)` for exactly that reason.
    Returning a throwaway TurnState preserves that forgiveness now that the
    fields live one level down. Read-only: a write to the throwaway is
    discarded, so callers that must persist go through `session.turn`.
    """
    ts = getattr(session_obj, "turn", None)
    return ts if isinstance(ts, TurnState) else TurnState()


@dataclass
class AgentSession:
    """In-memory state for an active session.

    Everything here outlives a single turn. Anything that does not belongs on
    `turn` (a TurnState, replaced wholesale at each turn boundary) — putting a
    turn-scoped field here means adding it to a reset block somewhere, and the
    reset blocks are exactly what drifted before TurnState existed.

    The session's state lives in `_state_v2` and is mutated exclusively by
    `sessions.state_v2.transition()`. The pre-v2 5-value `SessionState` enum
    and its `state` mirror field were deleted once the v2 machine became
    authoritative — read state via `state_v2._current_state(session)`.

    Nothing outside this module may attach a field to an instance;
    tests/test_state_machine_invariants.py enforces it.
    """

    session_id: str
    task: asyncio.Task | None = None

    # Event system
    events: deque = field(default_factory=lambda: deque(maxlen=2000))
    event_seq: int = 0
    subscribers: list = field(default_factory=list)  # list of asyncio.Queue

    # Error tracking
    error: str | None = None

    # Terminal exit reason for the most recent agent loop run. Survives the
    # post-turn force-reset to IDLE so downstream hooks (_finalize_worker,
    # get_worker_result) can classify completion honestly instead of
    # inferring from state.
    # Legal values: "complete", "round_ceiling", "stuck_loop",
    # "compaction_failed", "cancelled", "error", "interrupted". None = never
    # ran or not yet classified. "round_ceiling" is the round budget running
    # out; "stuck_loop" is the stuck detector force-breaking a repetition loop,
    # which can happen at any round number; "interrupted" is a turn the process
    # died in the middle of, classified by the boot reconcile.
    # Restored from session_state_log when a worker is rehydrated — a capped
    # worker that reads as clean because memory was reaped is a lie the parent
    # pays for.
    termination_reason: str | None = None

    # Session type
    session_type: str = "normal"  # normal | worker | cron | snooze (dream journal) | rlm (run view)
    parent_session_id: str | None = None
    worker_ids: list = field(default_factory=list)

    # Per-session workspace root override (absolute path). None = the shared
    # global workspace (settings.workspace_dir) — the default and the normal
    # case. Set at spawn time for sessions that need filesystem isolation
    # (job test runs, isolated tasks). Runtime-only: not persisted; sessions
    # that need it are re-created with it. Plumbed to file tools per-call via
    # executor context -> paths.WORKSPACE_OVERRIDE.
    workspace_override: str | None = None

    # Incognito (v48). Mirrors sessions.incognito_root: the id of the incognito
    # session this one belongs to (its own id, or its parent's root for a
    # worker or child), None for an ordinary session. Set at create and
    # rehydrate by the manager, which also points workspace_override at the
    # session's folder. Never changed after creation.
    incognito_root: str | None = None

    # Space membership (v33). Mirrors sessions.space_id; set at create and
    # rehydrate by the manager. workspace_home is the space's folder inside
    # the shared workspace (absolute path) — a soft default for relative
    # paths and bash cwd, NOT a sandbox: read/write roots stay global, and
    # workspace_override (a real sandbox) always wins over it. Plumbed via
    # executor context -> paths.WORKSPACE_HOME.
    space_id: str | None = None
    workspace_home: str | None = None

    # Live goal id for token_usage stamping (plan 3b). Resolved at turn
    # start from session_goals when goals_enabled; workers inherit the
    # parent's at spawn so a goal's budget sees fan-out spend.
    active_goal_id: int | None = None

    # Cooperative cancellation flag — checked by agent loop, tools, post-hooks
    cancel_requested: bool = False

    # Message queue (when agent is busy) — deque for O(1) popleft
    pending_messages: deque = field(default_factory=deque)

    # Last user message id+timestamp — used by the rapid-fire combiner in
    # sessions/manager.py to fold messages that arrive within a short window
    # into the same DB row. None when no user turn has run yet on this
    # in-memory session object (after a server restart it stays None until
    # the next prompt — that's fine: rapid-fire only matters within seconds,
    # which doesn't survive a restart anyway).
    # NOTE: this points at the LATEST user message including queued ones, so
    # it's not the right choice for "this turn's user msg" — see below.
    last_user_msg_id: int | None = None
    last_user_msg_at: float = 0.0  # time.monotonic() value

    # Tracks message IDs already re-queued by the orphan sweep or Window B
    # recovery. Prevents perpetual re-queuing of consecutive ask_user answer
    # chains (user→user→user rows with no assistant between them in the DB
    # sequence) — once an orphan ID is swept once, it is never swept again in
    # this server run. Clears on restart (which is fine: genuine orphans from
    # before a restart get one re-queue, then are tracked going forward).
    swept_orphan_ids: set = field(default_factory=set)

    # The user message id that the CURRENTLY RUNNING agent turn is processing.
    # Stable across the whole turn (scout + agent rounds + reflect/retries) so
    # compile_context and reflect can scope to this turn's request and ignore
    # later user messages queued for future turns. Set by run_agent; cleared
    # when the turn finalizes.
    current_turn_user_msg_id: int | None = None

    # Concurrency
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _event_lock: threading.Lock = field(default_factory=threading.Lock)

    # Worker pause/resume
    pause_event: asyncio.Event = field(default_factory=lambda: _make_set_event())

    # Per-session model override (for workers with specific model needs)
    model_override: str | None = None

    # Per-session reasoning effort, set by the user from the model menu.
    # None means "use the Reasoning Effort — Primary setting". Read once at
    # the start of each turn (core/agent.py), so a change applies from the
    # next turn and a turn never switches effort halfway.
    reasoning_effort: str | None = None

    # Per-dispatch tool allow-list for scheduled (cron) runs. Set by
    # the scheduling extension from the job's `allowed_tools` field before the
    # prompt is dispatched, cleared in the same finally as model_override.
    # When set it is EXCLUSIVE: the schema builder intersects the active tool
    # set with it (overriding the builtin force-add and the monotonic
    # allowlist), and the executor refuses anything outside it — the same two
    # enforcement points as reflect's retry_excluded_tools. None (the normal
    # case) means no constraint. Prose bans in job prompts demonstrably do not
    # bind (field case 0ba19fdbc823: bash forbidden in the charter, called 8
    # times on the retry — because the schema still offered it).
    tool_allowlist: frozenset | None = None

    # Per-session context budget override, paired with model_override. When a
    # switch_model call scales the budget to the new model's capacity, the
    # value lives here instead of on global settings so concurrent sessions
    # on different-sized models don't clobber each other's budgets.
    context_budget_override: int | None = None

    # Tracks the model before an agent-initiated switch_model call.
    # Set on the first switch_model in a turn; restored after the turn completes.
    _model_before_agent_switch: str | None = None
    _budget_before_agent_switch: int | None = None

    # Scout report cache
    last_scout_report: Any = None  # ScoutReport or None

    # Everything whose lifetime is one turn. Replaced wholesale — never
    # field-by-field — at each turn boundary. See TurnState.
    turn: TurnState = field(default_factory=TurnState)

    # True while the session's turns are driven by goal auto-continuations.
    # Makes the session snooze-transparent (audit P5); cleared on a real
    # user prompt.
    goal_continuation_active: bool = False

    # Worker watch-set: worker IDs this session is waiting on (Gap 1+2+5)
    _watched_worker_ids: set = field(default_factory=set)
    # Watched workers that finished since the last resume message was built.
    # The resume manifest lists these (plus any unread worker) in full.
    _finished_watch_ids: set = field(default_factory=set)
    # Wall-clock time (time.time()) each id entered _finished_watch_ids. The
    # resume manifest compares it with the row's result_consumed_at, so a
    # worker read after it finished is not listed again.
    _finished_watch_at: dict = field(default_factory=dict)
    # worker id -> time.monotonic() when a purge took a settled worker out of
    # the watch set before the worker's own completion callback ran. That
    # callback then finds the worker unwatched; this is how it knows the
    # purge already counted it, so it does not ask for a second resume.
    _purged_watch_at: dict = field(default_factory=dict)
    # time.monotonic() when this session parked in AWAITING_WORKERS (set by
    # the turn that parked; by the reaper after a restart). Measures the
    # worker-wait ceiling. An interjection keeps it: the ceiling counts from
    # the original park. None when not parked.
    _awaiting_workers_since: float | None = None
    # time.monotonic() when the last turn rooted in a user row started. A
    # queued worker-timeout note older than this was answered by that turn.
    last_user_turn_started_at: float = 0.0
    # Tool record of legs that parked (ask_user / await_workers) and wrote no
    # row. Memory only; moved into the TurnState of the leg that continues
    # the task, and cleared on cancel.
    _parked_tools: dict = field(default_factory=dict)
    _parked_attempts: list = field(default_factory=list)
    _parked_root_msg_id: int | None = None
    _parked_legs: int = 0

    # Subprocesses tools are currently blocked on (bash, RLM children), keyed
    # by an opaque handle. A single slot used to live here, but two concurrent
    # bash calls in one session overwrote each other: the second registration
    # clobbered the first, so a dispatch timeout could no longer kill the first
    # process (its thread stayed blocked for the child's full runtime) and the
    # first `finally` to run cleared the slot out from under the second.
    # Registered and released in the tool's own finally — not at a turn
    # boundary — so entries stay session-scoped. Values are (owner, proc):
    # `owner` is the dispatch call id, which lets a dispatch timeout kill
    # exactly the call that timed out while session cancel kills all of them.
    # Typed loosely to avoid importing subprocess for a field nothing in
    # sessions/ dereferences.
    _active_processes: dict = field(default_factory=dict)
    # Bumped by every user message injected mid-turn. A running bash call
    # compares it with the value it started with and yields when it moves
    # (settings.shell_user_interrupt_after_s). Read from tool threads; a plain
    # int is enough because only the event loop writes it.
    user_steer_seq: int = 0
    # Bumped by notify_parent after a worker's message reached this session.
    # A blocking await_workers compares it with the value it started with and
    # returns, so the model reads the message instead of waiting on, deaf.
    worker_notify_seq: int = 0
    # True while a blocking await_workers call is polling for this session.
    # notify_parent reads it only to word its reply.
    blocking_await_active: bool = False

    # Monotonic-ish timestamp of the last "workers appear stalled" warning
    # emitted by orchestration.await_workers, which logs at most once a minute.
    _await_stalled_logged_at: float = 0.0

    # Activity tracking
    last_activity_time: float = field(default_factory=time.time)

    # Background task reference counting (immune to reaping when > 0)
    _background_refs: int = 0

    # Per-session dangerous tool approvals. Populated by approve_dangerous_tool()
    # after the user confirms via ask_user.
    #
    # Structure: {tool_name: {"scope": str, "persistent": bool}}
    #   scope      — human-readable description of the SPECIFIC action approved
    #                (e.g. "list running processes" not just "bash")
    #   persistent — False (default): consumed after one use, next call needs
    #                new approval; True: stays for session lifetime (for genuinely
    #                repetitive low-risk actions like "browse several web pages").
    #
    # In-memory only — cleared on server restart, requiring re-approval.
    _approved_dangerous_tools: dict = field(default_factory=dict)

    # Per-session memory-recall ledger. Tracks "file_name@epoch" keys for memory
    # entries already surfaced to the model in this session so a follow-up recall
    # (or the search_web internal-knowledge preamble) can collapse duplicates to
    # a short reference instead of re-emitting full bodies. In-memory only.
    # Lock guards check-and-record against parallel tool calls in the same round
    # (e.g. recall + search_web fanned out via asyncio.gather).
    _seen_memory_keys: set = field(default_factory=set)
    _seen_memory_lock: threading.Lock = field(default_factory=threading.Lock)

    # Set by the agent loop when the turn's first main model call is about
    # to go out. The scout memory gate (shadow mode) waits on it so it never
    # delays the turn. A fresh Event per turn; None outside a turn.
    main_call_started: asyncio.Event | None = None

    # v2 state machine fields — written exclusively by sessions.state_v2.transition().
    # Declared here so they appear in __repr__, satisfy type checkers, and avoid
    # getattr() fallbacks at every read site. _state_v2 typed Any to prevent a
    # circular import with state_v2.py (which imports AgentSession under TYPE_CHECKING).
    _state_v2: Any = field(default=None)
    _turn_id: int = field(default=0)
    _retry_index: int = field(default=0)
    _compaction_count: int = field(default=0)
    _state_entered_ms: int | None = field(default=None)

    def emit_event(self, event: dict) -> None:
        """Broadcast event to all subscribers and buffer it.

        Safe from any thread: the buffer append is lock-guarded, and the
        subscriber-queue delivery is marshaled onto the main event loop —
        asyncio.Queue.put_nowait from a tool thread wakes getters without
        waking the selector, so events could arrive late or corrupt loop
        internals (the question modal appearing seconds after ask_user was
        exactly this shape).
        """
        with self._event_lock:
            self.event_seq += 1
            event["_seq"] = self.event_seq
            event["session_id"] = self.session_id
            if "timestamp" not in event:
                event["timestamp"] = time.time()
            self.events.append(event)

        from core.events import run_on_loop

        run_on_loop(self._deliver_to_subscribers, event)

    def _deliver_to_subscribers(self, event: dict) -> None:
        """Push an event to subscriber queues. Must run on the event loop."""
        dead = []
        subscriber_snapshot = list(self.subscribers)
        for q in subscriber_snapshot:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            from core.events import mark_queue_dropped

            mark_queue_dropped(q)
            if q in self.subscribers:
                self.subscribers.remove(q)

    def subscribe(self) -> asyncio.Queue:
        """Create a new subscriber queue."""
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        """Remove a subscriber queue."""
        try:
            self.subscribers.remove(q)
        except ValueError:
            pass

    def touch(self) -> None:
        """Update last activity time."""
        self.last_activity_time = time.time()

    def add_background_ref(self) -> None:
        self._background_refs += 1

    def remove_background_ref(self) -> None:
        self._background_refs = max(0, self._background_refs - 1)

    def register_process(self, proc, owner: str = "") -> str:
        """Track a subprocess so cancel and dispatch-timeout can kill it.

        Returns an opaque handle to pass back to release_process(). Keyed per
        process rather than per session so concurrent tool calls — and a single
        RLM run spawning several children — never overwrite one another.
        """
        handle = f"{owner}#{next(_process_handle_counter)}"
        self._active_processes[handle] = (owner, proc)
        return handle

    def release_process(self, handle: str) -> None:
        """Stop tracking one subprocess. Idempotent."""
        self._active_processes.pop(handle, None)

    def processes_for(self, owner: str) -> list:
        """Live subprocesses registered by one dispatch call."""
        return [proc for _h, (o, proc) in list(self._active_processes.items()) if o == owner]

    def all_processes(self) -> list:
        """Every live subprocess tracked for this session."""
        return [proc for _h, (_o, proc) in list(self._active_processes.items())]

    @property
    def has_background_tasks(self) -> bool:
        return self._background_refs > 0

    @property
    def idle_seconds(self) -> float:
        return time.time() - self.last_activity_time

    @property
    def post_hooks_complete(self) -> bool:
        """True when the turn (including post-hooks) has fully settled.

        Derived from the v2 state machine: True iff state == IDLE_READY.
        Retained as a read-only property so existing consumers (API status
        payloads, frontend scripts, orchestration checks) keep working.
        Writers must go through state_v2.transition() — bare assignments
        are gone."""
        from sessions.state_v2 import SessionStateV2, _current_state

        return _current_state(self) == SessionStateV2.IDLE_READY

    @property
    def waiting_for_input(self) -> bool:
        """True iff the turn is suspended on ask_user.

        Derived from the v2 state machine: True iff state == AWAITING_USER."""
        from sessions.state_v2 import SessionStateV2, _current_state

        return _current_state(self) == SessionStateV2.AWAITING_USER

    @property
    def waiting_for_workers(self) -> bool:
        """True iff the session suspended via await_workers(suspend=True).

        Derived from the v2 state machine: True iff state == AWAITING_WORKERS."""
        from sessions.state_v2 import SessionStateV2, _current_state

        return _current_state(self) == SessionStateV2.AWAITING_WORKERS


def _make_set_event() -> asyncio.Event:
    """Create an Event that starts in the set (running) state."""
    e = asyncio.Event()
    e.set()
    return e
