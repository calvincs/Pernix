# Fixed limits

These are the limits Pernix enforces as constants in code. They are not
settings: nothing in Settings or `data/settings.json` changes them. Each one
exists to catch a specific failure, named in the last column. To change one,
edit the constant in its module (tests patch it the same way:
`monkeypatch.setattr(module, "NAME", value)`).

The limits a user is expected to tune (shell timeout, round checkpoints,
worker counts, the RLM run clock and so on) live in Settings; see
[configuration.md](../configuration.md).

## Run and session limits

| Constant | Value | Module | Catches |
|---|---|---|---|
| `MAX_ROUNDS_PER_TURN` | 5,000 | `core/agent.py` | a loop the stuck detector misses |
| `WORKER_STALL_S` | 3,600 s | `sessions/manager.py` | a worker wave with no live child, no slot wait, no activity |
| `WORKER_WAIT_CEILING_S` | 86,400 s (24 h) | `sessions/manager.py` | a parent parked on a worker that never ends |
| `MAX_PENDING_MESSAGES` | 50 | `sessions/manager.py` | a runaway queue |
| `BASH_MAX_TIMEOUT` | 7,200 s | `core/tools/builtin/core_tools.py` | a hung foreground command |
| `JOBS_DEFAULT_TIMEOUT_S` | 0 (none) | `core/tools/builtin/jobs_tool.py` | - |
| `JOBS_MAX_TIMEOUT_S` | 604,800 s | `core/tools/builtin/jobs_tool.py` | a requested limit beyond a week |
| `JOBS_STATUS_MAX_WAIT_S` | 600 s | `core/tools/builtin/jobs_tool.py` | a status wait holding a tool thread |
| `TERMINAL_IDLE_TIMEOUT_S` | 1,800 s | `core/tools/builtin/terminal_tool.py` | a terminal with no call and no output |
| `TERMINAL_MAX_PER_SESSION` | 4 | `core/tools/builtin/terminal_tool.py` | terminal leaks |
| `RLM_MAX_ITERATIONS` | 500 | `core/extensions/rlm/__init__.py` | a root that never finishes |
| `RLM_SUBCALL_CONCURRENCY_MAX` | 4 | `core/extensions/rlm/__init__.py` | one run flooding the provider |
| `_SLOT_CREDIT_MAX_S` | 3,600 s | `core/extensions/rlm/engine.py` | queue credit without end |
| `KERNEL_IDLE_SECONDS` | 1,500 s | `core/kernel/__init__.py` | an idle kernel; must stay under the 1,800 s session reap |
| `KERNEL_SNAPSHOT_MAX_BYTES`, `KERNEL_RSS_WARN_BYTES`, `KERNEL_SNAPSHOT_RETENTION_DAYS` | 256 MiB, 4 GiB, 30 | `core/kernel/__init__.py` | oversized state |
| `KERNEL_MIN_LIVE` (cap = the larger of this and `max_concurrent_workers` + 2) | 3 | `core/kernel/__init__.py` | too many live kernels; a soft cap, a kernel whose session has a turn in progress is never evicted |
| `MCP_MAX_DESCRIPTION_CHARS` | 1,024 | `core/extensions/mcp/bridge.py` | an MCP server filling the tool list with long descriptions |
| `MAX_FILE_BYTES` | 50 MB | `core/extensions/mcp/file_args.py` | one MCP call holding very large files in memory |
| `MAX_TYPED_BASE64` | 2,000 | `core/extensions/mcp/file_args.py` | a model copying a file by hand and damaging it |
| `LARGE_RESULT_BIND_THRESHOLD` | 20,000 chars | `core/tools/executor.py` | a large tool result pasted into context instead of bound to a variable |

With the RLM run clock at its 3,600 s default and the queue credit capped at
3,600 s, one RLM run lasts at most about 2 h.

## Context, memory and housekeeping limits

These were settings until 2026-12; the values did not change when they became
constants.

| Constant | Value | Module | Catches |
|---|---|---|---|
| `VIEW_PRUNE_STEP` | 0.35 | `core/context/compiler.py` | view pruning moving its cut every round (prefix-cache misses) |
| `THINKING_SHED_STEP` | 0.35 | `core/context/compiler.py` | reasoning shedding moving its cut every round |
| `MAX_INLINE_ATTACH_BYTES` | 32 MiB | `core/context/compiler.py` | attachments overflowing one compile (also `view_image`'s budget) |
| `THINKING_ECHO_KEEP_ROWS` | 12 | `core/context/compaction.py` | a long turn re-sending every round's thinking |
| `THINKING_ECHO_MAX_CHARS` | 120,000 | `core/context/compaction.py` | an echo window holding too much thinking |
| `PROVIDER_QUOTA_COOLDOWN_S` | 600 s | `core/llm/stream_ladder.py` | failover to a model whose key is out of quota |
| `MODEL_PRICE_REFRESH_HOURS` | 24 h | `core/llm/pricing.py` | a stale price catalog |
| `SESSION_IDLE_S` | 900 s | `core/extensions/web/browser_session.py` | a browser page left open with no tool call |
| `WORKER_SESSION_RETENTION_DAYS` | 30 | `core/retention.py` | worker transcripts piling up |
| `WORKER_ABANDONED_AFTER_DAYS` | 180 | `core/retention.py` | a worker whose result is never read |
| `WORKER_RESULT_MANIFEST_RETENTION_DAYS` | 365 | `core/retention.py` | saved worker results kept for ever |
| `MOVE_COOLDOWN_DAYS` | 7 | `core/memory/moves.py` | memory sweeps moving the same entry back and forth |
| `MOVE_BREAKER` | 3 (per 30 days) | `core/memory/moves.py` | an entry moved over and over |
| `REROUTE_HIGH_CAP` | 50 | `core/memory/sweeps.py` | one cycle rerouting too many entries |
| `COMPACT_FILES_PER_CYCLE` | 25 | `core/memory/sweeps.py` | one cycle compacting too many files |
| `PROFILE_ALERT_ENTRIES` | 2,500 | `core/memory/sweeps.py` | user-profile churn (raises a notice) |
| `PROFILE_DAILY_CAP` | 15 | `core/memory/profile.py` | too many automatic profile facts in a day |
| `PROFILE_GATE_COSINE` | 0.92 | `core/memory/profile.py` | a profile fact already stored |
| `PROFILE_CLUSTER_COSINE` | 0.89 | `core/memory/profile.py` | near-duplicate profile facts (merged by snooze) |
| `CAP_ASSERTED_PROHIBITIONS` | on | `core/memory/distill.py` | an agent-asserted prohibition stored at high weight |
| `DEDUP_INTERVAL_DAYS` | 7 | `core/snooze.py` | dedup and stale-prune sweeps re-running on the same file |
| `CONSOLIDATION_INTERVAL_HOURS` | 24 | `core/snooze.py` | consolidation and reroute scans running every cycle |
| `CLUSTER_THRESHOLD` | 0.55 | `core/memory/consolidate.py` | merging memory files that are not related |
| `DREAM_MAX_PENDING` | 200 | `core/dream/__init__.py` | a dream validation backlog without end |

## Unchanged, and already constants

The stuck detector, the reaper rules, the LLM read timeout (600 s),
`SUBCALL_TIMEOUT` (600 s), `CELL_QUIET_TIMEOUT` (300 s) and
`_QUEUE_WAIT_CEILING_S` (300 s).
