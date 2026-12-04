# How Pernix Works

A guided tour of what happens between "you send a message" and "the agent answers." Read this in order — it goes from the bird's-eye view down to the implementation details. If you want the formal state-machine specification with file:line citations, that lives in [internals/state-machine.md](internals/state-machine.md); this document is the conceptual companion.

---

## Bird's-Eye View

When you send a message to Pernix, it goes through five distinct phases:

```
  ┌──────────┐   ┌──────────┐   ┌─────────────┐   ┌──────────┐   ┌──────────┐
  │ Session  │──▶│  Scout   │──▶│ Agent Loop  │──▶│ Reflect  │──▶│Post-hooks│
  │ accepts  │   │ (plan)   │   │ (act)       │   │ (verify) │   │(cleanup) │
  └──────────┘   └──────────┘   └─────────────┘   └──────────┘   └──────────┘
                       ↓               ↓                ↓
                  fast model    main model        background
                  fresh ctx     full context      model
```

1. **Session** — your message is queued onto a session (a persistent conversation thread)
2. **Scout** — a fast planning agent reads the first request, finds memory and the right skill, drafts an approach (once per session by default)
3. **Agent Loop** — the main model executes the plan, calling tools and streaming responses
4. **Reflect** — a verification pass checks whether the user's intent was actually fulfilled
5. **Post-hooks** — auto-titling, memory distillation, worker cleanup happen in the background

The agent is also doing things you don't see: **compaction** trims old messages when context fills up, **workers** can run sub-agents in parallel on different models, and **Snooze** runs maintenance during idle time.

The rest of this document explains each piece.

---

## The Five Core Concepts

### 1. Sessions

A **session** is one persistent conversation thread. It has:

- A unique ID
- A list of messages (append-only — never mutated)
- A state (where it is in its lifecycle — see the state machine below)
- A queue of pending messages (if you send another while one is processing)
- Optional per-session overrides (model, context budget)

Sessions live in `data/sessions.db` (SQLite). They survive restarts. You can have many sessions open at once and switch between them in the UI.

> **Why sessions instead of one big chat?** Most agentic work fits naturally into discrete projects: "write this report," "analyze these logs," "build this feature." Each session has its own memory recall scope, its own workers, and its own state. You don't accumulate cross-task contamination.

For work you keep coming back to, sessions can belong to a **space** — a named, colored group of long-lived sessions that shares its own directives (SOUL/RULES/SESSIONS overrides), a memory namespace, a workspace home, and one REPL kernel across every member session, and that never rolls off the sidebar's recency window. See `core/spaces.py` and [guides/spaces.md](guides/spaces.md).

### 2. Scout — the planner

Before the main agent handles a session's first real message, a **scout** runs. By default it runs once per session (`scout_first_turn_only = true`): later turns get a fast memory search with no model call. Scout runs on the Background role (`background_model` — a smaller, faster model) in a fresh context window. Its job is to plan.

What scout does:

- Reads the user's new message
- Gets a preloaded baseline: memory search results, relevant tools and skills, cross-session findings, workspace state and available models
- Decides which skill the agent should load, which tools outside the agent's fixed list it may need, and what the high-level approach should be
- Submits a `ScoutReport` — the structured plan handed off to the main agent

Why this matters:

- The main agent gets a fixed list of everyday tools that stays the same for the whole session (`core/tools/native.py`). The model server renders tools at the very start of the prompt, so a list that changed between calls made the whole prompt uncached. Any other tool, skill or memory is one `lookup` away, and `use_tool` runs a tool outside the list.
- Scout has a fresh context, so its judgment isn't biased by long conversation history.
- If you have 30 skills installed, scout names the one to load, rather than the agent paying for all of them. The agent loads it with `load_skill`, so the full text stays in the conversation for later turns.
- Scout's text goes after the turn's message, not in the system prompt, so a long chat keeps reusing its cached history.

By default scout gets **one round** (`scout_max_rounds = 1`): everything it needs is preloaded and it is offered only `submit_report`, because the turn waits on it — on the reference box a one-round scout ran at a p50 of about 9 s, against about 30 s when it was allowed six rounds of searching. Raise `scout_max_rounds` (up to 6) and scout becomes a multi-round LLM agent again: it can call its own read-only tools (`search_memory`, `search_skills`, `read_skill_instructions`, `search_post_mortems`, …) and a self-check can send its report back for revision before it submits. Either way, if scout produces nothing usable the turn runs on a deterministic fallback report, and the `scout.done` event records why (`fallback_reason`: `bypass` or `degraded`). It's defined in `core/scout/runner.py`.

The tool list scout curates isn't limited to Pernix's own extensions: Pernix ships a native **MCP** (Model Context Protocol) client, on by default (`mcp_enabled=true`) but inert with zero servers configured — connect one under Settings → Integrations → MCP Servers and its tools register as ordinary entries (`mcp_<server>_<tool>`) that scout picks from and the safety gate governs exactly like a builtin. See `core/extensions/mcp/` and [mcp.md](mcp.md).

**Scout runs once per session by default** (`scout_first_turn_only = true`). A later turn gets a short memory search with no LLM. The tool list stays fixed for the session, because the served template puts tools ahead of the system text and any change makes the whole prompt cold. Tools outside that list are found with `lookup` and run with `use_tool`. Scout text and the goal block sit after the turn's user message, so the history stays reusable.

### 3. The Agent Loop — the worker

Once scout finishes, the **main agent** takes over. This is where the user-facing response comes from.

The loop:

1. Compile the request payload: system prompt + identity files (SOUL/RULES/SESSIONS) + memory recall results + scout report + conversation history + selected tool schemas
2. Stream a response from the LLM
3. If the response includes tool calls, execute them, append results to the conversation, and loop back to step 1
4. If the response is a final text answer (no tool calls), the loop exits
5. If the loop hits `max_tool_rounds` (default 50) while the turn is still healthy (tools were called, no error, not stuck), `round_cap_auto_continue` (default 1) grants a fresh round budget first; once continuations are spent, it terminates with a "round ceiling" reason. The ceiling is a backstop, not a budget — the real spend guards are the per-goal token/time budgets and the stuck detector

While running, the loop emits SSE events: every token, every tool call, every tool result. The UI uses these to show real-time progress.

The main agent is defined in `core/agent.py`.

### 4. Reflect — the quality gate

After the main agent loop ends, **Reflect** checks whether the user's intent was actually fulfilled. For normal interactive sessions the check is deferred (`reflect_deferred_normal`, default true): the session finalizes immediately and the grade runs observe-only in the background, `reflect_defer_idle_s` (default 300s) after the session reaches `IDLE_READY`; cron, worker, and canary sessions keep the in-turn gate. It's a separate LLM call that sees the **current attempt's transcript** with verbatim tool result bodies — sliced from the most recent `scout` role marker forward — alongside the user's original ask, scout's plan, and a tool-execution summary. Tool result bodies are kept verbatim up to 40,000 chars each (tighter only when the transcript would not fit the grading budget) so reflect can verify factual claims against what the tools actually returned, not against its own training-data priors.

By default (`reflect_llm_retry = false`) reflect runs as a **debrief** in every session type: it records the outcome, up to `reflect_max_lessons` lessons and user observations, and no verdict re-runs a turn. Gates, and one retry for a worker's missing named output file (`worker_deliverable_retry`), are the only automatic retries. The verdicts and retry flow below apply when `reflect_llm_retry` is on.

It produces a verdict — one of three values:

| Verdict | Meaning |
|---|---|
| `pass` | The agent fulfilled the request. Done. |
| `retry` | The agent missed the intent. Cron/worker/canary sessions try again with these lessons; a normal session's deferred grade is observe-only — no verdict re-runs the turn, a non-pass raises a notification only with `reflect_notify` on. |
| `escalate` | Cannot fix automatically — surface this to the user. |

On `retry` or `escalate`, Reflect also emits a structured **turn digest** alongside the verdict (scout plan summary, tool calls with verbatim `result_excerpt` per call, key findings, what was tried). The digest is persisted inside the post-mortem and carried forward to the *next* Scout invocation as `PRIOR ATTEMPT DIGEST` — so Scout-N+1 plans against real evidence from the previous attempt, not just a free-form summary. Reflect-N never sees attempt-(N-1)'s transcript directly; only the digest crosses the boundary. This is bounded by `reflect_max_retries` (default 2), so a single cron/worker/canary request can result in up to three Scout/Agent/Reflect cycles before giving up; a normal session gets one cycle plus a later observe-only grade.

Reflect also classifies the *cause* of any failure (scout / agent / skill / task / env). This data feeds into Snooze for offline analysis.

Reflect is defined in `core/reflect.py`. Disable it with `reflect_enabled = false` in settings.

### 5. Snooze — idle housekeeping

When no sessions are actively processing, **Snooze** runs background maintenance. Every ~10 minutes (`snooze_interval_ticks`), it checks whether to run, and if so, performs:

- **Memory deduplication** — finds near-duplicate entries in your memory files and merges them
- **Memory consolidation** — clusters semantically related entries into the same file
- **User profile extraction** — pulls preferences and recurring patterns into a profile memory
- **Post-mortem cleanup** — old failure logs get summarized and archived
- **Run-directory retention** — old RLM run directories (and their DB rows) are purged past their retention windows
- **Dream step** — when enabled, one increment of idle-time introspection: hypotheses about the agent's own memory and behavior, validated against recorded outcomes (see [internals/dream.md](internals/dream.md))

A cycle runs until the full activity ladder completes; Snooze cancels instantly when you start a new session — your work always takes priority — and the interrupted activity resumes next cycle. `core/snooze.py` owns the lifecycle, the idle gate and the ladder; the work itself lives next to the store it touches — memory-store surgery in `core/memory/sweeps.py`, retention pruners in `core/retention.py`.

---

## The Session State Machine

Everything above is governed by a 10-state state machine (defined in `sessions/state_v2.py`). Each session is in exactly one state at any time. State transitions are logged to a `session_state_log` table and emitted as SSE `session.state_changed` events for the UI to follow along.

### The 10 active states

| State | What's happening |
|---|---|
| `IDLE_READY` | No active turn; waiting for a prompt |
| `SCOUTING` | Scout is running |
| `PROCESSING` | Main agent loop is running |
| `COMPACTING` | Context is being trimmed (proactive, critical, or after API overflow error) |
| `PAUSE_REQUESTED` | A worker was asked to pause; it'll observe the pause at the next round boundary |
| `PAUSED` | A worker is parked, waiting for resume signal |
| `CANCELLING` | User pressed cancel; agent is being torn down |
| `FINALIZING` | Post-hooks running (auto-title, distillation, worker cleanup) |
| `AWAITING_USER` | Agent paused via `ask_user` and is waiting for input |
| `AWAITING_WORKERS` | Parent session blocked on one or more spawned workers |

A separate `TerminationReason` enum defines the **terminal/error markers** (`COMPLETE`, `ROUND_CEILING`, `COMPACTION_FAILED`, `CANCELLED`, `ERROR`, `SCOUT_ERROR`, `BUDGET_EXHAUSTED`) used as turn outcomes rather than active session states.

### A typical turn (the happy path)

```
IDLE_READY → SCOUTING → PROCESSING → FINALIZING → IDLE_READY
              (plan)      (act)        (cleanup)
```

### A turn with reflection-driven retry

Only with `reflect_llm_retry` on, or when a gate fails:

```
IDLE_READY → SCOUTING → PROCESSING → FINALIZING → SCOUTING → PROCESSING → FINALIZING → IDLE_READY
                                       ↑
                               Reflect said "retry"
```

The retry has the same `turn_id` as the original attempt but `retry_index = 1`. Both runs are visible in the **State timeline**, which the state badge in the status bar opens.

### A turn that needs more info

```
IDLE_READY → SCOUTING → PROCESSING → AWAITING_USER → SCOUTING → PROCESSING → FINALIZING → IDLE_READY
                          (ask_user)    ↑                ↑
                                  user answers     a NEW turn_id
                                                   begins
```

When the agent calls the `ask_user` tool, the session enters `AWAITING_USER` and stops consuming LLM resources. As soon as you answer (via the UI or `POST /api/questions/{id}/answer`), a new turn begins from Scout.

### A turn that hits its context budget

```
IDLE_READY → SCOUTING → PROCESSING → COMPACTING → PROCESSING → FINALIZING → IDLE_READY
                                       ↑
                               context > 75% full
                               (configurable)
```

Compaction is non-destructive: original messages are kept in the database. It's a *view transform* — old messages are replaced with a compact summary in the prompt, but you can still scroll back through the full history in the UI.

For the complete transition graph (every edge with its trigger reason), see [internals/state-machine.md §0.2](internals/state-machine.md).

### Boot-time reconciliation

On every startup, the session manager sweeps the database for sessions stuck in `PROCESSING` or `AWAITING_WORKERS` — both indicate a server crash mid-turn. Those sessions are reset to `IDLE_READY` immediately so the reaper's 5-minute tick doesn't have to find them first. A log line is emitted for each session recovered:

```
INFO pernix.api  Reconciled 2 stuck PROCESSING session(s) at startup
```

The same startup pass also sweeps run records orphaned by a crash: `rlm_runs` rows stuck at `running` are marked `orphaned` (the RLM engine is synchronous and its child self-reaps with the server, so such a row cannot legitimately survive a restart).

### Reaper rules (summary)

The maintenance heartbeat runs every 60 seconds; the reaper fires every 5 ticks (5 minutes). Each state has its own timeout rule:

| State | Reaper action | Threshold |
|-------|--------------|-----------|
| `PROCESSING` | Unstick → `IDLE_READY` (only once its task has actually exited, no background tasks running) | 300s idle |
| `SCOUTING` | Unstick → `IDLE_READY` if the task already exited (e.g. a server restart mid-scout); otherwise reap from memory if no subscribers | 300s / 3600s idle |
| `FINALIZING` | Force-unstick → `IDLE_READY` (only if no background tasks running) | 120s idle |
| `COMPACTING` | Force-unstick via `compaction-failed` → `FINALIZING` | 120s idle |
| `CANCELLING` | Force-unstick → `IDLE_READY` | 30s idle |
| `PAUSE_REQUESTED` | Unstick → `IDLE_READY` | 60s idle |
| `PAUSED` | Safety net cancel | 24h idle or parent deleted |
| `AWAITING_USER` | Unstick → `IDLE_READY` (if no question row exists) | 1800s idle |
| `AWAITING_WORKERS` | Empty watch-set: force-unstick → `IDLE_READY`. Non-empty watch-set stalled too long: force → `IDLE_READY` via `worker-timeout`, with a note queued for the next turn | 1800s / 3600s idle |
| `IDLE_READY` | Reap from memory | 1800s idle, no subscribers |

The `FINALIZING` and `PROCESSING` checks both guard with `not session.has_background_tasks` — post-hooks (reflect, distillation, auto-title) hold a background reference while running, so the reaper never cuts them short.

---

## How Messages Are Queued

Sessions are single-threaded — only one turn runs at a time per session. If you send another message while one is processing, it gets queued.

Two special cases:

**Rapid-fire combining.** If you send a follow-up within 3 seconds of the previous one, Pernix folds it into the running turn's database row instead of starting a new turn. This avoids the "I sent two messages and got confused" problem when you're typing quickly.

**Backpressure.** If the queue depth exceeds `max_pending_messages` (default 10), further submissions get rejected with a `session.queue_full` event.

---

## Workers — parallel sub-agents

A regular session has one agent loop running at a time. But the agent can spawn **workers** — sub-agents that run in their own session, in parallel, on whatever model is best for their task.

Use cases:

- Have a powerful but slow model do the high-level planning, while delegating individual file edits to a fast cheap model
- Run three workers in parallel to investigate three different aspects of a problem, then synthesize their findings
- Use a vision-capable model for one task and a code-specialist for another, all in the same conversation

Workers are flat — a worker can't spawn its own workers. The parent session waits for workers to complete (or explicitly checks on them via `check_workers`), then folds their deliverables back into its own context.

Workers can be paused at round boundaries (via the `set_worker_state` tool or the worker pause/resume REST endpoints) and resumed later. Useful for "wait, don't keep going, let me think." A worker can also be spawned as a typed **kind** (`research`, `code`, `explore`, `debug`, `transform`, or a custom one from `data/worker_kinds/`) that pins its tool allowlist, default model, and verification criteria, and `resume_worker` doubles as a revival path — a cancelled, errored, or reaped worker can be brought back from its persisted state rather than only released from a pause. See [internals/autonomy.md](internals/autonomy.md).

Workers are defined in `core/extensions/orchestration/__init__.py`.

---

## Memory — what the agent remembers

Pernix has two distinct kinds of memory:

### Short-term: the conversation
Every message in a session is stored in `data/sessions.db`. The agent sees these directly when running. Compaction can summarize old turns when context fills, but the originals stay in the database.

### Long-term: the memory store
Persistent facts, decisions, and lessons live as **markdown files** in `data/memories/`. Each file groups related entries (e.g., `user.profile.md`, `pernix.decisions.md`, `pernix.debugging.md`).

Memory is searched at the start of each turn — hybrid BM25 + embedding search by default when an `embedding_model` is set, BM25 full-text search otherwise. Top-scoring entries get injected into the system prompt. The agent can also read or write entries directly using memory tools.

The memory store is **human-readable and append-by-default**. New entries are appended to topic files; the agent can correct or remove a specific entry through the `update_memory` and `forget` tools (epochs stay stable across updates). You can also open the markdown files in any editor and edit or delete them directly — they're just files.

Memory entries are scored, and old "lessons" decay over time (entries tagged as lessons get progressively deweighted after 14, 60, and 180 days). Deduplication runs during Snooze.

---

## Compaction in detail

Compaction has three triggers:

| Trigger | When | What happens |
|---|---|---|
| **Proactive** | Context utilization > 75% | In-line — compacted mid-round, before the next LLM call |
| **Critical** | Context utilization > 85% | Mid-turn — compact immediately to make room |
| **Overflow** | Provider returns "context too long" error | Reactive — compact and retry the same request |

Compaction algorithm (high level): keep the most recent ~51K tokens verbatim, replace older messages with an LLM-summarized digest. The original messages stay in the database; only the *view* sent to the next LLM call is changed.

This means:

- The UI can show the whole history — it opens on the last 200 messages and pages older ones in with **Load earlier messages**
- You can scroll back through everything
- Compaction is repeatable — if a turn fails, the next turn can re-compact from scratch

Implementation: `core/context/compaction.py` and `core/context/compiler.py`.

---

## LLM Routing

Pernix supports multiple providers simultaneously. The router (`core/llm/router.py`) decides which provider handles each request based on:

1. **Model name** — `anthropic/claude-sonnet-4.6` clearly maps to OpenRouter; `qwen3:32b` maps to Ollama
2. **Registry** — a runtime catalog populated from all three providers' model lists (Ollama, OpenRouter, and the OpenAI-compatible provider)
3. **Conflict policy** — when two providers have a model with the same name, Ollama wins (local, free, lower latency) unless you've explicitly added the model to `openrouter_models` or `openai_models`

If a cloud provider returns a rate-limit, quota, or overload error, the router falls back to your configured `fallback_model` (the **Backup** role) on Ollama. Above the router, the agent loop can also switch a whole turn to the Backup model once its retry budget is spent — and there a *different model on the same provider* counts, so an all-Ollama setup has real failover too. Every non-streaming call (compaction, reflect, titles, eval, distill) gets a one-shot Backup retry as well. All of this is automatic — the user doesn't see the failure. Context overflow deliberately does **not** fail over; it triggers a compaction retry instead.

Concurrency is controlled per-provider via semaphores: `llm_max_concurrent` for Ollama, `openrouter_max_concurrent` for OpenRouter, `openai_max_concurrent` (default 4) for the OpenAI-compatible provider. Workers and the main session all share these slots fairly.

---

## What Gets Persisted

| Data | Location | Format |
|---|---|---|
| Sessions, messages, tool calls | `data/sessions.db` | SQLite |
| State machine transition log | `data/sessions.db` (`session_state_log` table) | SQLite |
| RLM run index + residue | `data/sessions.db` (`rlm_runs` table) + `data/workspace/rlm/<run_id>/` | SQLite + filesystem |
| Dream hypotheses + report index (when enabled) | `data/sessions.db` (`dream_hypotheses`, `dream_reports` tables) | SQLite |
| Dream reports | `data/workspace/dreams/DREAM-<date>.md` | Markdown |
| Memory entries (long-term) | `data/memories/*.md` | Markdown |
| Memory search index | `data/memories/_index.db` | SQLite FTS5 |
| Workspace files (agent's working dir) | `data/workspace/` | Filesystem |
| Settings | `data/settings.json` | JSON |
| API keys | `.env` | dotenv |
| Skills | `data/skills/` | Markdown + scripts |
| Agent identity | `data/agent/SOUL.md`, `RULES.md`, `SESSIONS.md` | Markdown |
| Spaces + per-space directive overrides | `data/sessions.db` (`spaces` table) + `data/agent/spaces/<slug>/` | SQLite + Markdown |
| MCP server config | `data/mcp_servers.json` | JSON |

Everything except `.env`, `settings.json`, `data/skills/`, `data/certs/`, and `data/agent/` can be wiped with `python run.py --rebuild`.

---

## Events — How the UI Stays in Sync

Pernix uses Server-Sent Events (SSE) for real-time updates. The UI maintains one persistent connection per session at `GET /api/sessions/{id}/events` and processes events as they arrive.

Key event types:

- `session.state_changed` — every state transition
- `scout.start` / `scout.done` — scout phase boundaries
- `stream.token` — every streamed text token
- `tool.start` / `tool.call` — every tool invocation
- `turn.complete` — turn finished
- `dialog.question` — agent is waiting for input
- `worker.started` / `worker.done` / `worker.failed` — worker lifecycle

Every event has a `_seq` (monotonically increasing sequence number). On reconnect, the client sends `Last-Event-ID: <last_seq>` and the server replays anything it missed.

A view's content is `snapshot(B) ⊕ every event after B`, and **B is read before
the transcript, not after it.** Reading the boundary afterwards loses any
answer that completes between the two reads — the client would mark those
events consumed without ever having rendered them, and a later cursor advance
then hides the gap from reconciliation permanently. A cursor-bearing stream
opens with a `stream.resume` frame saying whether the server could actually
honour the cursor; when it could not, the client re-reads rather than assuming
it is merely behind.

Full event catalog: [api.md](api.md#real-time-events-sse).

---

## Where to Read Next

Now that you have the conceptual model, drill into specific areas:

- **[configuration.md](configuration.md)** — every knob and dial
- **[authoring/writing-skills.md](authoring/writing-skills.md)** — write your own capabilities
- **[api.md](api.md)** — full REST + SSE reference
- **[internals/state-machine.md](internals/state-machine.md)** — the formal architecture spec with file:line citations and complete state transition graph

If you want to read the code:

| Concept | Start here |
|---|---|
| Session orchestration | `sessions/manager.py`, `sessions/state_v2.py` |
| Spaces (grouped sessions) | `core/spaces.py`, `core/space_suggest.py` |
| Scout | `core/scout/runner.py` |
| Main agent loop | `core/agent.py` |
| Reflect | `core/reflect.py` |
| Compaction | `core/context/compaction.py`, `core/context/compiler.py` |
| LLM routing | `core/llm/router.py`, `core/llm/registry.py` |
| Workers | `core/extensions/orchestration/__init__.py` |
| Memory store | `core/memory/store.py` |
| Snooze | `core/snooze.py` (memory sweeps in `core/memory/sweeps.py`, retention in `core/retention.py`) |
| RLM engine | `core/extensions/rlm/` |
| MCP client (external tool servers) | `core/extensions/mcp/` |

The codebase is intentionally small and readable. Pick a thread and pull on it.
