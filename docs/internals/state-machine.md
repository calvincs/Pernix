# Pernix Agent Harness — Request Architecture

Complete walkthrough of how requests flow through the harness: session lifecycle, the agent turn loop, sub-agent workers, and the loop inside workers. File:line citations reference the repo at the time of writing.

> **True state machine (v2)** — amended 2026-04-20, legacy layer deleted 2026-08-07; delivery/settlement audit 2026-09-10
>
> The "five states + orthogonal flags" model this document originally described is **gone from the code**, not merely superseded. The only state machine is `sessions.state_v2`: a ten-state enum, one mutator (`transition()`), one persisted column (`sessions.state_v2`, migration v16), one log table (`session_state_log`, migration v13), and one `session.state_changed` SSE event per transition. The old 5-value enum, the `session.state` mirror field it lived in, and the bridge tables that translated between them were deleted along with the redundant per-transition write to the legacy `sessions.state` column (which still exists in the schema — see the note in `db/database.py` — but is no longer maintained).
>
> §0 below is the current specification. §§1–5 are retained for the parts of the turn pipeline that did not change (scout, retries, snooze, cancel, workers); the subsections that documented the deleted enum and its orthogonal flags have been removed.

---

## 0. State Machine v2 (current)

### 0.1 States (10)

| State | Purpose | Accepts new prompt? |
|---|---|---|
| `IDLE_READY` | No active turn; ready for any prompt | Yes |
| `SCOUTING` | Scout agent running (fresh context, fast model) | Queued |
| `PROCESSING` | Main agent loop running | Queued |
| `COMPACTING` | Context compaction in-flight (proactive / critical / API overflow) | Queued |
| `PAUSE_REQUESTED` | Pause asked for; the agent hasn't reached its next pre-round gate yet | Queued |
| `PAUSED` | Session parked at `await session.pause_event.wait()` | Queued |
| `CANCELLING` | `cancel_requested` observed; post-hooks skipped, transient | **Rejected** |
| `FINALIZING` | Post-hooks running (title, distill scheduling, worker checks, turn close, worker finalize) | Queued |
| `AWAITING_USER` | `ask_user` posted a question; turn terminated cleanly | Yes (a reply resumes the turn; question answers use the answer endpoint) |
| `AWAITING_WORKERS` | Parent session parked while watched workers run; auto-resumes when they settle | Queued |

Deleted from the legacy enum: `ERROR` (folded into `FINALIZING` with `termination_reason="error"`), `DELETED` (was never set).

### 0.2 Transition graph

```
IDLE_READY       → SCOUTING          reason=prompt-arrived
SCOUTING         → PROCESSING        reason=scout-done
SCOUTING         → FINALIZING        reason=scout-error       (term=scout_error)
SCOUTING         → CANCELLING        reason=cancel-requested
PROCESSING       → COMPACTING        reason=compact-{proactive|critical|overflow}
COMPACTING       → PROCESSING        reason=compact-done
COMPACTING       → FINALIZING        reason=compaction-failed|agent-error
COMPACTING       → CANCELLING        reason=cancel-requested
PROCESSING       → AWAITING_USER     reason=ask-user
PROCESSING       → PAUSE_REQUESTED   reason=pause-requested   (workers and main sessions)
PROCESSING       → CANCELLING        reason=cancel-requested
PROCESSING       → FINALIZING        reason=loop-complete|round-ceiling|stuck-loop|agent-error|compaction-failed
PAUSE_REQUESTED  → PROCESSING        reason=resume
PAUSE_REQUESTED  → FINALIZING        reason=loop-complete|round-ceiling|stuck-loop|agent-error|compaction-failed
PAUSE_REQUESTED  → AWAITING_USER     reason=ask-user
PAUSE_REQUESTED  → AWAITING_WORKERS  reason=workers-dispatched
PAUSE_REQUESTED  → COMPACTING        reason=compact-{proactive|critical|overflow}
COMPACTING       → PAUSE_REQUESTED   reason=compact-done-paused
FINALIZING       → CANCELLING        reason=cancel-requested
PAUSE_REQUESTED  → PAUSED            reason=pause-observed
PAUSE_REQUESTED  → CANCELLING        reason=cancel-during-pause
PAUSED           → PROCESSING        reason=resume
PAUSED           → CANCELLING        reason=cancel-during-pause
CANCELLING       → IDLE_READY        reason=cancel-complete|cancel-timeout
FINALIZING       → SCOUTING          reason=check-retry    (same turn_id, retry_index++; reflect-retry before 3.5.2)
FINALIZING       → IDLE_READY        reason=turn-complete|finalize-error
AWAITING_USER    → SCOUTING          reason=answer-received    (new turn_id, parent_turn_id=prev)
AWAITING_USER    → CANCELLING        reason=cancel-requested
AWAITING_USER    → IDLE_READY        reason=question-dismissed
PROCESSING       → AWAITING_WORKERS  reason=workers-dispatched
AWAITING_WORKERS → SCOUTING          reason=workers-complete
AWAITING_WORKERS → IDLE_READY        reason=worker-timeout
AWAITING_WORKERS → CANCELLING        reason=cancel-requested
AWAITING_WORKERS → SCOUTING          reason=prompt-arrived     (a user message interjects; workers keep running)
FINALIZING       → AWAITING_WORKERS  reason=workers-still-pending  (an interjection ended with watched workers still running)
(9 states)       → IDLE_READY        reason=reaper-unstick     (every state except IDLE_READY)
(any active)     → IDLE_READY        reason=cancel-timeout     (cancel raced the turn's own exit)
```

The escape-hatch rows are shorthand: `TRANSITIONS` in `sessions/state_v2.py` spells out one edge per source state rather than a wildcard, so an unexpected `(from, reason)` pair is logged as an invariant violation and rejected without advancing state.

No more `force_state()`. If a situation needs to "force," the edge is in the graph with an explicit reason (e.g. `reaper-unstick`, `cancel-timeout`, `finalize-error`).

**A rejected edge is a code defect, and it is loud.** `transition()` returns
`False` rather than forcing, so the turn does not crash — but it also does not
advance: it sits in its old state with no post hooks, queued prompts stalled
and the pause/cancel controls hidden, until the reaper unsticks it up to a
minute later. Rejections are therefore logged at ERROR with the pair, and
counted per edge in `sessions.state_v2.rejected_transition_stats()`, which
`/api/health/detailed` publishes as `sessions.rejected_transitions`. A
non-zero count there means some producer emits a pair the graph never
declared — declare the edge.

**Manager code moves a session only through `_go()`** (`sessions/manager.py`).
It wraps `transition()`, swallows a failed state-log write or emit (logged at
ERROR, returns `False`), and returns the bool; a refusal is also logged at
WARNING as "the step after it is skipped". Sites whose next step depends on the
move branch on `False` and leave the session in its real state: turn start (no
scout, no agent, no finalize), `scout-done` (no agent run; still SCOUTING means
the write failed, so the turn fails through `scout-error`), `check-retry` (no
retry run), `workers-still-pending` (no park stamp; the turn closes through
`turn-complete`), pause and resume (the pause gate is put back and the control
returns `rejected`), and the cancel endpoint's AWAITING_USER path (no
`session.cancelled` event when the first hop is refused). A cancel entry that is
refused still cascades to watched workers: nothing stops the user's Stop. Calls
that can lose a benign race pass `expect_reject=True`: the reaper, boot
reconcile and the cancel races in turn finalization. An undeclared edge there is
not attempted, so it neither logs nor counts in `rejected_transitions`.

The producers that compose a reason at runtime are enumerable, so the edges
they can emit are checked by test rather than discovered in production:

- `sessions.manager.TERMINATION_TO_V2` × `TERMINATION_ROUTED_STATES`
  (`PROCESSING` and `PAUSE_REQUESTED` both exit through the same mapping —
  that is how a paused turn ending on `compaction_failed` reached an edge
  only `COMPACTING` had).
- `sessions.manager.finalize_failure_reason()` × every state finalization can
  die in, which is every state but `IDLE_READY` — that is where the missing
  `(CANCELLING, reaper-unstick)` edge came from.

### 0.3 State log (migration v13)

Accepted transitions update `sessions.state_v2` and append the log in the same transaction. Memory and SSE advance only after commit; a persistence failure leaves the prior state intact.

Table: `session_state_log` (append-only). Columns: `session_id, turn_id, parent_turn_id, retry_index, compaction_count, from_state, to_state, reason, termination_reason, reflect_count, timestamp_ms, elapsed_ms` (`reflect_count` holds the turn's check-retry count; Python reads it as `retry_count`, and the column keeps its old name. Plus `eval_count`, a retired column nothing writes or reads).

- `turn_id` increments on `prompt-arrived`, `answer-received` and `workers-complete`. An answer turn gets `parent_turn_id = <previous turn_id>` so the UI can group multi-round dialogs.
- `retry_index` increments on `check-retry` (and on `reflect-retry`, its name before 3.5.2: an old row still validates and renders, until 3.5.3); all rows in a retry share the same `turn_id`.
- `compaction_count` increments each time PROCESSING → COMPACTING happens within a retry.
- Retention: `retention.prune_cron()` (`core/retention.py:84-109`) prunes rows older than 30 days while keeping the most recent 500 per session, so the last turn of every session stays inspectable regardless of age. Snooze's Activity 7 (`cron_cleanup`) and maintenance's 24h fallback own the cadence; the sweep itself lives in `core/retention.py`, not `core/snooze.py`.

### 0.4 SSE events

- `session.state_changed {from, to, reason, turn_id, retry_index, compaction_count, termination_reason, parent_turn_id, capabilities}` — emitted for every transition. Canonical lifecycle signal.
- `session.prompt_rejected {reason: "cancelling" | "queue_full" | "shutting_down" | "no_agent_runner"}` — emitted when a prompt is refused.
- `worker.done {worker_id, termination_reason, error}` — emitted on parent session when a worker's full turn settles.

Existing payload-detail events (`scout.start`, `stream.token`, `tool.call.*`, `context.compacting`, `reflect.*`, `turn.complete`, `worker.started`) remain and continue to fire. Later additions on the same stream:

- `check.circuit_breaker {attempts, signature}` (named `reflect.circuit_breaker` before 3.5.2; the client accepts both) (`sessions/hooks.py`, `_apply_check_retry`) — a check retry was refused because the last two attempts failed identically.
- `goal.budget_exceeded {reason}` (`core/agent.py:1858`) — the in-turn budget checkpoint tripped mid-round; the loop breaks with `termination_reason="budget_exhausted"`.
- `goal.continuation {goal_id, ordinal, budget}` (`sessions/manager.py:767`) — an auto-continuation turn was enqueued for the active goal.
- `context.view_pruned {stubbed}` (`core/context/compiler.py:1407`) — budget-gated view pruning stubbed N oversized tool results out of the compiled view.
- `session.message_combine_skipped {message_id, reason}` (`sessions/manager.py:1245`) — a rapid-fire message could not be folded into the in-flight turn and was queued instead.

Every one of these must also appear in `EVENT_TYPES` in `static/js/sse.js`: `EventSource` only dispatches to listeners registered by exact name, so an unlisted event is silently dropped, `_lastSeq` never advances for it, and the client's gap detection fires a spurious soft reload on the next subscribed event.

### 0.5 Flag disposition

| Flag (was) | Now |
|---|---|
| `post_hooks_complete` | Derived read-only property: `True` iff `state == IDLE_READY` |
| `waiting_for_input` | Derived read-only property: `True` iff `state == AWAITING_USER` |
| `cancel_requested` | Kept as cooperative bool signal (HTTP cancel endpoint sets it outside the lock) |
| `pause_event` | Kept as asyncio primitive (also preserves a pending pause through COMPACTING) |
| `retry_requested` | Kept as an internal post-hooks flag |
| `has_background_tasks` | Kept (orthogonal — snooze/distill, not turn state) |
| `termination_reason` | Kept, typed as `TerminationReason` enum, copied into state_log |

### 0.6 Prompt acceptance policy

Enforced in `Manager.prompt()` (`sessions/manager.py`):
- **IDLE_READY** / **AWAITING_USER** → run now. AWAITING_USER routes via `answer-received` automatically because `_run_agent_safe` detects the starting state.
- **SCOUTING** / **PROCESSING** / **COMPACTING** / **PAUSE_REQUESTED** / **PAUSED** / **FINALIZING** → queue on `pending_messages`.
- **CANCELLING** → reject with `session.prompt_rejected{reason:"cancelling"}`.

The task remains the admission owner through finalization. `_run_agent_safe` restores model overrides and records the execution's outcome **after** verification retries and **before** dispatching the next queued run. A failed retry or cancellation during verification therefore cannot report the first attempt's success.

#### Steering and control contract

`Manager.steer()` is shared by browser corrections and worker steering. A live scouting/processing/compacting/paused turn receives a persisted injected row; finalizing or idle work follows normal admission. Corrections carry `delivery_status=pending` and increment the running turn's input version, so a correction arriving after compilation gets another pass. The compiler pins pending rows and retains them across compaction, while excluding prompts queued for later turns. A successful provider response marks only the pending rows actually included in that request `consumed` and emits `message.consumed`. Unread rows are recovered as queued work if the turn ends first. Cancellation retires unread rows; settled or consumed rows are not replayed. This is at-least-once delivery: a process failure before acknowledgement can replay input.

Question answers and dismissals close the question and persist the accepted input in one transaction. For an **answer**, rejected admission returns HTTP 409 and leaves the question open — the user's answer is real input and re-submitting it is a sensible thing to ask of them.

A **dismissal** is not. It is the user saying "never mind", so it has no failure they can act on, and refusing it leaves the question row open *and* the session in `AWAITING_USER` — which nothing else clears, because the reaper only unsticks an `AWAITING_USER` session whose question row is already gone. Every path through `/dismiss` therefore ends with the row deleted: a missing session row returns `dismissed`, and a refused notice (`queue_full`, `shutting_down`, `cancelling`) deletes the row, takes the declared `question-dismissed → IDLE_READY` edge, and returns `{"status": "dismissed", "notice_delivered": false, "detail": "<reason>"}` — information, not an error. The only thing lost is the agent's transcript notice that the question went unanswered.

Chat and steering endpoints also report admission refusal instead of claiming success.

`Manager.control_session()` owns pause/resume validation for browser and worker controls. Status and state-change events expose `capabilities`; the browser uses them to enable controls. Pause applies only to a live processing task and takes effect at the next checkpoint. Resume can withdraw an unobserved pause. If the last response finishes first, the turn settles and clears the pause signal rather than leaving a dead task paused.

### 0.7 Reaper rules (10-state)

Sessions/manager.py `reap_idle_sessions()`:

| State | Rule |
|---|---|
| IDLE_READY | Reap from memory if `idle > max_idle`, no subscribers, no background refs |
| SCOUTING | If the task has already exited: force IDLE_READY (reaper-unstick) at `min(max_idle, 300)`s — a server restart mid-scout. Otherwise: reap from memory at `idle > 2×max_idle` if no subscribers |
| PROCESSING | Force IDLE_READY (reason=reaper-unstick) at `min(max_idle, 300)`s, only once the task has actually exited and no background refs remain |
| COMPACTING | Force FINALIZING (compaction-failed) at 120s, only once the task has actually exited |
| PAUSE_REQUESTED | Force IDLE_READY at 60s, only once the task has actually exited |
| PAUSED | Never reap for inactivity. Safety net: force IDLE_READY at 24h or if parent deleted |
| CANCELLING | Force IDLE_READY (cancel-timeout) at 30s |
| FINALIZING | Force IDLE_READY (finalize-error) at 120s if no background refs remain |
| AWAITING_USER | Never reap for inactivity. Force IDLE_READY only if the question row is gone and `idle > max_idle` |
| AWAITING_WORKERS | Auto-resumes when watched workers settle. Empty watch-set: force IDLE_READY (reaper-unstick) at `idle ≥ max_idle` (1800s). Non-empty watch-set: force IDLE_READY (worker-timeout) when no watched worker has progressed for `WORKER_STALL_S` (3600s, its own constant, not tied to `max_idle`; a live subprocess or a queued LLM slot counts as progress), or when the park reaches `WORKER_WAIT_CEILING_S` (24 h; the only bound on a parent whose worker keeps a live child process). The watch set is kept, and a synthetic note lists the finished and still-running workers; when a user message is already queued the note is injected into that turn instead. A user message to a parked parent starts an interjection turn at once (`prompt-arrived`); it parks again (`workers-still-pending`) if watched workers are still running when it ends |

**Interjections on a parked parent.** A message a person sends to a session in AWAITING_WORKERS runs at once as its own turn (`prompt-arrived`), and the session parks again afterwards if watched workers still run (`workers-still-pending`). Rules that hold around it:

- Only a person's message interjects. A scheduled job, a worker's notification or a goal continuation that is queued while the parent is parked stays queued, in order, and runs after the workers' resume (`_runs_while_parked`).
- The wait ceiling counts from the original park. `_awaiting_workers_since` is set by the turn that parks, kept through an interjection and its re-park, and cleared when a turn continues the task.
- A worker that a purge removed from the watch set as already settled (the re-park check, the reaper, a sibling's callback) leaves a short claim behind; its own completion callback then asks for no second resume.
- The worker-timeout note is delivered inside a turn that is already running, as an injected harness row. It runs as a turn of its own only when nothing else is in flight or queued.
- The interjection's user row carries `interjection: true` in its metadata. The parked task's `turn_metrics` subtract the model calls between that row and the row that starts the task's next leg.

### 0.8 API / observability

- `GET /api/sessions/{id}/status` — now includes `state` (new 10-value enum, defined in `sessions/state_v2.py:SessionStateV2`), `compat_status` (legacy 3-value for CLI compat), `turn_id`, `retry_index`, `termination_reason`, and `capabilities`.
- `GET /api/sessions/{id}/state-log?since_id=<id>&limit=<n>` (or `tail=true&limit=<n>` for the newest window, paged backward with `before_id`) — raw replay of the transition log, one row per `state_v2.transition()` call.
- `GET /api/sessions/{id}/turns?before_turn=<id>&limit=<n>` (default `limit=20`, clamped 1–100, newest turn first, `has_more` on the response) — one assembled record per turn instead of raw log rows: phases with wall-clock durations, tool calls (name, argument digest, latency, the *executor's* error flag rather than a `"traceback"` string match), the scout report, the reflect retry chain, eval gate attempts, compaction summaries, notices, and token totals. It joins the same `session_state_log` / `messages` / `token_usage` rows `/state-log` exposes raw — added so the client doesn't have to download and join the whole transcript itself to render a turn header. `db.get_turns()` (`db/models.py`) does the assembly.
- `POST /api/sessions/{id}/workers/{wid}/pause` / `/resume` — HTTP wrappers over the state-machine-aware `pause_worker` / `resume_worker` tools.
- The frontend **State timeline** modal (`openTimeline()` in `static/js/components/modals/timeline.js`, opened from the status bar's state badge) has three tabs — **Lane** (default; one row per turn, built from `/turns`, with a **Story** detail panel under the selected row, not a fourth tab), **Map** (the state machine itself: all ten states and all distinct edges of `TRANSITIONS`, hand-laid as one SVG — replacing the Mermaid diagram removed in v3.1), and **Timeline** (the raw transition/tool-call feed, still `/state-log`-driven). Full UI mechanics: [web-client.md § The State timeline](web-client.md#the-state-timeline).

---

## Table of Contents

1. [Session Lifecycle](#1-session-lifecycle)
2. [Agent Turn Loop](#2-agent-turn-loop-tool-calls-within-a-session)
3. [Sub-Agent Workers](#3-sub-agent-workers)
4. [Loop Inside a Worker](#4-loop-inside-a-worker)
5. [Summary Table](#5-summary-table)

> **Archive.** Sections 1-5 predate the v2 state machine. Their descriptions of the turn pipeline — scout, ask_user, cancel, snooze, worker orchestration — still hold (the LLM reflect grade they mention was removed in 2026-12; see §1.4), and the file:line citations are a useful map even where they have drifted. Their descriptions of *state* do not: read every mention of a state name, a transition, or the `post_hooks_complete` / `waiting_for_input` gates against §0, which is authoritative.

---

## 1. Session Lifecycle

### 1.1 Entry points

Three ways a request lands in a session:

- **REST** — `POST /api/chat` at `api/routers/chat.py:259-303` → `Manager.get_or_create()` (`sessions/manager.py:350`) → stores user message → `Manager.prompt()`
- **Cron / snooze** — idle-time scheduler creates sessions with `session_type="cron"` for memory consolidation/distillation
- **Worker spawn** — a parent session calls `spawn_worker` (`core/extensions/orchestration/__init__.py:57`) which creates a child session with `session_type="worker"` and `parent_session_id` set

### 1.2 The lock and the queue (`manager.py:940`)

`Manager.prompt()` acquires `session.lock` (asyncio.Lock, `async with session.lock:` at `manager.py:968`), then:

- **ready** (IDLE_READY / AWAITING_USER, and not still settling a prior turn — `_turn_in_flight`) → launch `_run_agent_safe()` (`manager.py:1211`). Which states count as ready, and which reject rather than queue, is §0.6.
- **busy** → fold into the running turn's message row if it lands within the 3s rapid-fire window (`RAPID_FIRE_WINDOW_SECONDS`, `manager.py:24`), else append to `session.pending_messages` deque and emit `session.queued` (`manager.py:1071-1080`)
- **queue full** (`len >= MAX_PENDING_MESSAGES`, 50, a constant in `sessions/manager.py`) → reject with `session.queue_full` event (`manager.py:995-1008`)

When the turn finishes, `_process_pending()` (`manager.py:2359`) drains the next queued message under the same lock.

Note: `manager.prompt()` also **cancels snooze** (`manager.py:963`: `get_snooze().request_cancel()`) — user work preempts background consolidation.

### 1.3 Full turn timeline (with every phase)

```
prompt() arrives                                  (manager.py:940)
  ├─ cancel snooze (unless snooze-transparent)     (manager.py:963)
  └─ acquire session.lock                          (manager.py:968)
      ├─ IDLE_READY / AWAITING_USER, not settling? → launch _run_agent_safe   (manager.py:1211)
      └─ else → fold into rapid-fire row, enqueue, or reject (queue_full)

_run_agent_safe:                                  (manager.py:1260)
  session.turn = TurnState()                      (manager.py:1300)
  IDLE_READY/AWAITING_USER/AWAITING_WORKERS → SCOUTING   (manager.py:1332)
       → run_scout                                [scout.start / scout.done]
  SCOUTING → PROCESSING
       → run_agent()                              (agent.py:1133) [stream tokens, tool calls]

       ┌─ INSIDE the agent loop, per-round gates:
       │    _pre_round_gate (agent.py:1834): cancel_requested → return "cancelled" (:1841)
       │                                     pause_event clear → await, re-check cancel (:1867-1886)
       │    _post_round_gate (agent.py:1891): cancel_requested → terminate "cancelled" (:1907)
       │                                      waiting_for_input → persist "waiting" assistant msg,
       │                                        termination="complete", suspend (:1914) — ask_user
       │                                        suspends the TURN, not the state
       │                                      waiting_for_workers → suspend the same way (:1917)
       └─ normal exit → termination ∈
              {complete, round_ceiling, compaction_failed, budget_exhausted}

  except asyncio.CancelledError (manager.py:1355): → CANCELLING, termination="cancelled",
       cascades cancel to any watched workers
  except Exception (manager.py:1395): → FINALIZING via scout-error or agent-error,
       termination="scout_error"/"error" (no ERROR state — see §0.1)

  finally: await self._finalize_turn(...)          (manager.py:1437-1440)
    cancelled? → CANCELLING/timeout → IDLE_READY, skip post-hooks entirely,
                 notify a watching parent, drain any messages queued during
                 the race, return                  (manager.py:1456-1528)
    else: PROCESSING/COMPACTING → FINALIZING        (manager.py:1536-1557)

    ── POST-HOOKS + RETRY LOOP (state==FINALIZING) ──
      while True:                                   (manager.py:1564-1617)
        _run_post_hooks()  → gated on state==FINALIZING; a queued user message
                              runs them in the shorter "superseded" form
                              → title, stale-question cleanup, distill,
                                worker checks, turn close, check retry (sessions/hooks.py)
        if retry_requested and count < cap and queue empty and still FINALIZING:
          _run_agent_retry()  → SCOUTING → PROCESSING → FINALIZING again  (manager.py:2008)
          continue
        break
    ────────────────────────────────────────────────────────────────

    restore per-session model override, AFTER all retries   (manager.py:1655-1695)
    if worker: _finalize_worker                             (manager.py:1703-1706)
    goal-continuation enqueue, if any                        (manager.py:1716-1720)
    FINALIZING → IDLE_READY (turn-complete)                  (manager.py:1722-1731)
    emit turn.complete                                       (manager.py:1739)
    notify parent if worker (worker.done)                    (manager.py:1762-1781)
    _process_pending()                                       (manager.py:1784)
```

`post_hooks_complete` is not assigned anywhere in this path — it is derived from `state == IDLE_READY` (§0.5), so it flips true automatically the moment the FINALIZING→IDLE_READY transition above lands.

### 1.4 Check retry: a retry-loop INSIDE the turn

When a worker check fails, `_apply_check_retry()` (`sessions/hooks.py`) sets `retry_requested` and `_run_agent_retry()` re-enters `SCOUTING → PROCESSING → FINALIZING` **within the same user turn**, re-feeding the retry directive into the scout — the failing check's output (`_build_retry_directive()` in `sessions/manager.py`). Bounded by `check_max_retries` (or `check_max_retries_worker` for workers), plus a circuit breaker when the last two attempts failed identically. No model grades the turn; the LLM reflect grade was removed in 2026-12. Eval retries have their own independent budget (`_EVAL_MAX_RETRIES` in `manager.py`) with the same mechanic; since 3.2 removed the feature-eval loop nothing requests one. So a single user turn can cycle `FINALIZING → SCOUTING → PROCESSING → FINALIZING` up to `1 + check_max_retries` times before settling into `IDLE_READY`.

### 1.5 Turn-close verdicts and how they manifest

Turn close (`core/turn_close.py`) writes one post-mortem per attempt with `{verdict, failure_cause, confidence, verification}` derived from worker checks and `termination_reason`; no row for a cancelled turn, and none while a turn is suspended in `AWAITING_USER` or `AWAITING_WORKERS` (the turn that resumes it writes the row, with the suspended leg's tool calls in its `tool_summary`). For workers, the worker checks also write a `reflect`-role row that `get_worker_result` turns into the result header:

- `pass` → loop breaks, turn settles; worker auto-stamp header reads `# Worker result (last reply; no report file was written; reflect=pass)` (`_finalize_worker` in `sessions/manager.py`; older stamps read `# AUTO-STAMPED (...)` and are still recognized)
- `retry` from a failing worker check → retry loop re-runs scout+agent with the retry directive prepended
- `escalate` → no retry; worker header `# ESCALATED (...)`, signalling parent not to trust the output
- retries exhausted with verdict still `retry` → `# UNVERIFIED (worker reflect: verdict=retry, retries exhausted)`
- `unchecked` (nothing was checked; confidence 0, neither a win nor a loss) → no retry
- no verdict recorded → `# UNVERIFIED (no reflect verdict recorded — quality not gated)`

Other terminal conditions also get distinct headers (`manager.py:1843-1849`):
- `round_ceiling` / `compaction_failed` → `# INCOMPLETE`
- `cancelled` → `# CANCELLED`
- `error` (or an unset reason with `session.error` set) → `# ERROR (worker exited with error: …)`

### 1.6 `ask_user` is a turn terminator, not a pause

When the agent calls `ask_user`:

1. `dialog_tools.py` records the question and transitions the session to `AWAITING_USER` (`ask-user`)
2. Agent loop notices **after the round completes**: writes a placeholder assistant message, emits `stream.done`, sets `termination_reason="complete"`, returns
3. Post-hooks run normally (turn close treats it as a complete turn)
4. The session parks in `AWAITING_USER` — a real state, not a flag on an idle session
5. When the user answers: `POST /api/questions/{id}/answer` calls `manager.prompt()` with the answer (`api/routers/questions.py:23-24`) — **a brand-new turn**, entered via `answer-received` and chained to the previous one by `parent_turn_id`

The turn genuinely terminates; nothing is blocked waiting. `waiting_for_input` survives only as a read-only property meaning `state == AWAITING_USER`, so consumers that need to tell "done" from "parked on a question" have an honest signal.

### 1.7 Snooze is process-global, not session-local

Snooze (`core/snooze.py`) is a singleton background runner doing memory consolidation, user-insight extraction, dedup, and FTS5 reconciliation. It is NOT a session state. Interaction points:

- Any user message arrival cancels snooze (`manager.py:963`: `get_snooze().request_cancel()`), except for snooze-transparent session types (`SNOOZE_TRANSPARENT_TYPES`, `core/snooze.py:57`)
- Snooze skips cycles when any session is non-idle (`core/snooze.py:165-179` checks every session against the v2 enum — `IDLE_READY`, `AWAITING_USER` and `AWAITING_WORKERS` count as idle; `manager.py:2677` provides `has_active_work()` which also trips on `has_background_tasks`)
- Post-hooks (which distillation runs under, via `run_post_task_hooks`) hold `session.add_background_ref()` for their duration (`manager.py:2510`) so the reaper won't sweep the session out from under them
- Uses `settings.background_model` exclusively — no primary-model cost

### 1.8 Cooperative cancel

`session.cancel_requested` is checked at both round-boundary gates inside the agent loop, `_pre_round_gate` (`agent.py:1841`) and `_post_round_gate` (`agent.py:1907`). On trip:

- agent returns with `termination_reason="cancelled"`
- `_finalize_turn` **skips post-hooks entirely** on the `was_cancelled or session.cancel_requested` early-return branch (`manager.py:1456-1528`)
- still drains any message that landed during the cancel race (`manager.py:1526-1527`) — but the retry/post-hooks loop itself never runs
- one helper closes every cancel inside a turn, `_complete_cancel(session, notice=, notify_parent=)`: clears the cancel flag, takes the edge `_cancel_edge()` picks (`cancel-complete` from CANCELLING, `cancel-timeout` from any other busy state, none when already IDLE_READY), writes the `[turn cancelled — <edge>]` notice row, clears `current_turn_user_msg_id`, emits `turn.complete` and, for a worker, fires `worker.done` and the parent's watch-set callback. It serves both the cancelled branch and a cancel that lands during a verification retry. A cancel that interrupts `_finalize_turn` itself uses `_cancel_edge()` only and emits nothing

### 1.9 Reaper (background correction, `reap_idle_sessions` at `manager.py:2701`)

Not part of a normal turn, but part of the lifecycle:

- **Stuck PROCESSING** (idle past `min(max_idle, 300)`s, task already exited, no background tasks) → force-reset to IDLE_READY via `reaper-unstick` — handles the case where the agent task died without reaching `finally`
- **Stuck SCOUTING** (task already exited: same threshold as PROCESSING; task still alive: reaped from memory at `idle > 2×max_idle` if no subscribers) — the full per-state matrix is §0.7, which is authoritative here
- **Truly IDLE_READY** (no subscribers, no background tasks, idle ≥ `max_idle`) → reaped from memory
- Protected IDs (`protected_ids` set) are never reaped

### 1.10 Visual: what a session looks like

```
                 ┌────────────────────────────────────────────────────┐
                 │                   state == IDLE                    │
                 │  ┌────────────────────────────────────────────┐    │
                 │  │ post_hooks_complete=True                   │    │
                 │  │ waiting_for_input=False                    │    │
                 │  │ has_background_tasks=False                 │    │
                 │  │   → truly done, eligible for reap          │    │
                 │  │   → snooze may run (global)                │    │
                 │  └────────────────────────────────────────────┘    │
                 │  ┌────────────────────────────────────────────┐    │
                 │  │ post_hooks_complete=False                  │    │
                 │  │   → checks/title/distill in flight       │    │
                 │  │   → check_workers reports "unknown"        │    │
                 │  │   → may loop back into SCOUTING on retry   │    │
                 │  └────────────────────────────────────────────┘    │
                 │  ┌────────────────────────────────────────────┐    │
                 │  │ waiting_for_input=True                     │    │
                 │  │   → turn terminated by ask_user            │    │
                 │  │   → next POST to /answer starts new prompt │    │
                 │  │     which clears the flag                  │    │
                 │  └────────────────────────────────────────────┘    │
                 └────────────────────────────────────────────────────┘
                                 │  ▲                           ▲
                    new prompt   │  │ finally:                  │ /answer POST
                    or retry     │  │ force IDLE                │ triggers new prompt
                                 ▼  │                           │
                            SCOUTING ├─► PROCESSING ────────────┤
                                │   │          │
                                └──► ERROR ◄───┘
                                      │
                                      └── finally force → IDLE
                                          (ERROR accepts new prompts)
```

> **Archival note.** The `ERROR` state in this diagram is pre-v2 — it was deleted; errors are now `FINALIZING` with `termination_reason="error"` (see §0.1).

---

## 2. Agent Turn Loop (tool calls within a session)

### 2.1 The loop (`run_agent`, `core/agent.py:1133-1798`)

Iterates in windows of `settings.max_tool_rounds` (default 500); when a window ends on a healthy turn (tools were called, no error, not stuck) a new window starts, up to `MAX_ROUNDS_PER_TURN` (5,000) rounds per turn, after which (or on an unhealthy turn) the loop ends with `round_ceiling`:

1. **Pre-round gates** (`_pre_round_gate`, `agent.py:1834`) — check `session.cancel_requested`, await `session.pause_event` (for worker pause/resume)
2. **Compile context** (`agent.py:1359-1371`) — `compile_context()` in `core/context/compiler.py` returns compacted messages + active tool schemas + scout-report section + resource header (rounds left, token budget). Compaction runs as a view transform; stored messages are never mutated.
3. **LLM stream** (`stream_with_failover` in `core/llm/stream_ladder.py:164`, called at `agent.py:1445-1471`) — emits `stream.token` events, merges partial tool-call deltas by id, and owns the retry/fallback ladder: a context overflow comes back to the loop for a compaction-retry (once per turn), a provider failure falls back to the Backup role (`settings.fallback_model`) and stays there for the rest of the turn (`_tried_fallback` is per-turn sticky)
4. **Response check** (`agent.py:1538-1616`)
   - No tool calls → save assistant message, `termination_reason="complete"`, exit
   - Tool calls → proceed to validate + execute
5. **Dedup + stuck detection** (`StuckDetector`, `agent.py:113-405`; dedup in `_ToolCallGate`, `agent.py:728`) — hash-dedup exact repeats; semantic dedup for expensive tools in `_SEMANTIC_DEDUP_TOOLS = {"call_model"}` (same model + same images = near-duplicate regardless of prompt wording — `agent.py:441`). `StuckDetector` evaluates **13 signals** per round — 11 add to the stuck score, two (12, 13) only queue a one-time harness hint:

   | # | Signal | Weight | Detection |
   | - | ------ | ------ | --------- |
   | 1 | `content_repeat` | 0.5 | Exact assistant content seen in last 5 rounds |
   | 2 | `tool_cycle` | 0.4 | Same sorted set of (name,args-hash) seen in last 10 rounds **with no workspace mutation in between** (a verbatim rerun after a file edit or repl call is legitimate iteration and does not count) |
   | 3 | `error_loop` | 0.4 | Same (name, args-hash) that previously failed |
   | 4 | `noop_loop` | 0.2 | No tools + content matches meta-commentary heuristic (`_is_meta_commentary`, `agent.py:511`) |
   | 5 | `hallucinated_tool` | 0.3 | Tool name not in registry |
   | 6 | `failure_drift` | 0.3 | Unrelated tool calls for ≥3 rounds after an unresolved failure |
   | 7 | `file_edit_loop` | 0.4 | Same (tool, file_path) failed ≥3 times with different args (bypasses Signal 3) |
   | 8 | `empty_result_streak` | 0.3 | ≥3 consecutive web/search results matching the low-info pattern (no results / 404 / SSRF block) |
   | 9 | `bot_wall_streak` | 0.3 | ≥3 of the last `browse_web`/`http_get` bodies under 800 bytes — a bot wall, not a page |
   | 10 | `same_domain_repetition` | 0.2 | Same hostname hit more than 5 times in one turn |
   | 11 | `tool_failure_loop` | 0.4 | Same non-file tool failing ≥3 times with varied args (Signal 7 generalised — e.g. `call_model` 404-ing on guessed model ids) |
   | 12 | `rlm_hint` | — | Windowed re-reads/greps of the same big file; queues one `rlm_process` pointer instead of a score bump |
   | 13 | `hypothesis_grind_hint` | — | ≥8 consecutive repl/bash results that each falsified a candidate fit; queues one "change the hypothesis class" pointer |

   `repeat_count` rises by one on every round whose score is above 0.3 and decays otherwise. Below three repeats, a round over the threshold only gets a "you are repeating tool calls" system nudge. At three (`_handle_stuck_signals`, `agent.py:2280`): prefers the **ask-user help path** when `ask_user` is available — capped at a few consecutive nudges, since an agent that ignores the hint would otherwise spin forever — otherwise breaks with `termination_reason="round_ceiling"`.
6. **Execute tools** via executor (safety gate below), append results, check cancel, check `waiting_for_input`, loop back

### 2.2 Scout agent (`core/scout/runner.py`)

- **Model** — the Background role, `settings.background_model` (fast, cheap; empty ⇒ `llm_model`), **fresh context** (no main convo history — session brief only). When scout exhausts its retries it falls through to a deterministic stub report; it runs inside `router.no_backup()` and never calls the Backup role
- **Tools** — read-only discovery, 6 tools: `search_memory`, `search_sessions`, `search_skills`, `search_tools`, `read_skill_instructions`, `submit_report` (`core/scout/runner.py`)
- **Budget** — `settings.scout_max_rounds` LLM rounds (default 1, clamped to `SCOUT_MAX_ROUNDS_CAP` = 6 by `_scout_max_rounds()`). The last round offers only `submit_report`, so at 1 round scout answers from the preloaded baseline with no search tools; above 1 the prompt states the budget and asks for `submit_report` by the second-to-last round
- **Output** — `ScoutReport` with `recommended_tools`, `recommended_skills` (0-3), `approach_guidance`, `deliverables_plan`, optional `recommended_model`. SOUL.md/RULES.md/SESSIONS.md are NOT part of the report: the context compiler injects those files whole into the fixed prefix of every system prompt (`_build_agent_directives_block`) — scout reads them to shape its plan but never retypes them
- **Caching** — report cached on `session.last_scout_report`; retries (a failing worker check) re-run scout with the retry directive (`retry_lessons`) prepended

### 2.3 Tool routing (`core/tools/registry.py`, `core/extensions/`)

- ~35 **builtin tools** always registered (`file_read`, `file_write`, `bash`, `ask_user`, etc.); `call_model` is a model_mgmt extension, and `spawn_worker` / `get_worker_result` are orchestration extensions
- **Extensions** — the modules listed in `BUNDLED_EXTENSIONS` (`core/extensions/__init__.py`): `web`, `orchestration`, `evaluation`, `scheduling`, `packages`, `model_mgmt`, `session_tools` always register; `rlm` and `mcp` register conditionally on their own settings (`rlm_enabled`, `mcp_enabled`). Full inventory and gating: [extensions.md](extensions.md)
- With `scout_first_turn_only` (default) the agent's schema is the fixed `NATIVE_TOOLS` set (`core/tools/native.py`, `frozen_surface()`), the same on every call so the prompt prefix stays cached; a job or worker kind's allow-list replaces it. Other tools run through `use_tool`, which the call gate unwraps before any check (`_ToolCallGate.admit`), and `lookup` returns their schemas
- With the flag off: scout-picked tools plus a monotonically-growing allowlist (`_resolve_tool_surface()`), and `discover_tools()` can expand `active_tools` mid-turn

### 2.4 Safety gate (`core/tools/executor.py:322-400`)

Each `ToolDef` carries `safety_level ∈ {safe, caution, dangerous}`. Dangerous tools require `ask_user` confirmation **unless** `auto_approve_dangerous=true`, or the session is unattended — a cron session, or a worker spawned from one (`_is_unattended_session()`, `executor.py:227`; no user is present to answer the prompt). **Workers hit the exact same check — no privilege escalation.** Workers also have an additional gate: tools listing `"worker"` in `denied_session_types` (e.g. `spawn_worker` itself) are blocked for worker sessions (`executor.py:319-320`).

### 2.5 Turn close + post-hooks (`core/turn_close.py`, `sessions/hooks.py`)

After the agent loop exits, `Manager._run_post_hooks()` runs — gated on `state == FINALIZING` — and delegates to `run_post_task_hooks()` (`sessions/hooks.py`):

1. **Auto-title** first exchange
2. Clean up stale questions answered outside the modal
3. **Distillation** scheduled, never awaited (it also writes `lesson` entries for evidenced tool failures)
4. **Worker checks** for worker sessions (named deliverables, stated size budget)
5. **Turn close** — one post-mortem, no model call, verdict `∈ {pass, retry, escalate, unchecked}` from worker checks and `termination_reason`; skipped for suspended (`AWAITING_USER`, `AWAITING_WORKERS`) and cancelled turns; the resuming turn records the task
6. **Check retry** — a failing worker check sets `session.turn.retry_requested`; the caller runs another agent loop (capped by `check_max_retries`, or `check_max_retries_worker` for workers)
   When a user message is already queued the hooks run with `superseded=True`: steps 1, 2 and 6 are skipped (a dropped retry leaves a notice), steps 3-5 still run, so the turn is recorded and the queued message starts without waiting on a model call.
7. Back in `_finalize_turn`: restore model override if `switch_model` was called mid-turn (`manager.py:1655-1695`) — done AFTER all retries so retries run on the switched model, then transition FINALIZING→IDLE_READY and emit `turn.complete` (`manager.py:1722-1739`). `post_hooks_complete` is not set explicitly — it reads true the instant the state is IDLE_READY (§0.5).

### 2.6 Compaction (nod)

Compaction is the context-budget management layer. Full details live in `core/context/compaction.py` and `core/context/compiler.py`; the essentials relevant to the turn loop:

- **Three triggers**, run through a `_CompactionController` (`agent.py:1011`) and all surfacing inside `run_agent`'s per-round loop:
  - **Proactive** (`agent.py:1423-1424`) — `payload.needs_compaction` (utilization exceeds `settings.compaction_threshold`, default 0.75); single-shot per turn, the critical path owns any further attempts
  - **Critical** (`agent.py:1387-1411`) — utilization exceeds `settings.context_critical_threshold` (default 0.85); last-resort compaction before breaking the turn as `compaction_failed`
  - **API overflow** (`agent.py:1477-1488`, gated by `_CompactionController.can_help_with_overflow`, `agent.py:1053`) — the provider rejected the request as too long; retries the same `tool_round` after a forced compaction, once per turn — a second overflow after that is treated as a fatal stream error
- **Non-destructive** — stored messages are never mutated. Three-phase view:
  1. `apply_view_pruning()` — stubs oversized tool results **in a new list**. Budget-gated: it engages only when history chars exceed `view_prune_pressure` (0.5) of the char-equivalent budget, keeps the last `view_prune_keep_recent` (30) messages intact, and only stubs results larger than `view_prune_min_chars` (2000). Emits `context.view_pruned {stubbed}`
  2. `exclude_orphans()` (`compaction.py:105`) — filters tool messages whose `tool_call_id` has no matching assistant call, view only
  3. `compact_with_llm()` (`compaction.py:304`) — **appends** a new `role="compaction"` marker message containing the summary; originals stay in the DB
- **Boundary** — token count accumulates newest-to-oldest until exceeding the clamped keep-tokens value (see below); everything **before** that boundary is summarized. Recent turns are preserved in full. The active turn's root user message is never folded, even if that means keeping one turn more than the budget strictly allows (`_active_turn_root_index()`, `compaction.py:252-269`).
- **Metadata column** — `messages.metadata` (v5+), JSON blob including `compacted_up_to` written by `db.add_compaction()` (`db/models.py:1836`).
- **Compilation** — on each turn `compile_context()` (`compiler.py:1155`) reads the most recent compaction marker and assembles the view by **filtering** summarized history in favor of the marker — it does not delete anything.
- **Keep-tokens clamp** — the configured `compaction_keep_tokens` (51k) is clamped to a fraction of the session's *actual* history/context budget (`_resolve_keep_tokens()`, `compaction.py:242-249`), floored at 2000 tokens — an unclamped 51k would exceed the entire history on a small-context model and fold the whole live conversation into a summary.
- **Failure** — if compaction itself errors (e.g. the `background_model` call fails), the agent loop sets `termination_reason="compaction_failed"` and breaks. Downstream hooks classify the turn as INCOMPLETE.

### 2.7 LLM routing (nod)

The LLM layer is abstracted by `ProviderRouter` (`core/llm/router.py`) sitting behind `core/llm/client.py`. Essentials:

- **Providers** — three: `OllamaProvider` (local, always available, `settings.llm_base_url`), `OpenRouterProvider` (remote, opt-in, requires `OPENROUTER_API_KEY`) and `OpenAIProvider` (native OpenAI-compatible, `settings.openai_base_url`, key via `OPENAI_API_KEY`). Held in the name-keyed `self._providers` map (`router.py:110-114`); selection is model-driven via `router.registry.resolve_provider(model)` (`router.py:190-193`), which returns `"ollama" | "openrouter" | "openai"`. `get_provider()` falls back to Ollama when the resolved remote provider is unavailable (`router.py:150-172`).
- **Per-provider semaphores** (`router.py:96-107`, `self._semaphores` at `:115-119`) — independent `SessionAwareLLMScheduler` instances, each constructed with `session_timeout = settings.llm_session_timeout` (default `0`, unlimited; a positive value caps each turn):
  - Ollama capacity = `settings.llm_max_concurrent` (default 1)
  - OpenRouter capacity = `settings.openrouter_max_concurrent` (default 4)
  - OpenAI capacity = `settings.openai_max_concurrent` (default 4)
  - The `semaphore_stats` property (`router.py:178-188`) sums `available`/`waiting`/`capacity` across all three and nests per-provider stats under the provider name; this is what `spawn_worker`'s saturation check consults
- **Role slots** — three chat-model roles since the 2026-08 consolidation (`config.py:61-75`). `scout_model`, `reflect_model`, `critical_model`, `rlm_root_model` and `rlm_sub_model` no longer exist:

  | Setting | Role | Consumers |
  |---|---|---|
  | `llm_model` | **Primary** (required) | agent turns; every quality-critical call — compaction summaries; RLM root |
  | `background_model` | **Background** (empty ⇒ Primary) | scout, auto-title, distill/ingest, snooze activities, dream, RLM sub-calls |
  | `fallback_model` | **Backup** (empty ⇒ no backup) | used when a Primary *or* Background call fails and `settings.auto_backup_failover` is on (default off): stream failover, provider failover, one-shot retry. Every one of those paths asks `router.auto_backup_enabled()` first |

  `embedding_model` is not a chat role — it names a local Ollama embedding model and setting it is what switches memory search from lexical to hybrid.
- **Per-session override** — `session.model_override` is read at turn start; registry resolves bare names to provider-qualified IDs. Enables workers (or `switch_model`) to swap models without touching global config. Paired with `context_budget_override` so concurrent sessions on different-sized models don't clobber each other. Per-request overrides (`switch_model`, `spawn_worker(model=)`, worker specs) are the task-scoped axis and are orthogonal to the three role slots.
- **Typed failover** — `FailoverReason` enum (`core/llm/errors.py:8-18`): `RATE_LIMIT`, `OVERLOADED`, `TIMEOUT`, `CONTEXT_OVERFLOW`, `AUTH`, `MODEL_NOT_FOUND`, `FORMAT_ERROR`, `UNKNOWN`. Classification via `classify_http_error()` (`errors.py:78-102`): 429/402 → `RATE_LIMIT`, 502/503 → `OVERLOADED`, 408 → `TIMEOUT`, 400 + context-keyword → `CONTEXT_OVERFLOW`.
- **Behavior by reason**:
  - `RATE_LIMIT` / `OVERLOADED` on a remote provider → with `auto_backup_failover` on, automatic fallback to `settings.fallback_model`, via `_fallback_chat()` / `_fallback_stream()` (`router.py:312-376`). Eligibility is `_fallback_eligible()` (`router.py:122-124`): any provider that is not already Ollama. Fallback **sanitizes messages** first: strips vision blocks, converts tool→user messages (`router.py:25-81`) since Ollama may not support them
  - `CONTEXT_OVERFLOW` → no fallback; surfaces to agent loop which runs compaction-retry (see §2.6)
  - `TIMEOUT` / `AUTH` / `MODEL_NOT_FOUND` / `FORMAT_ERROR` / `UNKNOWN` → no fallback; surfaces as hard error → `termination_reason="error"`
- **Same-provider Backup failover** (only with `auto_backup_failover` on) — `stream_with_failover()` (`core/llm/stream_ladder.py:164`, shared by the tool loop and the final-answer call) switches to `settings.fallback_model` once its retry budget is spent and emits `stream.fallback` (`stream_ladder.py:361`). The only requirement is that the backup differs from the model currently in flight — **a different model on the same provider counts**, so an Ollama-primary/Ollama-backup configuration has real failover. The switch re-runs `attach_cache_breakpoints()` for the new model so stale Anthropic cache parts are flattened when the backup is not `anthropic/*`.
- **One-shot Backup retry** (only with `auto_backup_failover` on) — `chat_with_backup()` (`core/llm/client.py:154-169`) wraps the non-streaming call sites that use it (compaction, titles, space suggestions): try `model`, and on any exception retry exactly once on `settings.fallback_model` when it is set and different. Because it goes back through `client.chat()`, the backup is routed by the registry — it can land on a different provider or the same one.

### 2.8 Events / SSE (`core/events.py`, `sessions/state.py:153-173`)

Single SSE stream (`GET /api/sessions/{id}/events`) fed by:

- `session.emit_event()` — per-session
- `JobEventBus.emit()` (`events.py:26-42`) — global

Every event carries `_seq` for gap detection, `timestamp`, `session_id`. Types include:

- `scout.start`, `scout.done`
- `stream.token`, `stream.done`, `stream.error`
- `tool.start`, `tool.call`
- `context.compacting`
- `worker.started`, `worker.done`, `worker.failed`
- `session.queued`, `session.queue_full`
- `turn.complete` — fires AFTER post-hooks, signals `post_hooks_complete=True`
- `dialog.answered` — on user answer to `ask_user` (`questions.py:73`)
- `system` — catch-all for reaper notices etc.

---

## 3. Sub-Agent Workers

### 3.1 What a worker is

A **child session** spawned by a parent. Properties:

- Fresh message history (nothing shared with parent convo)
- Its own `session.model_override` (can differ from parent's model)
- Runs concurrently with siblings, bounded by `settings.max_concurrent_workers`
- Results surfaced through a stable API (`get_worker_result`, `get_worker_transcript`)
- **Cannot spawn sub-workers** (flat hierarchy, enforced in executor)

### 3.2 Spawn flow (`core/extensions/orchestration/__init__.py:57`)

1. **Resolve `kind=`** first, before any session exists (`:84-96`) — an unknown kind name fails with the valid names listed, so the model can self-correct in the same round
2. **State precondition** — spawning is only legal while the parent is `PROCESSING` (`:101-115`); any other state means the spawn is racing the parent's own lifecycle
3. **LLM-slot saturation check** (`:117-131`) — count parent's active workers vs. `_get_semaphore_stats()["capacity"]`; if already saturated, return a warning string *before* creating a session ("additional workers will queue and likely timeout")
4. **Validate `model`** (if specified) — resolve + check provider routing before creating anything (`:133-156`). A bare name routed to Ollama is rejected if Ollama doesn't have the model (avoids a non-obvious wrong-backend hit)
5. **Acquire `_spawn_lock`** (threading.Lock at `:26`) — **TOCTOU guard**: count active workers under the lock and call `create_session` inside the same critical section so concurrent `spawn_worker` calls cannot both pass the `max_concurrent_workers` check (`:161-179`). The worker inherits the parent's `space_id` here, so it shares that space's directives, memory routing, workspace home and kernel.
6. **Build worker system prompt** (`:181-248`) — task description, kind charter block if any, auto-summary filename convention `.worker_{id[:12]}_summary.md`, model announcement if override, attachment hint (see §3.3); kind + pinned model persisted to the DB row (migration v31) so a rehydrated worker keeps its identity
7. **Schedule start** (`:345`) — `asyncio.run_coroutine_threadsafe(manager.prompt(worker_id, task))` and append worker_id to parent's list via `loop.call_soon_threadsafe()` so `worker_ids` is only mutated on the event-loop thread. There is no explicit "not done yet" flag to set: `post_hooks_complete` is derived from `state == IDLE_READY` (§0.5), and a freshly-created worker really is `IDLE_READY` — `check_workers`/`await_workers` instead distinguish "never ran" from "ran and settled" by whether any `session_state_log` row exists for the worker yet.
8. **Emit `worker.started`** (`:352`) to parent

### 3.3 Attachment visibility (`orchestration:205-239`)

Workers share the parent's workspace directory, so attachment **bytes** are always reachable via `file_read` / `bash`. But **auto-inlined vision blocks** only happen when the worker's own model is vision-capable. Spawn logic parses the last user message in the parent for `[attached: filename]` markers and injects a hint into the worker's system prompt:

- If the worker has a `model` override → hint says "images inlined if your model supports vision; otherwise use `file_read` or `call_model(image_path=...)`"
- If the worker inherits the default → hint says "default model may not support vision; re-spawn with `model=<vision-capable>` to inline, or use `file_read`/`call_model`"

This is the only mechanism by which the worker becomes aware of attachments — parent's conversation history is not shared.

### 3.4 Full worker-management tool catalog

All orchestration tools are registered with `denied_session_types={"worker"}` (`:1580`) so a worker cannot call any of them — hierarchy stays flat.

| Tool | File | Purpose |
| ---- | ---- | ------- |
| `spawn_worker` | `:57` | Create a new worker session. Returns worker ID. `kind=` selects a typed worker bundle — role preamble, an exclusive tool allowlist, a default model, verification criteria (built-ins: `research`, `code`, `explore`, `debug`, `transform`; custom via `data/worker_kinds/<name>.json`) — an explicit `model=` overrides the kind's default. `auto_resume_parent=True` registers the worker on the parent's watch-set (same contract `resume_worker` uses). The pinned model and kind persist to `sessions.model_override` / `sessions.worker_kind` (migration v31) so they survive a reap or restart. Safety: `caution`. |
| `check_workers` | `:370` | Status of all workers. A worker is "done" only when `state == IDLE_READY` and the turn actually started. Annotates `"finalizing (reflect/post-hooks)"` when the state is `FINALIZING`, `"waiting on user answer"` when `AWAITING_USER`, and similarly for `PAUSED`. Triggers cross-pollination (§3.6) if some workers are done and others still running. |
| `await_workers` | `:711` | Block up to 30 min (hardcoded `max_wait=1800`, `:879`). Polls every 3 s via `asyncio.run_coroutine_threadsafe(asyncio.sleep(3), loop)` — never blocks the event loop. Snapshots `worker_ids` per iteration to avoid a `RuntimeError` if the loop appends while iterating. Returns early if any worker is stalled past `stale_threshold` (default 120 s, `:712`). |
| `get_worker_result` | `:502` | Final summary with quality-gate header (see §1.5). Lookup order: the run record's report path (`sessions.worker_run`, migration v37) → discovery of `.worker_<id>_summary.md` under the worker's space home and the shared workspace → the shared `summary.md`, but only when `report.legacy_claim` ties it to this worker, and then labelled → last assistant message. Max 3000 chars read; a clipped preview names the artifact's absolute path so `file_read` gets the rest. The header is built by `worker_trust` from records only — how the turn ended, the grade recorded ABOVE this run's message boundary, and whether the artifact still matches the bytes that grade read; an older run's verdict is reported as history, never applied. A file is returned unwrapped only when the run record says this harness stamped those exact bytes (`report.is_our_stamp`) — a `#` heading in the body proves nothing, since a worker can type one. `research`/`explore`-kind workers also get a deterministic `# KIND GATE` warning line when the summary names zero sources / zero file citations. |
| `get_worker_transcript` | `:640` | Message stream, one id-addressed line per message: `[#<msg id> role] content`, budgeted to `max_chars` (default 30k). `select='tail'` reads from the END (where a worker's deliverable is), `after_id`/`before_id` page, `message_id` returns one row unclipped — which is what a `[... clipped ...]` pointer names. Role-aware formatting for `assistant:tool_calls` (name **and** arguments), `tool`, `reflect` (parses verdict), `scout` (parses approach), `system`, `user`. |
| `message_worker` | `:1045` | Follow-up message into a worker. An idle-like worker goes through `manager.prompt()` and starts a new turn; a mid-turn worker goes through `manager.steer()` and gets an injected row. Steering is where "fire-and-forget" stops being free: on the loop the tool cannot await its own steer (the worker's session lock), so it detaches the coroutine and returns **"NOT yet delivered"** — the detached task then emits `worker.steered` / `worker.steer_rejected` on the caller's stream and writes a one-line `system` note into the caller's transcript, which is what the agent itself sees next round. Off the loop it waits `STEER_DELIVERY_TIMEOUT` (10 s) and, on timeout, **cancels the future before returning**, so the abandoned delivery cannot land after the agent has been told it did not; a retry is then safe. Safety: `caution`. |
| `cancel_worker` | `:1097` | Calls `session.task.cancel()` which raises `CancelledError` in the worker's `_run_agent_safe`. Worker's post-hooks are **skipped entirely** (`_finalize_turn`'s cancelled branch, `manager.py:1456-1528`) — no reflect, no auto-stamp, `termination_reason="cancelled"`. Safety: `caution`. |
| `pause_worker` | `:1118` | Calls `session.pause_event.clear()`. Agent loop awaits the event at its pre-round gate (`_pre_round_gate`, `agent.py:1834`), so the worker pauses **at the next tool-round boundary**, not mid-tool. |
| `resume_worker` | `:1182` | One tool, three cases — "bring the worker back to life": PAUSED/PAUSE_REQUESTED → release the pause (original behavior); a mid-turn state → no-op, reports the live state; a terminal state (cancelled, errored, round-capped, reaped from memory, or lost to a server restart) → **revive**: rehydrate the session from the DB (history, the persisted kind allowlist and pinned model from migration v31's columns), fall back to the default model with a visible note if the pinned one no longer resolves, open the next run in `sessions.worker_run` — which retires (versions, never deletes) the previous run's report so an old `# CANCELLED` header can't shadow the new result — re-attach to the parent, and start a continuation turn carrying an optional `note`. `auto_resume_parent=True` mirrors `spawn_worker`'s watch-set registration. Emits `worker.resumed`. `POST /api/sessions/{id}/workers/{wid}/resume` (optional `{"note"}` body) drives this over HTTP and checks parentage against the DB row. Non-worker sessions only ever get the pause-release path. |

### 3.5 Why `post_hooks_complete` matters here

`state == IDLE` alone lies during the post-hooks window (worker checks and turn close may still be running and may trigger a retry that sends the session back to SCOUTING → PROCESSING → IDLE). If `check_workers()` treated plain IDLE as "done", parents would race against reflect and read half-verified output. The gate makes the API honest: "done" means **every** retry ran and reflect committed a verdict row. Both `check_workers` (`:370`, gate around `:406-427`) and `await_workers` (`:711`) enforce this.

### 3.6 Cross-pollination — sharing findings between live siblings

`cross_pollinate()` (`orchestration:1403`) is a LogAct-inspired supervisor pattern: when one worker finishes, inject its finding into the conversation history of any still-running siblings, so they don't redo the same discovery.

**Triggered naturally** from `check_workers()` (`:465`) when there's a mix of done + running workers — **not on a polling timer**.

Mechanics:
- Classifies workers as `completed` (idle + has output) vs `running` (scouting/processing)
- **Quality gate** (`:1469-1471`): only cross-pollinates from workers whose worker verdict is `pass`. Escalated / retry / unverdicted workers are **skipped** — historical bug: a preamble-only worker's output got broadcast and poisoned siblings with empty context
- **Dedup** via `session_messages` table (`:1447-1458`): `(sender_id, recipient_id, message_type="cross_pollinate")` uniquely identifies a delivery; repeated calls don't re-send
- **Delivery** (`:1483-1498`): injects a `system` message into the running worker's session via `db.add_message(rwid, "system", ...)`, formatted as `[Sibling worker finding — "{title}"] {summary[:300]} ...`. On the worker's next context compile, the finding appears as part of its conversation.

### 3.7 Worker cancel / pause semantics (important for consumers)

- **Cancel** is terminal and bypasses the quality gate. No turn close runs (`_finalize_turn`'s cancelled branch skips post-hooks entirely, `manager.py:1456-1528`), no auto-stamp header is written (the auto-stamp *would* write `# CANCELLED` if invoked — but cancel skips the whole post-hooks phase, so the file simply doesn't exist unless the worker wrote one itself). `get_worker_result` falls through to its "no reflect row" branch and stamps `# CANCELLED (worker stopped before reflect ran)` at read time (`orchestration:502`).
- **Pause / resume** is non-destructive: worker sits at the pre-round gate awaiting `pause_event`. Any tools already in flight complete; no new round begins. `check_workers` will report the worker as `processing` with growing `idle_seconds` — **pause does not change state**. If left paused past stall thresholds, `await_workers` will flag it as stalled.

### 3.8 Session deletion cascades

`manager.delete_session()` (`manager.py:844`) splits into a loop-affine phase 1 (`_delete_session_phase1`, `manager.py:861-874`: cancel the turn, recurse into `worker_ids`, pop each session from the in-memory dict) and a blocking phase 2 (`_delete_session_phase2`, `manager.py:876-900`: stop the background jobs of the session and every descendant (archive leaves jobs running), delete the auto-summary file, purge the LLM scheduler budget, purge RLM artifacts, purge kernel state, delete the DB row) — `delete_session_async` runs phase 2 off the event loop. Deletion is not a state. (The pre-v2 enum carried a `DELETED` value that no code path ever set; it was deleted with the rest of that enum.)

### 3.9 Same safety gate, no privilege escalation

`executor.py:322-400` runs for both parent and worker sessions; dangerous tools without `auto_approve_dangerous` (or the unattended-session exemption, §2.4) are refused regardless of `session_type`. Workers **cannot** bypass the gate by virtue of being "internal." Additionally, workers hit the `denied_session_types` gate (`executor.py:319-320`) which blocks all orchestration tools so the hierarchy stays flat.

---

## 4. Loop Inside a Worker

### 4.1 Same loop as a main session

A worker runs the **identical** pipeline as a user-facing session: `_run_agent_safe()` → scout → agent loop → post-hooks (worker checks, turn close). It is not a simplified path. Differences:

- Worker retries use `check_max_retries_worker` — checked inline in `_finalize_turn`, `manager.py:1561`
- Worker's post-hooks include `_finalize_worker` — stamps summary file if worker didn't write its own
- Worker typically has no queued user messages (it gets one prompt and completes)
- Worker's system prompt includes task description + summary-file convention (`orchestration:103-145`)

### 4.2 Sub-worker recursion is blocked (`executor.py:319-320`)

```python
if session_type and session_type in tool.denied_session_types:
    return _refusal(name, f"Error: Tool '{name}' cannot be used in {session_type} sessions.")
```

Tools with `"worker"` in `denied_session_types`: every orchestration tool (`spawn_worker`, `await_workers`, `check_workers`, `get_worker_result`, `get_worker_transcript`, …). This enforces a flat hierarchy — parent → workers, no deeper nesting.

### 4.3 What a worker can use

- All core tools (`file_read`, `file_write`, `bash`, `call_model`, `ask_user`, …) — including `ask_user`: the question is posted to the global question registry and routed to **whichever user is watching the parent's UI**. From the worker's perspective the mechanism is identical to a main session — turn terminates with `waiting_for_input=True`, user's answer arrives as a new `manager.prompt()` into the worker.
- All enabled extension tools (browser, vcs)
- Skills (scout names the top one; the worker loads it with `load_skill`)
- Shared workspace (reads/writes visible to parent), but its deliverable is isolated in `.worker_{id[:12]}_summary.md`

### 4.4 Result handoff

Parent reads results via `get_worker_result()` which already encodes the worker verdict in a header (`# Worker result (...)`, formerly `# AUTO-STAMPED`; `# UNVERIFIED`, `# ESCALATED`, `# INCOMPLETE`, `# CANCELLED`, `# ERROR`, or no header for a worker-written summary). Parent can branch on trustworthiness — use-as-is / inspect transcript (`get_worker_transcript`) / resume (`resume_worker`) / spawn fresh (`spawn_worker`) / escalate to user — without re-running its own quality check.

### 4.5 Cross-turn state

Workers are typically single-turn (spawn → complete). But nothing stops a parent from calling `message_worker()` to send a follow-up prompt after a worker finishes — this re-enters `manager.prompt()` on the worker, which kicks off another full `_run_agent_safe` cycle (scout → loop → reflect → post-hooks). Cross-pollination messages are injected the same way, but as `system` role so the worker doesn't treat them as a new user turn.

---

## 5. Summary Table

| Area                   | Primary files                                    | Key mechanism                                                                  |
| ---------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------ |
| Session lifecycle      | `sessions/state_v2.py`, `sessions/manager.py`    | 10-state machine + asyncio.Lock + `pending_messages` deque (see §0)            |
| Session data           | `sessions/state.py`                              | `AgentSession`: event plumbing, cooperative-cancel bool, pause event, retry counters; state itself lives in `_state_v2` |
| Agent loop             | `core/agent.py:1133-1798`                        | compile_context → stream → dedup/stuck → execute → cancel/ask_user checks      |
| Stuck detection        | `core/agent.py:113-405`                          | Thirteen signals (11 scored, 2 hint-only); score > 0.3 for 3 rounds triggers help/break |
| Compaction             | `core/context/compaction.py`, `core/context/compiler.py` | Non-destructive 3-phase view: prune → orphan-filter → `role="compaction"` summary marker; metadata in `messages.metadata` (v5+) |
| LLM router             | `core/llm/router.py`, `core/llm/client.py`       | Ollama + OpenRouter + OpenAI-compatible; per-provider semaphores; typed `FailoverError`; remote rate-limit → Ollama fallback; CONTEXT_OVERFLOW → compaction-retry |
| Scout                  | `core/scout/runner.py`                           | Fresh-context fast model, 6-round budget, emits `ScoutReport` + `deliverables_plan` |
| Tool registry          | `core/tools/registry.py`, `core/extensions/`     | fixed `NATIVE_TOOLS` list per session; the rest via `lookup` / `use_tool`      |
| Safety gate            | `core/tools/executor.py:322-400`                 | `safety_level` check; workers not exempt (unattended cron/worker sessions skip it); `denied_session_types` gates flat hierarchy |
| Turn close             | `core/turn_close.py`, `sessions/hooks.py`        | verdict ∈ {pass, retry, escalate, unchecked} from worker checks/termination; no model call |
| Check retry loop       | `sessions/manager.py`, `sessions/hooks.py`       | re-enters SCOUTING→PROCESSING→FINALIZING within one user turn while a worker check fails, up to `check_max_retries[_worker]` |
| ask_user               | `core/tools/builtin/dialog_tools.py`, `api/routers/questions.py` | Transitions to `AWAITING_USER`, terminates turn; answer = new prompt           |
| Snooze                 | `core/snooze.py`                                 | Process-global; cancelled by user msg; gates on every session being IDLE       |
| Reaper                 | `sessions/manager.py` `reap_idle_sessions`       | Per-state timeouts (§0.7); unsticks stuck PROCESSING, reaps idle SCOUTING      |
| Workers — spawn        | `orchestration:57`                               | `_spawn_lock` atomic slot; LLM-slot warning; typed `kind=` bundle; attachment-visibility hint |
| Workers — lifecycle    | `orchestration:370-1402`                         | `check_workers`, `await_workers`, `get_worker_result`, `get_worker_transcript`, `message_worker`, `cancel_worker`, `pause_worker`, `resume_worker` (release-or-revive) |
| Cross-pollination      | `orchestration:1403`                             | verdict=pass findings from completed workers injected as `system` msg into running siblings; dedup via `session_messages` table |
| Events                 | `core/events.py`, `sessions/state.py:153-173`    | Single SSE stream with `_seq` gap detection                                    |
| Deletion               | `sessions/manager.py:844-900`                    | `delete_session` cancels task, cascades workers, removes summary files + artifacts |

---

## Appendix: Reading this doc against the code

Every claim above cites the file and line range it was drawn from. When these drift out of date, the reliable sources of truth are, in order:

1. `sessions/state_v2.py` — the state enum, the transition graph, and the one mutator
2. `sessions/state.py` — the `AgentSession` fields and the lock/event plumbing
3. `sessions/manager.py` — the turn driver, including the retry loop and post-hooks gating
4. `core/agent.py` — the tool-round loop, cancel/ask_user/pause interactions
5. `core/extensions/orchestration/__init__.py` — worker spawn, check, await, get_worker_result

If you find a mismatch between this doc and the code, the code wins — please update this doc in the same change.
