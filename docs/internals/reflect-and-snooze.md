# Turn close and Snooze

> **Notifications.** Every "notification" this page mentions goes through `core/notices.py` and lands in the tier its category is registered under — most self-maintenance receipts are *log* tier (the bell's Activity tab, never a badge); only things that need you interrupt. See [guides/notifications.md](../guides/notifications.md) for the full list.

Two non-obvious subsystems that run alongside the agent loop:

- **Turn close** — after every finished turn, a deterministic step records the turn's outcome as a post-mortem. No model call. A failing worker check can request a bounded retry.
- **Snooze** — idle-time housekeeping that runs in the background when no sessions are active, deduplicating memory, consolidating clusters, extracting user-profile facts, archiving old post-mortems — and, when enabled, running the [Dream](dream.md) introspection step.

This page explains what each does and where to tune it. The page keeps its old name: until 2026-12 an LLM "reflect" pass graded every turn. That grade was removed; the replay that informed the decision is in [dev/reflect-replay-2026-12.md](../dev/reflect-replay-2026-12.md).

---

## Turn close — the post-turn outcome

Defined in `core/turn_close.py`, called from the post-task hooks (`sessions/hooks.py`) during `FINALIZING`, once per attempt.

### What runs, in order

1. **Worker checks** (`worker_checks_enabled`, worker sessions only, `core/worker_checks.py`): named deliverable files exist and a deliverable stays within a size budget the task states. They fill the worker result header the parent reads. A missing named deliverable or one over its stated budget is a failure (`worker_deliverable_retry`).
2. **Turn close** writes one post-mortem row.
3. **Check retry** — if a worker check failed, a retry is requested (see below).

Memory distillation is scheduled separately and never awaited by the turn.

### The verdict

`derive_outcome` reads only code-checkable evidence: the worker checks and the agent loop's `termination_reason`.

| Evidence | Verdict | Cause | Confidence |
|---|---|---|---|
| A worker check failed | `retry` | `agent` | 1.0 |
| The turn errored, or ended on `error`, `compaction_failed` or `budget_exhausted` | `escalate` | `env` | 1.0 |
| The turn ended on a hard wall (`stuck_loop`, `round_ceiling`, `reasoning_cap`) | `retry` | `agent` | 0.8 |
| A worker check passed | `pass` | `none` | 1.0 |
| Otherwise | `unchecked` | `none` | 0 |

`unchecked` claims no outcome and counts as neither a win nor a loss. A plain chat turn is therefore `unchecked`: nothing claims the answer was right.

The row is stamped `reflect_mode='turn_close'` and `outcome_source='gate'`. Thumbs are recorded as message feedback and are not stamped onto the post-mortem. Older rows keep their `sync`, `deferred` or `debrief` mode and `llm`, `next_turn` or `user` source.

No row is written when:

- the turn is suspended waiting on the user (`AWAITING_USER`) or on its workers (`AWAITING_WORKERS`) — there is no outcome yet;
- the turn was cancelled;
- the session is incognito.

A suspended turn's task is recorded when it finishes. The turn that resumes it (the user's answer, or the workers' results) writes the row, anchored on the message that resumed it, and that row's `tool_summary` includes the tool calls made before the suspension.

A message queued behind the turn does not cancel the record. The hooks run in a shorter form: distillation is scheduled, the worker checks run and the row is written, while the title call (a model call) and the check retry are skipped so the queued message starts at once.

### Retries

The only automatic retry is a failing worker check (`_apply_check_retry`). The failure text is appended to the turn's retry directive and the turn re-runs. A queued user message takes priority: the retry is dropped, a notice in the transcript says so, and the post-mortem still records the failed check. `AWAITING_USER` and errored turns get no retry.

Retries are capped per turn by `check_max_retries` (default 2) and, for worker sessions, `check_max_retries_worker` (default 2). Before 3.5.2 they were named `reflect_max_retries` and `reflect_max_retries_worker`; a saved old name is still read until 3.5.3. At the cap Pernix emits `check.exhausted` (named `reflect.exhausted` before 3.5.2; the client still accepts the old name).

**Circuit breaker.** From the second retry on, the last two post-mortems of this turn are compared. If both are `retry` with the same `failure_cause` and reasoning at least 0.7 similar (`difflib.SequenceMatcher`), the next retry is not run: Pernix emits `check.circuit_breaker {attempts, signature}` and writes a `notice` row into the transcript. A third identical attempt would repeat the failure, not correct it.

### Lessons

Lessons no longer come from a grader. Memory distillation (`core/memory/distill.py`) writes one `lesson` entry per evidenced tool failure, to `pernix.lessons`. A lesson candidate is dropped unless its evidence appears verbatim in the transcript and shows friction (an error, not a routine success), and it is deduplicated on tool name plus the error's distinctive token (`core/lessons.py`). Those lessons come back as a hint on a matching tool error (`lesson_hints_enabled`) and as a `[KNOWN PITFALLS]` block in scout reports (`lesson_pitfalls_enabled`).

### Source stamps

Old documents and memories read as current. `core/source_stamp.py` appends one line to a `file_read` of a `docs/*.md` file or of a file with a dated status header (and to shell reads of documents: `cat`/`head`/`tail`/`sed -n`/`less`/`bat` of a `*.md` file, or output with a dated status header), and to `recall` and `deep_recall` results: the source was written on a given date, describes the past, and live state should be probed before it is stated as current. No model call; the prompt prefix and tool list are untouched.

### Tuning

| Setting | Default | What |
|---|---|---|
| `worker_checks_enabled` | `true` | Deterministic worker checks fill the worker result header. |
| `worker_deliverable_retry` | `true` | A worker that never wrote a named output file, or wrote one over a stated size budget, gets an automatic retry. |
| `check_max_retries` | `2` | Retries per turn on a failing worker check. |
| `check_max_retries_worker` | `2` | The same cap for worker sessions. |
| `post_mortem_retention_days` | `90` | Snooze deletes post-mortems older than this once synthesis has read them. |

### Post-mortems

Every finished turn's outcome is a row in the `post_mortems` table. Snooze folds each row's `tool_summary` into the tool reliability counters (Activity 10) and deletes rows past `post_mortem_retention_days` once they have been folded in. The readers that remain are scout's prior-turn block, the turn ledger, the retry circuit breaker, the paid-model policy and `scripts/metrics.py`. Dream no longer reads post-mortems; its evidence is memory only. There are no skill counters any more, and the Trust view that used to read these rows was removed.

---

## Snooze — idle-time housekeeping

Defined in `core/snooze.py`. Runs every `snooze_interval_ticks` (default 10 ticks ≈ 10 minutes), but only when no sessions are actively processing.

### What it does

Each cycle walks an ordered ladder of activities. `core/snooze.py` owns the lifecycle, the idle gate, and the ladder; the work itself lives next to the store it touches — memory-store surgery in `core/memory/sweeps.py`, retention pruners in `core/retention.py`. Later activities only run if the cycle isn't cancelled first, so the ordering is also a priority order:

| # | Activity | What |
|---|---|---|
| 1 | Catch-up distillation | Review sessions that ended without a turn digest (max 1 LLM call). |
| 2 | User insight extraction | Pull recurring preferences and facts into `user.profile.md`. |
| 2c | Skill requirements install | Hash-triggered: a skill whose `requirements.txt` changed gets its packages installed into the workspace venv (one skill per cycle, no LLM), then the registry rescans so the health flag clears. |
| 2d | Space suggestions | When `space_suggest_enabled`: at most once per `space_suggest_scan_interval_hours` and only after ten new ordinary sessions, one background-model call groups the last `space_suggest_window_days` of chats by kind of work; clusters pass a code gate (size and spread floors, no conversational clusters, declined-topic suppression, two per scan, five pending) and land as pending `space_suggestions` rows plus a bell notification. Never creates a space itself (`core/space_suggest.py`). |
| 3 | Memory deduplication | Every 7 days per file (`DEDUP_INTERVAL_DAYS`): find near-duplicate entries; merge them. |
| 3b | Cross-file consolidation | Every 24 hours (`CONSOLIDATION_INTERVAL_HOURS`): cluster related entries into the same file at a pair score of 0.55 or more (`CLUSTER_THRESHOLD`). |
| 3c | Entry re-routing | Move entries filed in the wrong memory file. |
| 4 | Tag enrichment | Backfill missing `@tags:` on memory entries (no LLM). |
| 5 | Index reconciliation | Check the FTS5 index against the markdown files; reindex if stale. When `embedding_model` is set, also the embedding sweep: batch-embed new/stale entries for [semantic retrieval](../guides/memory-and-recall.md#semantic-retrieval) (every cycle, no-op when nothing is pending). |
| 6 | File splitting | Split memory files that have grown too large. |
| 7 | Cron cleanup | Prune old cron runs and their sessions. |
| 8 | Staleness pruning | Age out stale lessons and superseded facts. |
| 9 | Skill co-occurrence | Update which skills tend to load together. |
| 10 | Signal synthesis | Fold each post-mortem's `tool_summary` into the tool reliability counters. Skill and per-model win/loss counting from post-mortems is removed. |
| 11 | Post-mortem TTL | Delete synthesized post-mortems past `post_mortem_retention_days` (default 90), and notifications past `notification_retention_days`. |
| 12a | RLM run cleanup | Delete `data/workspace/rlm/<run_id>/` dirs + `rlm_runs` rows older than `rlm_run_retention_days` (default 30). Running runs are never touched. |
| 12b | Workspace scratch sweep | At most every 6 h, no LLM, on the background pool: when `workspace_tmp_retention_days` > 0 (default 3), delete each top-level entry of `data/workspace/tmp/` (the agent's `TMPDIR`) whose newest mtime, the entry and everything inside it, is older than that. The folder itself is kept; symlinks are unlinked, never followed; nothing outside the folder is touched (`core/retention.py:prune_workspace_tmp`). |
| 12c | Worker and dream residue | Every cycle, no LLM (`core/retention.py`). Worker transcripts: deleted once the worker has been idle 30 days (`WORKER_SESSION_RETENTION_DAYS`), is at rest and its result was read or abandoned (or it has been idle 180 days, `WORKER_ABANDONED_AFTER_DAYS`). A worker is kept while a session references it, while a sub-worker of its own is kept, and while its parent is mid-turn, paused, waiting, or was active inside the window. The result is saved as a manifest first, and a failed save cancels the delete. Manifests expire after 365 days (`WORKER_RESULT_MANIFEST_RETENTION_DAYS`). Dream hypotheses: terminal rows older than `dream_hypothesis_retention_days` are deleted, except refuted and promoted rows that carry an evidence key, which the generator reads to skip evidence it has already judged. |
| 12e | Session archive sweeps | Two independent rungs (no LLM): when `session_archive_idle_days` > 0 (default 30), archive ordinary chats idle past the horizon — nothing is deleted, the transcript stays searchable, one `PATCH` restores it; when `session_delete_archived_days` > 0 (default 0 = never), hard-delete sessions archived longer than that. A failure in either must not cost the other its cycle. |
| 13 | Refine pass | Whole-session refine (`core/refine.py`) — the single session-improvement rung: skill-edit proposals + lessons from any idle session, not gated on the turn's outcome. Selection watermark `refined:{sid}` stores the session's max message id **at selection time**, not a timestamp — a session that grows after its first pass (an `ask_user` gets answered, it resumes, a workaround lands late) re-arms and gets refined again over its full story, instead of being graded once mid-story. Proposals dedupe against existing non-rejected rows per skill so a re-refine can't mint the same change twice; selection also stops treating `awaiting_user`/`awaiting_workers` as idle. |
| 13b | Skill proposal auto-apply | When `skill_proposal_auto_apply` is on (default), no LLM, idle-only: pending SKILL.md proposals older than `skill_proposal_auto_apply_after_hours` that pass `_validate_for_auto_apply` (size, confidence, skill text not an editor note — unwrapped when possible, no near-duplicate heading, no push past the 5,000-char prompt limit, at most 3 per skill per 30 days) are applied with a backup, up to `skill_proposal_max_auto_applies_per_day`; a log row in Activity lists them. See [../authoring/writing-skills.md](../authoring/writing-skills.md). |
| 13b″ | Stale skill proposal archive | Every cycle, no LLM: pending SKILL.md proposals older than 30 days become `archived` (`core/skills/proposals.py:archive_stale_skill_proposals`). |
| 13b′ | Review rollup | Every cycle, no LLM, read-only: count the pending skill proposals auto-apply refused (all of them when auto-apply is off) into the one coalescing `review.pending` bell row, which opens the Skills tab and resolves at zero (`core/skills/review.py`). |
| 13c | Skill-change → memory re-validation | Each enabled skill's `SKILL.md` + `scripts/` is content-hashed (`skill_content_hash:{name}`, baseline stamped silently on first sight, no LLM); when the hash changes — an applied proposal, an in-session agent edit, or a human edit on disk — memory entries mentioning the skill are cited into `memory_stale` Dream hypotheses (hash-guarded, capped 6/skill, deduped against pending, one skill per cycle) so a claim like "the script lacks a flag" gets re-judged by the Dream validator instead of silently contradicting the fixed skill. |
| 14 | Dream step | Idle-time introspection (`core/dream/`) — see [dream.md](dream.md). Only when `dream_enabled`. |
| 14b | Distillation coverage audit | When `distill_audit_enabled`: audit distillation coverage against one sampled raw transcript per run, under a daily budget; misses are counted in the cycle stats and written back to memory (`core/memory/audit.py`). |
| 17 | Fallback-burn watch | Pure store read, no LLM: when `fallback_model` served at least `fallback_burn_alert_share` (default 0.25) of the trailing 24h's tokens with at least `fallback_burn_min_tokens` (default 50000) of volume, one high-urgency notification per day names the share, the volume, and the compose-level `.env` fix. Encodes the 2026-08-19 silent-reroute incident (a dead primary key quietly billed every call to the paid fallback for days) as a standing check; watch-only, never touches routing, `share=0` disables it. |

Numbering has gaps because it is historical, not ordinal — an activity that is removed does not renumber the ones after it, so cross-references in code and logs stay valid. Activity 2b (a separate snooze-reflect pass) was removed and folded into Activity 13; Activities 12b (Candor maintenance), 15 (the adaptive layer's drain, tripwire and sweeps) and 16 (Telos) were removed in 3.2 with those add-ons.

Migration v32 converts every legacy `refined:{sid}` value (an ISO timestamp) to "the session's current max message id" — a one-time rewrite so nothing already graded re-refines on deploy; only future growth re-arms a session from then on. Refine's own attribution also widened in v3.1: `_identify_active_skill` used to see only explicit `load_skill` calls, so a scout-planned session that runs a skill's script directly never attributed its proposal to that skill; it now also matches `skills/<name>/` path references across the transcript and skill names named in the scout plan, validated against the registry so a stray path string can't misroute a proposal. Refine's evidence changed too: instead of only the transcript's last 8000 characters, it now extracts failing tool/job results chronologically (`Error` prefix, `state=failed`, tracebacks, non-zero `exit=`, deduplicated) paired with the assistant intent that preceded each, so a long session's failure-then-workaround arc survives even when it happened well before the tail.

In v3.3 refine reads tool calls in the flat shape Pernix stores (`{"id","name","arguments"}`); before that, `load_skill` detection and the tool summary were silently empty on real sessions. Repl exceptions (`FAILED: XError`, a bare `File "<cell>"` traceback) count as failures. The prompt also gets the code of calls that worked, and a proposal's fenced code may only call names a successful repl/bash call made (`_ungrounded_calls`); otherwise the code is cut, the prose kept, and confidence capped at 0.5, so it waits for review instead of auto-applying. A session that grew only by a grade row or a thanks turn (`core/acks.py:trivial_delta_reason`) is skipped without an LLM call, and distill applies the same rule to its own delta. A skill too full for a proposal to apply raises one `skills.saturated` notice per blocked proposal.

A cycle walks the ladder with bounded expensive memory work. Consolidation,
dedup and rerouting each have a 60-second activity limit; splitting has 120
seconds. Activity failures mark the cycle `partial` and allow later work to run.
Consolidation scans above 64 files save a filename-pair cursor (at most 2,000
pairs or 10 seconds per batch); rerouting saves a file/entry cursor (200 settled
entries or 10 seconds). Candidate discovery is bounded; original entries still
undergo merge validation. Failed split revisions back off from 30 minutes to
24 hours, shrink batches and allow other files to progress.

Two things can end the whole cycle early:

- **User activity.** A new prompt, cron fire, or shutdown sets the cycle's cancel event, which aborts even in-flight LLM awaits. Resumable scans preserve progress for a later cycle; other interrupted activities retry according to their own state.
- **The hang backstop.** `snooze_max_cycle_seconds` (default 900) is runaway protection, not a budget — it only fires if an activity genuinely hangs. Local (Ollama) background models get 4x headroom, since slow local inference is normal there, not a hang.

Cycle stats expose `active_rung`, `rung_durations_ms`, `rung_failures`,
`last_outcome`, `degraded` and `last_successful_cycle`. A normal completed cycle
clears degraded status; a yield does not erase an earlier unresolved failure.
See [operations.md](../operations.md) for health, logs and verification.

### Cooperative scheduling

Snooze checks `idle_minutes` against `snooze_cooldown_minutes` (default 5). A session that just went idle won't trigger Snooze immediately — there's a cooldown so you don't get housekeeping running 30 seconds after every chat. Cycles also skip entirely when nothing happened since the last one — no activity, no work to review.

When a new session starts mid-cycle, Snooze yields immediately: the cancel event aborts the in-flight activity (including a pending LLM call), workers retain their own cancellation signal permanently, and later cycles resume eligible work without reviving old worker threads. Your work always wins.

For debugging, a localhost-only `POST /api/admin/snooze-cycle` triggers a cycle on demand, skipping the cadence and cooldown checks (but never the real gates — active sessions still refuse it). It also returns an `idle_blockers()` diagnostic explaining why a cycle *wouldn't* run.

### The cluster threshold

`CLUSTER_THRESHOLD` (0.55, a constant in `core/memory/consolidate.py`; see [limits.md](limits.md)) controls how aggressive consolidation is. Two memory entries with a pair-similarity score above this threshold get clustered. Lower values = more aggressive merging (smaller, fewer files); higher values = more conservative (more files, less merging).

If you find your memory store getting cluttered with similar-but-not-quite-duplicate entries, try lowering this. If you find consolidation merging things that should stay separate, raise it.

### Disabling Snooze

`snooze_enabled = false` shuts it off. The memory-index health check (one of the things Snooze keeps fresh) can be run manually:

```bash
curl -X POST http://localhost:8090/api/memory/maintenance
```

This checks the FTS5 index against the markdown files and reindexes if stale. The LLM-backed tasks (dedup, consolidation, profile extraction) only run inside Snooze cycles.

---

## How turn close and Snooze interact

- Turn close writes a post-mortem per finished turn; distillation writes lessons from evidenced tool failures.
- Snooze folds post-mortems into the tool reliability counters and keeps the memory store tidy.
- The next time scout reads memory, lessons from prior failures may surface — as pitfalls in its report or as a hint on a matching tool error.

This is the slow feedback loop. You won't see it move the needle on a single turn; over weeks it does.

---

## Observability

- **Retries** are emitted as `reflect.retry`, `check.exhausted` and `check.circuit_breaker` SSE events (the last two were `reflect.exhausted` and `reflect.circuit_breaker` before 3.5.2; the client accepts both until 3.5.3). The UI's **State timeline** shows them inline with the turn.
- **Snooze cycle output** is logged to `data/logs/pernix.log`. Each cycle records what it ran and how long it took.
- **`POST /api/memory/maintenance`** runs the memory-index health check and returns the result inline.

If retries or snooze misbehave, those are the first places to look.
