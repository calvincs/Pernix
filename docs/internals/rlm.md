# RLM — Recursive Long-Input Processing

The RLM extension (`core/extensions/rlm/`) lets the agent process inputs far
beyond any model's context window. It is an implementation of **Recursive
Language Models** (arXiv [2512.24601](https://arxiv.org/abs/2512.24601), MIT
CSAIL), adapted from the MIT-licensed reference implementation at
[github.com/alexzhang13/rlm](https://github.com/alexzhang13/rlm) — extracted
and rewritten for Pernix rather than taken as a dependency (each adapted file
carries an attribution header).

Off by default. Enable in Settings → Tools & safety → Large-input runs (RLM);
the `rlm_process` tool registers at startup (restart after toggling).

RLM adds **no model roles of its own**. The root runs on the Primary role
(`settings.llm_model`) and sub-calls run on the Background role
(`settings.background_model`, falling back to Primary when unset) — see
`_resolve_root_model` / `_resolve_sub_model` in `core/extensions/rlm/__init__.py`.
The `rlm_root_model` and `rlm_sub_model` settings that earlier releases exposed
no longer exist. The per-call `model=` argument on `rlm_process` still overrides
the sub-call model for one run, and the broker's allowlist is the union of the
root model, the sub model, `background_model` and `llm_model`.

## The idea

Instead of stuffing a huge input into the model's window (impossible) or
paginating it (loses whole-input understanding), the input becomes a `context`
**variable in a Python REPL**. The root model never sees the raw input — it
sees metadata (type, size) and iteratively writes ```repl``` code blocks that
slice, search, and transform the variable, delegating semantic work on chunks
to `llm_query()` / `llm_query_batched()` sub-calls. Results accumulate in REPL
variables; the run ends when the model's code sets `answer["ready"] = True`.

## Architecture (one run)

```
tool thread (long-poll pool)                 child process (sandboxed)
┌─────────────────────────────┐   exec.sock  ┌──────────────────────────┐
│ RLMEngine loop:             │ ───────────▶ │ child_runner.py          │
│  root LLM → parse ```repl```│  code cells  │  persistent namespace    │
│  → execute → feed stdout    │ ◀─────────── │  context variable        │
│  back → repeat              │   results    │  llm_query() stubs       │
└──────────┬──────────────────┘              └───────────┬──────────────┘
           │ run_coroutine_threadsafe                    │ llm.sock
           ▼                                             ▼
   main event loop ◀──────────────────────── broker (ThreadingUnixStreamServer)
   (LLMClient.chat, scheduler)               ledger · semaphore · model allowlist
```

- **Engine** (`engine.py`) — the iteration loop. Runs on a tool-executor
  thread, never the event loop (guarded). Root/sub LLM calls are injected
  callables, so tests run scripted models against real child processes.
- **Child** (`child_runner.py`, spawned by `child_env.py`) — one persistent
  stdlib-only subprocess per run holding REPL globals in RAM. Spawned with the
  bash tool's sandbox pattern: `setsid` + `RLIMIT_AS`/`RLIMIT_FSIZE`, cwd =
  run dir, env built from scratch (no inherited variables, **no API keys**).
- **Broker** (`broker.py`) — serves the child's sub-LLM requests over a unix
  socket in the run dir. Every budget decision is parent-side: sub-call count
  (`rlm_max_subcalls`, one ledger shared across recursion depths), concurrency
  (derived per run, below), model allowlist, recursion depth. Child
  frames are data, never trusted.
- **Recursion** — at `rlm_max_depth` ≥ 2, `rlm_query()` runs a nested engine
  (own child, `sub/<id>` run dir, shared ledger and deadline) on the broker
  handler thread it already occupies. Past the cap it silently degrades to a
  plain `llm_query`.

### The concurrency limiter is genuinely shared

`SubcallLimiter` (`broker.py`) is a single `threading.Semaphore` bounded by
the run's sub-call concurrency. That figure is derived at run start, not
set: the slot capacity of the provider that serves the sub-call model,
capped at `RLM_SUBCALL_CONCURRENCY_MAX` (4), or 3 when the capacity cannot
be read (`_subcall_concurrency` in `__init__.py`). More would only queue on
the same slots. The same figure sizes each broker's pool and the fan-out
advice in the root prompt. It is minted once by the **root**
engine and handed down to every nested engine and every depth's broker, so
peak in-flight sub-calls across the whole run tree is the cap. It used to be
per-depth, which made real peak concurrency `max_concurrent ** max_depth`.

Two calls deliberately take **no** slot, and this is a correctness requirement
rather than an oversight: the root model call, and the `rlm_query()` recursion
wrapper. The invariant is that a slot holder must never block waiting on work
that itself needs a slot — otherwise a full limiter deadlocks the run. Each
broker still keeps its own `ThreadPoolExecutor` sized to the same cap for local
fan-out, but those threads all queue behind the one shared semaphore.

### Reading bound tool results

Large tool results are spilled by the session kernel to
`data/kernels/<sid>/payloads/`, and the stub the model sees in context ends
with the durable copy's path. `kernel_state_root()` is registered as an allowed
**read** root (never a write root), so that advertised path resolves — which is
what lets `rlm_process(source="…/payloads/tool_result_7.txt")` re-open the full
payload instead of the pointer being dead on arrival. `_resolve_sources()`
routes every `source` entry through the same `safe_read_path` the file tools
use: a single string that resolves to no file is treated as inline text, but
inside a list a non-existent path is an error rather than silently-analyzed
literal text.

## Kill discipline

Every blocking wait is bounded by the run deadline, kept by a shared
`RunClock` (`engine.py`). There is one run clock, `rlm_timeout_seconds`, the
same for every session (a worker's run no longer gets a lower cap). It is
model time: time a root or sub call spends queued for a local LLM slot is
credited back to the clock, live while the call waits and in full when it
ends. The credit is capped at min(budget x `_SLOT_CREDIT_FACTOR` (2.0),
`_SLOT_CREDIT_MAX_S` (3,600 s)), so the hard ceiling is budget + that credit:
a 900 s run can last 2,700 s, a 3,600 s run two hours, the worst case.
`hard_ceiling_seconds()` is the one place that figure is worked out; the
engine's hard deadline, the session-budget pre-flight, the executor dispatch
timeout and the tool description all use it. When the tool registry
resolves timeouts at dispatch time (`LIVE_TIMEOUTS`), `rlm_process`
registers a callable, so a live change of the clock reaches the dispatcher
without a restart.

The child's sub-call stubs (`llm_query`, `rlm_query` and their batched
forms) wait on the parent for the time left to the hard deadline plus 60 s:
the parent sends the deadline with `load_context` as seconds from now. Without
it they fall back to the longest possible run plus slack. So a long nested
run is never abandoned by its own stub.

A run that ends at the clock is recorded as `timeout`, including when the
root model call was cut by the clock and raised something other than a
timeout error; `failed` is kept for real failures with time left.

Root REPL turns are capped by the constant `RLM_MAX_ITERATIONS` (500), a
backstop the clock and the sub-call budget reach first; the turn prompt says
"Turn i:" with no denominator, so the root does not pace itself to a cap.

A session may have one `rlm_process` run in flight
(worker) or two (other sessions); a further call is refused at once with the
executor's refusal marker, before anything is staged.

A cell with no result AND no in-flight sub-calls for 300s gets SIGINT
(→ `KeyboardInterrupt` in the cell, namespace preserved); SIGKILL to the
process group after a grace period if unresponsive. The child is registered as
`session._active_process`, so session cancel and executor dispatch-timeout
kill paths work unchanged; the child also self-reaps on socket EOF and
`PR_SET_PDEATHSIG` if the server dies. Runs never return empty-handed: the
iteration cap triggers one answer-synthesis call, and every abnormal exit
carries the best partial answer, labeled as such.

## Security posture — read this

**This is defense-in-depth, not a security boundary** — the same stance as the
`bash` tool. The child is a same-UID subprocess without namespaces: model code
can read the workspace, open network connections, and burn CPU within its
rlimits. What the design does guarantee:

- model-written code **never executes in the server process**;
- the child env contains **no secrets** (verified by test) — all LLM access is
  brokered, budgeted, and model-allowlisted by the parent;
- resource limits (8 GB address space, 2 GB file size) and group-kill;
- the restricted-builtins table inside the child is a behavioral guardrail
  only, and is documented as trivially escapable.

The Docker container Pernix runs in is the actual containment layer.

## Data lifecycle ("extract and discard")

The durable output is the tool result in the session transcript. Everything
else is transient residue in `data/workspace/rlm/<run_id>/` (manifest.json,
trace.jsonl of every turn/cell/sub-call, staged context copies, child.log,
answer.txt, payloads.jsonl, draft.txt — workspace-visible so the agent can
`file_read` its own trace), indexed by a lightweight `rlm_runs` DB row
(migration v18). Snooze activity 12a purges dirs + rows older than
`rlm_run_retention_days` (default 30) — along with the run's view session
(below) — and a startup sweep marks rows orphaned by a restart.

A run started from a [space](../guides/spaces.md) session (migration v33)
mints its run dir under the space's workspace home instead —
`spaces/<slug>/rlm/<run_id>/` — visible in the space's own folder rather than
the top-level `rlm/`. `GET /api/rlm/runs?space_id=` lists every member
session's runs together, and `continue_from` resolves the prior run's
directory through the registry row's stored `run_dir` rather than assuming
the top-level path, so a sibling session in the same space can continue a
run it did not start.

## Continuation (`continue_from`) — reuse a dead run's paid-for work

Motivated by stress-test session `a45fa830cef9`: a full-corpus run timed out
with 8 of 12 chapters analyzed, the salvaged "answer" was the root's
next-batch code plan, and five follow-up runs re-derived everything from
scratch. The design principle is **continuation-by-artifact, not state
resurrection**: persist everything that cost LLM time; let Python state be
recomputed (it cost milliseconds). Live-namespace checkpointing (pickling the
REPL) was considered and rejected — it buys little over recompute-plus-reload
and adds stale-state and mid-cell-kill failure modes. Continuation is also
deliberately **explicit, never automatic**: sometimes the right move after a
failed run is a different decomposition, and blind auto-resume would
faithfully continue an infeasible plan. The agent decides; the tool provides
the mechanism and advertises it.

Three cooperating pieces:

- **`payloads.jsonl`** — the run's durable knowledge store, appended by the
  engine alongside the trace: full root responses (which contain every
  ```repl``` cell), the synthesis response, and full sub-call
  prompt/response pairs via the broker's `payload_fn` seam (the trace keeps
  only previews; sub-call *responses* were previously not recorded at all).
  Fields capped at `PAYLOAD_FIELD_CAP_CHARS` (300K); never emitted on the
  SSE stream.
- **`draft.txt` (write-as-you-go)** — the system prompt instructs the root to
  keep `answer["content"]` updated as a running draft; the child ships the
  current draft with every `exec_result` and the engine persists it whenever
  it changes. Salvage on any abnormal exit — and the iteration-cap fallback
  when synthesis fails — prefers the draft over the last root response, so a
  killed run returns accumulated findings, not a plan.
- **`continue_from=<run_id>`** on `rlm_process` — validated as a bare 8-hex
  id (it lands in a path), refused while the prior run is still `running`,
  and guarded by a source content hash: `stage_context` computes a sha256
  over the staged content, `record_start` stores it in the manifest, and a
  mismatch refuses the continuation (removing the just-minted run dir)
  rather than presenting old findings as if they described new material.
  On acceptance the prior draft, answer, and up to `_PRIOR_MAX_SUBCALLS` /
  `_PRIOR_CHAR_BUDGET` of completed sub-call pairs are loaded into the new
  child as the `prior` REPL variable, and the opening user message carries a
  CONTINUATION note telling the root what `prior` holds and not to redo that
  work. Runs predating `payloads.jsonl` degrade gracefully (draft/answer
  only). Partial tool results advertise the mechanism: "partial work is
  saved — call rlm_process again with continue_from=...".

## Live visibility (run views)

A run used to be a black box between `tool.start` and the tool result. Three
layers now surface it, all reading from the same trace:

- **Engine progress seam** — `RLMEngine(progress_fn=...)` receives every
  trace event plus a periodic `heartbeat` (iteration, sub-call count, broker
  in-flight/quiet time) so long root calls and cells don't read as frozen.
  Heartbeats are SSE-only; trace.jsonl records signal, not the passage of
  time. Nested engines and the dream probe pass no `progress_fn`.
- **Parent-session SSE + strip chip** — the tool glue forwards events as
  `rlm.started` / `rlm.activity` / `rlm.heartbeat` / `rlm.done` on the
  calling session's stream (the worker-event path), updates the `rlm_runs`
  counters per iteration/sub-call, and the UI renders a live chip
  (`RLM · it 7/20 · 6 calls · 4m10s`) in the activity strip next to worker
  chips.
- **View session + trace viewer** — each run gets a message-less
  `session_type='rlm'` pseudo-session under its parent (linked via
  `rlm_runs.ui_session_id`, migration v20): a sidebar anchor with the run's
  state dot, nested like a worker. Selecting it renders the read-only trace
  viewer (`static/js/components/rlm-viewer.js`) in place of the chat:
  iteration cards, collapsible REPL cells with stdout/stderr, sub-call rows,
  the final answer, and nested-run navigation. While the run is live the
  viewer polls `GET /api/rlm/runs/{id}/trace?after=<byte offset>` (~2s); the
  engine flushes whole lines, so the file tails cleanly and the same view
  serves post-hoc inspection. Chat into a view session is rejected by the
  shared read-only predicate in `sessions/policy.py` (dream-journal
  precedent). Deleting the view session purges the finished run's dir + rows
  (`manager._purge_rlm_artifacts`); retention deletes the view session with
  the run — symmetric, no orphans. Dream probes (`session_id="dream"`) get no
  view session; their runs remain inspectable from the Automation → Jobs tab.

## How the agent discovers it

Five wiring points, all gated on `rlm_enabled`: the tool description playbook;
a `RECURSIVE PROCESSING` block in the base system prompt; a scout RULES entry
(stage sources → recommend `rlm_process` in approach guidance); a harness
nudge that fires on truncated-output signatures (`⚠ TRUNCATED`, `⚠ Large
file`, `[truncated at N bytes]`); and registry synonym/co-occurrence entries.

## Settings

See [configuration.md](../configuration.md#rlm-recursive-processing-add-on).
