# Upgrade Guide

Pernix tries hard to upgrade transparently — `git pull && pip install -r requirements.txt && python run.py` is the happy path, and DB migrations run automatically on startup. This page covers the cases where you need to do something extra.

For the full list of changes by date, see [changelog.md](changelog.md). For DB schema details, see `db/database.py:MIGRATIONS`.

---

## Upgrading to 3.5.2

Patch release, tagged as `v3.5.2`. **Back up `data/` first, and read the two
notes below before you restart.** Migrations **v49** to **v54** run on
startup, followed by a cleanup of files the removed features left behind (see
[Leftovers removed on upgrade](#leftovers-removed-on-upgrade)). Update `main`
(or check out `v3.5.2`) and restart; for Docker,
`docker compose up -d --build pernix`. No new dependencies.

- **Automatic Backup-model failover is now off.** Until 3.5.1 a call that
  failed on the Primary or Background model was answered by the Backup model
  (`fallback_model`) without being asked. From 3.5.2 that happens only when
  `auto_backup_failover` is on, and it is **off by default**. If your install
  relied on it, turn it on at **Settings → Providers & models → Model Roles →
  "Switch to the Backup Model Automatically When a Call Fails"**. With it
  off, a failed call is retried on the model that was asked for and then its
  error is shown. A slot-wait timeout never fails over, and the scout never
  calls the Backup model, whatever this says. Picking a model for a session
  or passing `fallback_model` to `call_model` works either way.
- **Copy out what you want to keep before you upgrade.** The first start on
  3.5.2 deletes `data/workspace/dreams/DREAM-*.md` (the periodic dream
  reports), `data/canaries/`, `data/eval/grader/` and `data/adaptive/`, and
  migration v54 drops the adaptive tables. None of it can be recovered
  afterward. Details are under
  [Leftovers removed on upgrade](#leftovers-removed-on-upgrade).
- **Dream was reworked.** It now looks only for contradictions and stale
  memory entries, reads memory only (no post-mortems, no Candor), and judges
  each finding once with a structured judge that must quote both entries.
  The loser of a confirmed contradiction is archived (restorable) instead of
  getting a corrective note. The periodic report, the deep RLM probe and
  counterfactual scout replays are gone. Migration v49 adds the evidence-key
  column that stops the same evidence being judged twice. Removed settings:
  `dream_validation_replays_per_day`, `dream_report_interval_days`,
  `dream_rlm_probe`, `dream_rlm_probe_interval_days`. See
  [internals/dream.md](internals/dream.md).
- **Credential-shaped text is masked in memory.** Every memory write masks
  keyword assignments with machine-made values, `user:pass@` URLs, bearer
  tokens, private-key blocks and common API-key prefixes. Dream's daily slot
  masks existing memory files in place. Workspace files and the sessions
  database are only scanned and reported by path or session id in one
  `dream.secrets_found` notice; they are never rewritten.
- **Daily workspace hygiene.** The 24-hour maintenance tier deletes kernel
  snapshots untouched for 30 days, ages out extra scratch folders, removes
  stale venvs nested in workspace projects, trims pip/uv caches past a cap,
  records the workspace size for the Storage tab, and rotates
  `data/.backups`. New settings: `workspace_scratch_dirs`,
  `workspace_scratch_retention_days`, `workspace_stale_venv_days`,
  `workspace_cache_max_mb`, `workspace_alert_gb`,
  `legacy_backups_auto_rotate`; `0` (or `false`) turns a rule off. The
  30-day kernel snapshot window is fixed, not a setting.
- **Harness fixes, no action needed.** A message you send to a parent that is
  waiting on workers runs at once, and a scheduled or worker message waits for
  the resume instead of interjecting. The worker-wait timeout measures the
  workers, not the parent, and an interjection no longer restarts it.
  Waiting for a free model slot is fair: the session served least recently
  goes first within a priority, and a background call is not starved by busy
  orchestrators. Timers (scout, RLM runs, worker waits) start when the slot
  is granted, so time spent queued no longer counts against them. One RLM run
  may be in flight per worker session (two elsewhere), and queue time is
  credited to the run's clock up to a ceiling. Spawned-but-unstarted and
  parked workers count against `max_concurrent_workers`, and a spawn that
  fails gives its slot back. A turn record now covers exactly one turn: it
  ends at the next real user message, and a resumed task's metrics leave out
  the turns that interjected. New settings: `reasoning_effort_tool_rounds`
  (effort for rounds after the first, empty = off), `view_prune_prior_turns`
  and `jobs_finish_notice`; `view_prune_pressure` default 0.5 to 0.4.

### Reflect grade, gates and canaries removed

- **No model grades turns any more.** Every finished turn writes one
  post-mortem from worker checks and how the agent loop ended
  (`reflect_mode='turn_close'`, `outcome_source='gate'`). A turn with nothing
  checked is `unchecked` (confidence 0, neither a win nor a loss). Thumbs stay
  message feedback and are no longer stamped onto post-mortems. Cancelled turns write none. A suspended turn is recorded by the turn that resumes it, and a turn with a message queued behind it is still recorded.
  Older post-mortem rows are kept as they are.
- **Retries** come only from a failing worker check, capped by
  `check_max_retries` and `check_max_retries_worker` (default 2; renamed,
  see "Renamed: check retries" below). The Settings card "Reflect" is now
  "Retries".
- **Lessons** are written by memory distillation, one per tool failure whose
  evidence is verbatim in the transcript.
- **Gone:** deferred and next-message grading, the debrief, user
  observations, reflect notifications, the nightly grader hold-out
  (`data/eval/grader/` and the Trust tab's hold-out figures), dream's
  post-mortem intake, the scout tool `search_post_mortems`, the
  `sessions.reflect_attention` and `sessions.reflect_followup` notice
  categories, per-model and skill win/loss counting from post-mortems (and
  scout's `[MODEL ROUTING INTEL]` brief), and the Trust tab's grader-agreement
  and outcome-source figures.
- **The Skills panel shows no use or failure counts.** They were counted from
  turn verdicts and stopped changing when the grade was removed. Migration
  v52 deletes the stored skill counters, and `GET /api/skills` no longer
  returns `performance`. Tool counts in the Tools panel are measured per call
  and are unchanged.
- **Per-session gates are gone:** the `add_gate`, `list_gates` and
  `remove_gate` tools, the turn-end gate hook, the `gates.done` event, the
  gate check in `goal_complete`, the gate runner and
  `GET /api/sessions/{id}/gates`. `goal_complete` now runs no checks.
  Migration v51 deletes the gate result rows the runner left in transcripts
  (`role='eval'`, kind `gate`); the chat view and the State timeline no
  longer draw them. In `GET /api/sessions/{id}/turns`, an `eval` item is now
  `{"attempt"}` with no `gates` list.
- **The canary suite is gone:** `core/canary/`, `data/canaries/`, the
  Self-checks and Trust tabs (the whole Self-tuning group of the Explorer),
  `/api/canary/*`, `/api/trust`, the `canary_status` tool, the deploy and
  model-swap sweeps, the `canary.*` notice categories and the `Self-check`
  session type in the sidebar legend. Migration v50 deletes every canary
  session with its messages, post-mortems and token usage, deletes the
  `canary.*` notices, and drops the `canary_runs` and `gates` tables. The
  worker-session, worker-manifest and dream-hypothesis retention sweeps
  that ran inside the canary cleanup now run on every snooze cycle.
- **Worker transcripts and busy parents.** A parent that is mid-turn,
  paused, waiting or recently active keeps its workers' transcripts, for at
  most 7 days past the 30-day transcript window. After that a worker is
  judged on its own (at rest and read, or idle past 180 days). The cap is
  fixed, not a setting.
- **The eval-retry loop is gone.** Nothing had requested an eval retry
  since the feature judge was removed in 3.2. The turn loop, the turn state,
  the `eval-retry` state transition and the client handlers for the
  `eval.*` events are removed. `GET /api/sessions/{id}/turns` no longer
  returns `eval_count`. The `session_state_log.eval_count` column stays
  (unused). Older log rows with an `eval-retry` reason still show in the
  State timeline, labelled "retry".
- **The old eval readers are gone too.** `GET /api/sessions/{id}/turns` no
  longer returns the `eval` list, and the browser no longer draws the eval
  card. Transcript rows with the `eval` role that an older version wrote
  stay in the database; they are not shown, not exported and never sent to
  the model. A script that reads `turn["eval"]` must stop expecting it.
- **`/turns` carries the worker-check results.** Each `reflect` entry has
  `mode` (`"checks"` for a deterministic check) and `checks` (files found,
  missing and pre-existing, size-budget misses, gates passed, flags; `null`
  on older rows). Each turn has `checks_apply`, true for worker sessions.
  The State timeline's Verify card shows them.
- **Long-active session alert.** Dream checks once an hour, without a model
  call, for sessions busy for more than 24 hours (or driven by a goal for
  that long). Each gets one notice: still working (a message, tool result,
  model call, state change, job output or worker activity in the last 2
  hours) or stale (none). At 3 days it becomes an interrupt. Categories:
  `sessions.long_active`, `sessions.long_active_stale`,
  `sessions.long_active_days`. Nothing is cancelled. Off with
  `dream_enabled`.
- **Own workspace pages over http/https.** `http_get`, `browse_web` and the
  `browser` tool answer `/workspace/...` and `/wsview/...` URLs on Pernix's
  own address from the files the server serves for that URL, never from a
  session's sandbox, and refuse anything outside the workspace.
- **Shell reads of documents** (`cat`, `head`, `tail`, `sed -n`, `less`, `bat`
  of a `*.md` file) get the same source-stamp note as `file_read`.
- **Removed settings** (ignored if still in `data/settings.json`; the four
  `dream_*` keys are listed above):
  `reflect_enabled`, `reflect_min_messages`,
  `reflect_nonpass_confidence_floor`, `reflect_full_transcript`,
  `reflect_emit_digest_on_pass`, `reflect_experience`,
  `reflect_deferred_normal`, `reflect_llm_retry`, `reflect_notify`,
  `reflect_json_mode`, `reflect_max_lessons`, `reflect_next_turn_grading`,
  `reflect_defer_idle_s`, `reflect_digest_max_chars_per_excerpt`,
  `reflect_retry_budget_cap_s`, `grader_holdout_enabled`,
  `grader_holdout_schedule`, `gates_enabled`, `canary_enabled`,
  `canaries_dir`, `canary_retention_days`, `canary_purge_after_days`.
  A `canary` key in `notify_tier_overrides` is dropped on the next save.

### Leftovers removed on upgrade

Nothing here needs a manual step. Every install gets the same cleanup at
its first start on the new version.

- **Migration v53** drops the `dream_reports` table (the index of the
  removed periodic dream report) and deletes the `snooze_state` keys that
  only removed features used: `dream_last_report`, `dream_last_probe`,
  `dream_pm_cursor`, `dream_mem_cursor`, `dream_replays:*` and
  `trust.grader_holdout`.
- **Migration v54** drops the four tables of the adaptive layer retired in
  3.2: `adaptive_entries`, `adaptive_events`, `adaptive_batches` and
  `adaptive_proposals`, with every row in them. They were kept as history
  until now. **This cannot be undone.** If you want a readable record of the
  rules that were live at retirement, export it before you upgrade (next
  item).
- **A cleanup at every start** (`core/upgrade_cleanup.py`) deletes the
  files those features left in the data folder, and logs each one as
  `Upgrade cleanup: removed ...`:
  - `data/canaries/`, the canary task folder, with any canary you wrote
    yourself. Copy it somewhere else before you upgrade if you want to keep
    one.
  - `data/workspace/.canary-serve/`, the canary run file server folder.
  - `data/eval/grader/`, the grader hold-out fixtures, and `data/eval/` if
    that leaves it empty.
  - `data/workspace/dreams/DREAM-*.md`, the periodic dream reports, and the
    `dreams/` folder if that leaves it empty. Other files in that folder are
    kept. Copy the reports out first if you want to keep them.
  - `data/adaptive/`, the adaptive layer's rendered rule file and any
    `ACTIVE-AT-RETIREMENT.md` export you wrote there. Copy the export
    somewhere else first if you want to keep it.

  It does nothing when none of these exist. A symlink at one of these
  paths is removed, not followed.
- **Job leftovers of deleted sessions are removed at start.** Until this
  version a deleted session left its background-job rows and their
  `data/workspace/.jobs/<id>/` log folders behind. Each start now deletes
  the rows of finished jobs whose session no longer exists and the log
  folders with no job or no session, and logs
  `Upgrade cleanup: orphan jobs: N row(s) and N log folder(s) of deleted
  sessions removed` the first time (later only when it removed something).
  Running jobs and the jobs of existing sessions, archived ones included,
  are kept. Copy a log out first if you want one from a session you already
  deleted.
- **`scripts/export_adaptive_entries.py` is removed.** It exported the
  adaptive entries that were live when the layer was retired in 3.2. If you
  never ran it and want that record, run the copy in the `v3.5.1` tag
  against your database **before** you upgrade, and write the result outside
  `data/adaptive/` (`--out <path>`). After the upgrade the tables it reads
  are gone.
- **Not removed:** `data/telos/` and `data/candor/` (yours to delete), and
  the `workflow_runs` table.

### Limits and timeouts

Read this if you run long tasks, workers or background jobs. Stop and a new
message always work, whatever a limit says. A goal can still carry its own
time and token budget.

- **The per-session time limit is gone.** `llm_session_timeout` and the
  clock behind it are removed (it was off by default). A saved non-zero
  value logs one warning at startup that points to goal time budgets, and
  the key is dropped at the next save. Waiting for a free model slot has no
  time limit.
- **Tool rounds are a progress check, not a cap.** After every
  `max_tool_rounds` rounds (default now 500, shown in Settings as "Progress
  check every (steps)") a turn that is still doing tool work, has no error,
  is not stuck and has no message waiting gets a fresh window. There is no
  count of renewals; `round_cap_auto_continue` is gone. One turn ends at
  5,000 rounds whatever happens.
- **Shell commands.** The default limit is 600 seconds and the agent may ask
  for up to 2 hours for one command (was 30 minutes). A change to
  `shell_timeout`, to an MCP server's call timeout or to the RLM run limit
  now takes effect on the next call, without a restart.
- **Background jobs have no default time limit** (was 2 hours). A job runs
  until it ends unless the agent asks for a limit, which may be up to 7
  days. Deleting a session now stops its jobs and its workers' jobs;
  archiving does not. A job stopped this way is recorded as `killed`, its
  log folder is removed with the session, and its row is kept for 24 hours.
  The automatic prunes of old worker, scheduled, RLM-view and dream-journal
  sessions stop jobs the same way.
- **Terminals have no lifetime limit** (was 4 hours). One is closed after 30
  minutes with no tool call and no output; a program that keeps printing
  stays open.
- **A parent waits up to 24 hours for its workers** (was 4 hours). The
  one-hour rule for a worker wave that shows no activity at all is
  unchanged.
- **RLM runs have one clock.** `rlm_timeout_seconds` (default now 3600)
  applies to every run; the separate, lower limit for a run started by a
  worker is gone. Time spent queued for a model slot is credited up to one
  more hour, so a run at the default can last 2 hours at most. The run stops
  at 500 root turns (a constant), sub-call concurrency follows the
  provider's request slots (at most 4), and a run ended by its clock is
  recorded as `timeout`, not `failed`.
- **Kernels.** The number of live kernels follows the worker limit
  (`max_concurrent_workers` + 2, at least 3). A kernel is only evicted at
  that cap when its session is idle, so a worker that is scouting,
  finishing or waiting keeps its variables.
- **The message queue per session holds 50** (was 10).

### Settings page

- **Advanced.** Limits and tuning values sit in an "Advanced" fold in each
  section. Searching opens a fold that holds a match.
- **"Changed from default"** beside the search box shows only the fields you
  have changed.
- **OpenAI-compatible models** can be added and removed in Settings, like
  the OpenRouter list.
- **Restart badges and locked fields come from the server**, so the page and
  the documentation name the same keys. Settings that need a restart: the
  network and TLS keys, `cors_origins`, the two executor pool sizes, the
  three "requests at once" fields, and the switches for goals, jobs,
  terminals, RLM, the session kernel, the browser and web search.

### Settings: version, new defaults, locks and errors

- **`settings.json` now carries `settings_version`.** The first start on
  3.5.2 migrates an older file once and writes it back, logging one
  `settings: <key> <old> -> <new>` line per changed key. Three defaults
  move: `max_tool_rounds` 50 → 500, `shell_timeout` 30 → 600 and
  `rlm_timeout_seconds` 900 → 3600. The rule is strict: a saved value that
  **equals the old default** takes the new default; any other saved value,
  higher or lower, was set by hand and is kept; a key missing from the file
  takes the new default. Nothing else in the file changes. To keep an old
  default on purpose, set it again in Settings after the upgrade.
- **`workspace_scratch_dirs` is empty for a fresh install.** It is not
  migrated: an existing install keeps the list it saved. Clearing it (or
  `embedding_fallback_model`) in Settings now survives a restart.
- **Three more keys are edit-locked:** `mcp_stdio_enabled`,
  `trust_local_requests` and `cors_origins`. To change one, edit
  `data/settings.json` and restart. The lock covers the settings API and
  the browser; it is not a sandbox against an agent with a shell.
- **`POST /api/settings` returns 400 on any invalid value** (out of range,
  unknown enum, wrong type, or a locked key) and applies nothing from that
  request; the 400 names each bad key and what it accepts. Until 3.5.1 most
  of these were dropped behind a 200. Scripts that post settings should
  check the status.
- **Higher ceilings:** `shell_timeout` 7200, `rlm_timeout_seconds` 14400,
  `rlm_max_subcalls` 5000, `max_tool_rounds` 5000, `browser_timeout` 600,
  `scout_timeout` 600.
- `GET /api/settings` no longer returns `vapid_private_key`.
- **The Web Push keys are edit-locked:** `vapid_private_key` and
  `vapid_public_key` are generated at first start and a POST that names
  either is a 400. Changing one would silently break push for every
  subscribed device. `vapid_subject` stays editable.

### Renamed: check retries

- **Settings.** `reflect_max_retries` is now `check_max_retries` and
  `reflect_max_retries_worker` is now `check_max_retries_worker`. A saved
  file with the old names keeps its values (a saved 0 still turns retries
  off); the next save writes the new names. A settings POST that uses an old
  name is saved under the new one. The old names are read until **3.5.3**,
  which removes the alias.
- **Retry reason and events.** The state-log reason for a check retry is
  now `check-retry` (was `reflect-retry`), and the SSE events
  `reflect.exhausted` and `reflect.circuit_breaker` are now
  `check.exhausted` and `check.circuit_breaker`. The server writes and sends
  only the new names; the state machine, the State timeline and the browser
  still accept the old ones, so older rows and records render. `GET
  /api/sessions/{id}/turns` sends `retry_count` and, until 3.5.3, the old
  `reflect_count`. The old names go in **3.5.3**.

### Settings removed: limits that became constants

44 settings are gone. Each was either a limit nobody tuned, now a
constant in code with the same value unless noted, or a limit that no longer
exists. The constants, their modules and what each one catches are listed in
[internals/limits.md](internals/limits.md). A removed key still in
`data/settings.json` is ignored on load and dropped from the file at the next
save; a cached browser that posts one is ignored too. Nothing to do.

The one value that changed for everyone: the per-session queue limit is now
50 messages (the old `max_pending_messages` default was 10).

| Removed setting | Now |
|---|---|
| `tool_timeout` | none: every tool has its own timeout; `bash` uses `shell_timeout` |
| `round_cap_auto_continue` | none: a healthy turn renews at each `max_tool_rounds` checkpoint up to `MAX_ROUNDS_PER_TURN` (5,000) |
| `max_pending_messages` | `MAX_PENDING_MESSAGES` = 50 (the old default was 10) |
| `rlm_worker_timeout_seconds` | none: a worker's run uses `rlm_timeout_seconds` like any other |
| `rlm_max_iterations` | `RLM_MAX_ITERATIONS` = 500 |
| `rlm_max_concurrent_subcalls` | `RLM_SUBCALL_CONCURRENCY_MAX` = 4, lowered to the sub-call provider's slots |
| `jobs_default_timeout_s` | `JOBS_DEFAULT_TIMEOUT_S` = 0 (no limit) |
| `jobs_max_timeout_s` | `JOBS_MAX_TIMEOUT_S` = 604,800 s (a week) |
| `jobs_status_max_wait_s` | `JOBS_STATUS_MAX_WAIT_S` = 600 s |
| `terminal_max_per_session` | `TERMINAL_MAX_PER_SESSION` = 4 |
| `terminal_idle_timeout_s` | `TERMINAL_IDLE_TIMEOUT_S` = 1,800 s; idle now means no call and no output |
| `terminal_max_lifetime_s` | none: a terminal has no lifetime cap |
| `kernel_max_concurrent` | derived: `max_concurrent_workers` + 2, at least 3 |
| `kernel_idle_seconds` | `KERNEL_IDLE_SECONDS` = 1,500 s |
| `kernel_snapshot_max_bytes` | `KERNEL_SNAPSHOT_MAX_BYTES` = 256 MiB |
| `kernel_rss_warn_bytes` | `KERNEL_RSS_WARN_BYTES` = 4 GiB |
| `kernel_snapshot_retention_days` | `KERNEL_SNAPSHOT_RETENTION_DAYS` = 30 |
| `large_result_bind_threshold` | `LARGE_RESULT_BIND_THRESHOLD` = 20,000 chars |
| `mcp_max_description_chars` | `MCP_MAX_DESCRIPTION_CHARS` = 1,024 |
| `view_prune_step` | `VIEW_PRUNE_STEP` = 0.35 |
| `thinking_shed_step` | `THINKING_SHED_STEP` = 0.35 |
| `thinking_echo_keep_rows` | `THINKING_ECHO_KEEP_ROWS` = 12 |
| `thinking_echo_max_chars` | `THINKING_ECHO_MAX_CHARS` = 120,000 |
| `max_inline_attach_bytes` | `MAX_INLINE_ATTACH_BYTES` = 32 MiB |
| `provider_quota_cooldown_s` | `PROVIDER_QUOTA_COOLDOWN_S` = 600 s |
| `model_price_refresh_hours` | `MODEL_PRICE_REFRESH_HOURS` = 24 |
| `browser_session_idle_s` | `SESSION_IDLE_S` = 900 s |
| `worker_session_retention_days` | `WORKER_SESSION_RETENTION_DAYS` = 30 |
| `worker_abandoned_after_days` | `WORKER_ABANDONED_AFTER_DAYS` = 180 |
| `worker_result_manifest_retention_days` | `WORKER_RESULT_MANIFEST_RETENTION_DAYS` = 365 |
| `memory_move_cooldown_days` | `MOVE_COOLDOWN_DAYS` = 7 |
| `memory_move_breaker` | `MOVE_BREAKER` = 3 (per 30 days) |
| `memory_reroute_high_cap` | `REROUTE_HIGH_CAP` = 50 |
| `memory_compact_files_per_cycle` | `COMPACT_FILES_PER_CYCLE` = 25 |
| `profile_alert_entries` | `PROFILE_ALERT_ENTRIES` = 2,500 |
| `profile_daily_cap` | `PROFILE_DAILY_CAP` = 15 |
| `profile_gate_cosine` | `PROFILE_GATE_COSINE` = 0.92 |
| `profile_cluster_cosine` | `PROFILE_CLUSTER_COSINE` = 0.89 |
| `distill_cap_asserted_prohibitions` | `CAP_ASSERTED_PROHIBITIONS` = on |
| `snooze_dedup_interval_days` | `DEDUP_INTERVAL_DAYS` = 7 |
| `snooze_consolidation_interval_hours` | `CONSOLIDATION_INTERVAL_HOURS` = 24 |
| `snooze_consolidation_cluster_threshold` | `CLUSTER_THRESHOLD` = 0.55 |
| `dream_max_pending` | `DREAM_MAX_PENDING` = 200 |
| `llm_session_timeout` | none: the session clock is gone (its default was already `0`, off). A saved non-zero value is logged once at start-up; to bound a long turn, give its goal a time budget |

## Upgrading to 3.5.1

Patch release, tagged as `v3.5.1`. No migrations. Update `main` (or check out
`v3.5.1`) and run `pip install -r requirements.txt` (caps `av` below 19); for
Docker, `docker compose up -d --build pernix`.

- **Price lookups.** With `model_price_auto_fetch` on (the default), Pernix
  reads the public OpenRouter models list once a day to price paid models
  (cached in `data/model_prices_cache.json`). Turn it off, or set prices in
  `model_prices`, on a machine that must not make that request.
- **Paid workers need a reason.** `spawn_worker` with a paid model needs
  `model_reason` (`stuck`, `capability` or `user_request`). Set
  `paid_worker_requires_reason` to `false` for the old behavior.
- **`await_workers` returns early.** A blocking wait returns on the first
  finished worker or a worker message. Set `await_return_on_first` to
  `false` if a scheduled job expects the wait-for-all behavior.
- **Corrections interrupt generation** after 10 s
  (`steer_interrupt_stream_after_s`, `0` = off).
- **Usage rows are kept** when you delete a normal session, for 400 days
  (`token_usage_retention_days`, `0` = forever).

## Upgrading to 3.5.0

Minor release, tagged as `v3.5.0`. Back up `data/` first, then update `main`
(or check out `v3.5.0`) and install the new dependencies:
`pip install -r requirements.txt` (adds `Pillow` and `pyte`). For Docker,
rebuild the image: `docker compose up -d --build pernix` (the image adds
`tesseract-ocr`). Open tabs pick up the new service worker on their next reload.

- **Migrations v46–v48** run on startup. v46 adds `messages.reasoning`, v47
  adds `sessions.reasoning_effort`, v48 adds `sessions.incognito_root` and
  `sessions.purging_at`. The memory database gains a `memory_moves` table.
- **Reflect no longer re-runs turns.** With `reflect_llm_retry` off (the
  default) reflect is a debrief in every session type, cron, worker and
  canary included: it records lessons and observations, and no verdict
  re-runs a turn. Gates still retry, and a worker that never wrote a named
  output file gets one retry. Set `reflect_llm_retry` to `true` for the old
  behavior. Reflect bell notifications are off too (`reflect_notify`).
- **`llm_session_timeout` now defaults to `0` (no cap).** A
  `data/settings.json` that already stores `1800` keeps it. Set it to `0`
  there or in Settings to let long batch turns run.
- **Opening Pernix by a DNS name.** The server now checks the Host header.
  In localhost mode a name other than `localhost` or an IP address gets a
  403 until you add its origin to `cors_origins` (for example
  `https://pernix.example.com:8090`). In network mode, loopback requests skip
  the token only for `localhost`, IP addresses and `cors_origins` hosts.
- **The agent's web tools reach less.** `http_get`, `browse_web` and
  `browser` reach this server only under `/workspace/`, in both modes. Every
  address that is not globally routable stays refused, now including
  100.64.0.0/10. A skill or prompt that fetched the local API or a LAN service
  with these tools should use `bash` (`curl`) instead.
- **Stricter shell checks.** The denylist now checks every command in a
  line, so a chained `ls; reboot` is refused. `rm -rf /tmp/<dir>` is
  refused: scratch files go to `data/workspace/tmp/` (the new `TMPDIR` for
  bash, jobs, terminals and gates), where entries untouched for
  `workspace_tmp_retention_days` (default 3) are deleted.
- **Workspace HTML pages** now redirect to a `/wsview/<grant>/…` link that
  expires after 1 hour. Bookmark the `/workspace/…` address, not the view
  link.
- **Two new tools, both `dangerous`:** `terminal` and `browser`. Turn them
  off with `terminal_enabled=false` (restart required) or
  `browser_enabled=false`.
- **ffmpeg** now also makes video thumbnails and H.264 copies in the
  Explorer. Without it a video shows an icon.
- **Embeddings-only Ollama?** Set `ollama_chat_enabled` to `false` so its
  chat models stay out of the model list.
- **New settings:** `reasoning_effort`, `reasoning_effort_background`,
  `image_max_edge`, `image_max_per_prompt`, `ollama_chat_enabled`,
  `shell_user_interrupt_after_s`, `terminal_enabled`,
  `terminal_max_per_session`, `terminal_idle_timeout_s`,
  `terminal_max_lifetime_s`, `browser_max_sessions`, `browser_session_idle_s`,
  `workspace_tmp_retention_days`, `reflect_llm_retry`, `reflect_notify`,
  `reflect_json_mode`, `reflect_max_lessons`, `worker_checks_enabled`,
  `worker_deliverable_retry`, `memory_move_cooldown_days`,
  `memory_move_breaker`, `memory_reroute_high_cap`,
  `memory_compact_files_per_cycle`, `lesson_hints_enabled`,
  `lesson_pitfalls_enabled`, `capability_map_enabled`, `profile_daily_cap`,
  `profile_gate_cosine`, `profile_cluster_cosine`,
  `profile_consolidation_enabled`, `profile_alert_entries`.

---

## Upgrading to 3.4.2

Patch release, tagged as `v3.4.2`. No migrations, settings or dependency
changes. Update `main` (or check out `v3.4.2`); for Docker, rebuild the image:
`docker compose up -d --build pernix`.

- **Reflect grading prompts are larger** on turns with long tool results: a
  result up to 40,000 chars is now shown whole. Grading time on a local model
  rises slightly on those turns; turns near the grading budget are cut as
  before.
- **search_web output is shorter**: its memory block is capped at 1,800
  chars. Use `recall()` for more memory, or `consult_memory=false` to skip it.

---

## Upgrading to 3.4.1

Documentation-only release, tagged as `v3.4.1`. Nothing to do beyond updating
`main` (or checking out `v3.4.1`).

---

## Upgrading to 3.4.0

Minor release, tagged as `v3.4.0`. No migrations and no settings changes.
Update `main` (or check out `v3.4.0`), then install the new dependency:
`pip install -r requirements.txt`. For Docker, rebuild the image:
`docker compose up -d --build pernix`.

- **Server.** With TLS on (`network_enabled`, the default for network
  installs), Pernix now serves with Granian and negotiates HTTP/2. Check it in
  devtools → Network → Protocol: `h2`. Nothing to configure.
- **Deprecation: uvicorn.** On plain HTTP Pernix still serves with uvicorn and
  logs `Serving with uvicorn is deprecated`. That fallback will be removed in
  a future release, and Pernix will serve every mode with Granian. To try it
  now, start with `--server granian` (or set `PERNIX_SERVER=granian`). To go
  back to uvicorn everywhere for now, use `--server uvicorn`.
- **Custom TLS keys.** Granian reads PKCS#8 keys only. A traditional
  `BEGIN RSA PRIVATE KEY` / `BEGIN EC PRIVATE KEY` file is converted on start
  to `<key>.pkcs8.pem` beside it (mode 0600). Encrypted keys are refused.
- **Access log.** Lines now come from `granian.access` and read
  `addr - "GET /path HTTP/2" 200 1.2ms`. The path no longer includes the query
  string. They still go to `data/logs/access.log`.
- **Reverse proxy in front?** If a proxy already terminates TLS and talks
  plain HTTP to Pernix, nothing changes: Pernix stays on uvicorn until you opt
  in with `--server granian`.

---

## Upgrading to 3.3.4

Patch release, tagged as `v3.3.4`. No migrations and no settings changes.
Update `main` (or check out `v3.3.4`) and restart. For Docker, rebuild the
image: `docker compose up -d --build pernix`.

- `GET /api/sessions` no longer returns `system_prompt` on each item. Read it
  from `GET /api/sessions/{id}` if a script of yours used it.

---

## Upgrading to 3.3.3

Patch release, tagged as `v3.3.3`. Web client only: no migrations and no
settings changes. Update `main` (or check out `v3.3.3`) and restart. For
Docker, rebuild the image: `docker compose up -d --build pernix`. Open tabs
pick up the new service worker on their next reload.

---

## Upgrading to 3.3.2

Patch release, tagged as `v3.3.2`. Web client only: no migrations and no
settings changes. Update `main` (or check out `v3.3.2`) and restart. For
Docker, rebuild the image: `docker compose up -d --build pernix`. Open tabs
pick up the new service worker on their next reload.

---

## Upgrading to 3.3.1

Patch release, tagged as `v3.3.1`. Web client only: no migrations and no
settings changes. Update `main` (or check out `v3.3.1`) and restart. For
Docker, rebuild the image: `docker compose up -d --build pernix`. Open tabs
pick up the new service worker on their next reload.

---

## Upgrading to 3.3.0

Minor release, tagged as `v3.3.0`. Back up `data/` first (see Backups below),
then update `main` (or check out `v3.3.0`) and restart. For Docker, pull the
new `docker-compose.yml` too and rebuild: `docker compose up -d --build pernix`.

- **Migration v45** runs on startup. It adds routing fields to token usage and
  a model-selection audit table, so a session's chosen model survives a restart.
  It also closes old "fallback model" alerts, which could not tell a real
  failover from a model you picked.
- **The scout runs once per session.** The new setting `scout_first_turn_only`
  (default `true`) runs the scout LLM on the first real message only. Later
  turns get a fast memory search with no LLM, and the tool list stays fixed for
  the session. The agent reaches other tools with `lookup` and `use_tool`. Set
  it to `false` to get the old scout on every turn.
- **`retry_worker` is gone.** A skill, `RULES.md` or scheduled prompt that
  names it should use `resume_worker` to keep a worker's work, or
  `spawn_worker` to start again. A failed worker's reply now shows its task.
- **Container stop time.** `docker-compose.yml` sets `stop_grace_period: 45s`
  so Pernix finishes its shutdown. A local override file keeps working.
- **Memory repair at first start.** If any memory file was archived while it
  still held live entries (a bug in the split sweep), the startup check
  reopens it and keeps exactly those entries live. It logs each file it
  repairs. No action needed.

---

## Upgrading to 3.2.1

Patch release, tagged as `v3.2.1`. No migrations and no settings changes.
Update `main` (or check out `v3.2.1`) and restart. For Docker, rebuild the
image: `docker compose up -d --build pernix`.

---

## Upgrading to 3.2

Version 3.2.0 is available on `main` and tagged as `v3.2.0`.
Review the [3.2 summary](changelog.md#v320--2026-10-04)
and [removed surfaces](#whats-gone-in-32) before updating prompts or integrations.

1. Make a complete backup generation with `python scripts/backup.py`. Preserve
   settings, secrets, skills and deployment overrides separately as described
   below; a database-only copy is not a complete installation backup.
2. Review your own skills, cron prompts and `RULES.md` for removed tools. Export
   historical adaptive entries if wanted. Save local edits to shipped canaries
   before restoring or replacing them; do not discard your only copy.
3. Update `main` (or check out `v3.2.0` for this exact release), update
   dependencies, and start Pernix. From 3.1, migrations v36–v44
   run automatically. **v44** adds the exact skill-application backup/revision
   journal; it cannot reconstruct missing associations for old applications.
4. For Docker, rebuild the image: `docker compose up -d --build pernix`. A pull
   alone does not replace baked application code. Preserve `.env`, data mounts
   and any local `docker-compose.override.yml`.
5. Check `/api/health`, session access and the maintenance diagnostics described
   in [operations.md](operations.md). Verify the expected launch settings and
   deployed commit/runtime files; the UI build ID alone is not a backend hash.

New skill applications expose **Recent skill changes** and recovery for an
interrupted apply. Rollback requires the exact saved backup and an unchanged
current revision. Undo newer proposals first; manually restore older,
unjournaled applications. Automatic canary-based skill rollback is removed.
Legacy detached jobs reconcile after startup, but unknown finish times remain
unknown. Daily compressed logging starts at upgrade; it cannot recover expired
history. Old numbered logs are preserved.

## The standard upgrade path

```bash
cd /path/to/pernix
git pull
source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

That's it for most upgrades. The DB migrates forward automatically. Settings, memory, sessions, skills, and certs are preserved.

**Take a backup first** — see below. It takes a second and it is the only thing standing between a bad upgrade and losing everything the agent has accumulated.

---

## Backups

### Do not `cp` the database

`data/sessions.db` runs in **WAL mode**. The newest committed transactions live in `data/sessions.db-wal` until a checkpoint folds them back into the main file, which happens on its own schedule (`wal_autocheckpoint=1000`, roughly every 4 MB of writes, plus an hourly checkpoint from the maintenance heartbeat). So while the server is running:

- `cp data/sessions.db backup.db` gives you a snapshot that is **missing every write since the last checkpoint**. It will open cleanly and look fine. That is the dangerous part.
- `cp -r data data.backup` is no better: it copies `sessions.db`, `-wal` and `-shm` at three different instants, and the checkpointer can rewrite all three in between. The result can be torn — a `-wal` that no longer matches its database.

Earlier versions of this page recommended `cp -r data data.backup`. That advice was wrong for a running server, and is corrected here.

Copying the whole `data/` tree **is** fine when Pernix is stopped. If the server is up, use the backup script.

### The backup script

```bash
python scripts/backup.py           # snapshot + rotate
python scripts/backup.py --keep 30 # retain more generations
python scripts/backup.py --json    # machine-readable, for your own cron
```

Snapshots land in `data/backups/`:

```
data/backups/sessions-20260807-031500.db     # the database
data/backups/memories-20260807-031500/       # the markdown corpus
data/backups/backup-20260807-031500.json     # the generation's manifest
```

The database snapshot is taken with SQLite's `VACUUM INTO`, which runs inside a read transaction and writes a fresh, fully-checkpointed database file. It is consistent by construction and safe to take while the server is serving traffic. The result is an ordinary SQLite file: open it with `sqlite3`, copy it anywhere, restore it by putting it back.

Those three files are one **generation**, and a generation is published all at once. The run builds it in a hidden `data/backups/.staging-<stamp>/` directory, checks the snapshot really is a readable SQLite database (`PRAGMA quick_check`), copies the corpus, writes the manifest, and only then renames the pieces into place — the database **last**. So `sessions-<stamp>.db` existing is the guarantee that everything else beside it is finished: a run killed by a full disk leaves nothing that freshness, the ledger, retention or a restore will treat as a backup, and the next hourly check simply takes it again. A `.staging-*` directory left by a crash is swept on a later run. Snapshots from older versions have no manifest and are still recognized as backups, exactly as before.

What a generation does *not* promise is a single instant across both stores. The database snapshot is transactionally consistent on its own; the markdown corpus is copied immediately afterwards, so a memory written in between is in the corpus and not in the database. Publication makes a generation whole, not instantaneous.

Pernix also runs this automatically. `maintenance.py`'s 24-hour tier calls the same function, **first** in that tier — before the memory health check and the retention prunes, so the snapshot is the one that can undo a bad sweep. Retention is `backup_keep_count` (Settings, default **7**, clamped to 0–90). Setting it to `0` disables the scheduled backup; the CLI still works.

### What is and isn't in a backup

| Path | Backed up | Why |
|---|---|---|
| `data/sessions.db` | ✅ | Sessions, messages, goals, cron, adaptive/canary state. Irreplaceable. |
| `data/memories/**/*.md` | ✅ | The memory corpus. Markdown is the source of truth. |
| `data/memories/_index.db` | ❌ | FTS5 + vector index, derived from the markdown. The memory store's health check rebuilds it. |
| `data/workspace/` | ❌ | Agent scratch space, reproducible, and potentially huge (it can hold a venv). |
| `data/settings.json`, `.env`, `data/certs/` | ❌ | Configuration, not accumulated state — and the files holding your auth token and API keys. A rotating plaintext copy of your secrets next to the database is a liability. Back these up deliberately, wherever you keep secrets. |

`data/skills/` and `data/agent/` are also not included: they are hand-authored files you should be keeping in version control alongside your other configuration.

### Restoring

With the server **stopped**:

```bash
# 1. Move the live database aside rather than deleting it.
mv data/sessions.db data/sessions.db.broken
rm -f data/sessions.db-wal data/sessions.db-shm   # they belong to the old DB

# 2. Put the snapshot in place.
cp data/backups/sessions-20260807-031500.db data/sessions.db

# 3. Restore the matching memory corpus (same timestamp — they are a pair).
rm -rf data/memories && mkdir -p data/memories
cp -r data/backups/memories-20260807-031500/. data/memories/

# 4. Start. The FTS index rebuilds itself; migrations run if the snapshot is older.
python run.py
```

Deleting the stale `-wal`/`-shm` files in step 1 matters: leaving them next to a *different* database is how a restore turns into corruption.

Restoring a snapshot taken by an **older** Pernix is fine — migrations run forward on startup. Restoring one taken by a **newer** Pernix into older code is not; see the downgrade note below.

---

## DB migrations

The schema is at v44. Migrations run sequentially at startup based on the version stored in the `schema_meta` table (`key='schema_version'` — not the SQLite `user_version` pragma). Each migration is forward-only — there's no automatic downgrade.

If you ever need to downgrade Pernix to an older version (and therefore an older schema), the safe path is:

1. Take a snapshot: `python scripts/backup.py`.
2. Check out the older Pernix code.
3. **Use a fresh `data/` directory** with the older code, or restore from a backup taken at that version. Don't try to run an older Pernix against a newer DB.

Running newer Pernix against an older DB is fine — that's just a normal upgrade.

---

## Breaking changes worth knowing about

These are the upgrade points where something the user might have set up needs attention. Each is dated.

### What's gone in 3.2

3.2 retires self-improvement systems that ran every day on the reference box without a measurable benefit (the evidence and decisions are in [dev/surface-prune-plan-2026-10.md](dev/surface-prune-plan-2026-10.md)). Retired tables are retained. The retirement migration is data-only v43; the full 3.2 branch also includes earlier migrations and the v44 skill-application journal described above.

- **Telos** (the operational question loop) is gone: the `telos_status` and `telos_ask` tools, `/api/telos/*`, the Explorer's Self-tuning → Goals tab, the Settings section, snooze Activity 16, the daily slow-loop job, the post-task hook and the `[TELOS]` line in the agent's current-state block. Every `telos_*` setting is removed; an old `data/settings.json` that still carries them loads fine (unknown keys are ignored). `data/telos/` is no longer read or written; move it aside or delete it. Old adaptive entries with `source: telos` stay in the (now retired) adaptive tables until migration v54 drops those tables.
- **Candor** (calibrated operational memory) is gone: the `predict_reliability`, `why_reliability` and `reliability_questions` tools, scout's `[OPERATIONAL INTEL]` brief, turn-end and memory-store emission, snooze Activity 12b and its adaptive routing-hint producer, dream's Candor evidence and `tool_pattern` hypotheses (a pending one expires with `method: candor_retired`), and the vendored wheel (`vendor/` is gone; `pip install -r requirements.txt` no longer installs `candor`). `http_get` no longer refuses domains with a poor logged fetch rate, and its `force` argument is gone (an old call that passes it still works; the argument is dropped). Settings removed: `candor_enabled`, `candor_scout_brief`, `candor_max_obs_per_turn`, `candor_store_dir`, `fetch_routing_enabled`, `fetch_routing_min_obs`, `fetch_routing_threshold`. `data/candor/` is no longer read or written; move it aside or delete it. Per-tool success and failure logging is unchanged: tool-message metadata, `post_mortems.tool_summary` and the scout's tool signals never went through Candor.
- **The adaptive layer** (machine-written routing hints, prompt notes and policies, their proposal queue, trials and tripwire) is gone: `core/adaptive/`, `/api/adaptive/*`, the `adaptive_note`, `adaptive_proposals` and `adaptive_proposal_decide` tools, the Explorer's Self-tuning → Learning tab, the Settings section, snooze Activity 15, scout's routing hints and `search_adaptive` tool, reflect's `cited_policies`, refine's `adaptive_edits`, the canary post-batch probe, and the `adaptive.*` notice categories. Removed settings: every `adaptive_*` key, plus `canary_baseline_runs`, `canary_regression_delta` and `canary_post_batch_max` (stale keys in `data/settings.json` are ignored; a saved `adaptive` notification-tier override is dropped on the next save). **Before you upgrade**, if you want a readable record of the rules that were live, run `python scripts/export_adaptive_entries.py` (it writes `data/adaptive/ACTIVE-AT-RETIREMENT.md`; raw SQLite only, so it also works after the upgrade to 3.2). The script ships with 3.2 through 3.5.1 and was removed after that; take it from the `v3.5.1` tag if you still need it, and run it before you move past 3.5.1. The `adaptive_entries`, `adaptive_events`, `adaptive_batches` and `adaptive_proposals` tables and rows stay as history through 3.5.1 (a later migration, **v54**, drops them; see [Leftovers removed on upgrade](#leftovers-removed-on-upgrade)); data-only migration **v43** resolves any open `adaptive.*` bell row. What changes in behavior: Dream's validated contradiction and stale-memory findings still write their memory corrections (now directly, no proposal), while its tool-pattern and lesson findings are report-only; refine no longer proposes canaries at all (see **Canaries** below); the "N proposals wait for your decision" bell item counts skill proposals only and opens the Skills tab; `/api/trust` no longer returns `entries` or `trials`. (The canary suite was removed later.)
- **Toolmaker.** `create_tool`, `update_tool`, `list_custom_tools` and `restore_tool_packages` are removed. Leftover agent-written tool files (`core/tools/builtin/custom_*.py`, gitignored, so a pull leaves them in place) are **not loaded**: the server logs `legacy custom tool <name> ignored` and skips each one. Delete them when convenient. `install_package` still exists.
- **Skillmaker.** The six skill-authoring tools are removed. Skills are files: edit them in Explorer → Capabilities → Skills, or let the agent write `data/skills/<name>/SKILL.md` with `bash`. Your existing skills load as before.
- **Planning and feature evaluation.** `add_feature`, `mark_feature_passed`, `list_features` and `evaluate` are removed, along with the `eval_auto` hook. `data/registry.json` is no longer read or written; delete it if you like (`--rebuild` still cleans it up).
- **Heartbeats.** The heartbeat tools, the `/api/sessions/{id}/heartbeat` endpoints and `heartbeats_enabled` are removed. Heartbeat entries in `data/cron_jobs.json` are dropped and the file rewritten on the first start; your cron jobs are kept.
- **Stale settings are ignored.** `eval_auto`, `eval_threshold`, `eval_max_retries`, `eval_browser_verify`, `plan_review_timeout` and `heartbeats_enabled` may remain in `data/settings.json`; `Settings.load()` ignores unknown keys, and the next save drops them.
- **Your own `RULES.md`.** The shipped `data/agent/RULES.md` no longer mentions `create_tool` or `restore_tool_packages`, but a deployment with an edited copy may still tell the agent to use them. Remove those lines; the agent gets a "not found" hint if it tries.
- **`/api/health`** no longer reports `database.artifacts`.
- **Canaries** are change-driven, small and hand-curated. They run after a deploy (one sweep, 15 minutes after boot; restarts inside that window replace it), after a model swap, or when you press Run / Run all — there is no nightly heartbeat. Gone: the suite's self-growth (refine's canary proposals, auto-admission, vetting), its auto-maintenance (snooze Activity 12d: promotion, flap tagging, parking, one-off probe retirement, suite-health alerts, the maintenance summary), the 90-day staleness nudge, the skill-change targeted sweep (and with it the skill `verify:` sync), `PATCH /api/canary/{name}` (park/unpark), the agent's `canary_run` tool (`canary_status` stays), and the notices `canary.parked`, `canary.probe_retired`, `canary.suite_chronic`, `canary.suite_unhealthy`, `canary.maintenance`, `canary.auto_admitted`, `canary.stale` and `canary.contaminated`. A full sweep now posts one notice: `canary.sweep_failed` (a quiet bell item) when a canary gate-failed, else `canary.sweep_result` in Activity. A contaminated run is still recorded (`outcome='contaminated'`) and no longer notifies; its path heuristic is narrowed. Removed settings: `canary_schedule`, `canary_heartbeat_per_night`, `canary_auto_admit`, `canary_auto_maintain`, `canary_vetting_runs`, `canary_park_after_passes`, `canary_max_suite` (stale keys are ignored). Kept: `canary_enabled`, `canaries_dir`, `canary_retention_days`, `canary_purge_after_days` (retention now drains `.retired/`). The shipped suite is four canaries — `gen-file-create`, `gen-json-transform`, `link-digest` (a served page fetched with `http_get`) and `youtube-captions-digest` (needs the `youtube-whisper` skill in `data/skills/`; without it the run is a gate_fail). **On upgrade:** the eight removed seeds are deleted by the pull; if your copy of `data/canaries/` carries local edits (`parked: true` on the seeds), save those edits outside the checkout before running `git restore -- data/canaries` to restore the tracked definitions. Untracked canaries you or the old auto-admission added (including managed `skill--*` ones) still load and run in Run all — retire the ones you do not want with `DELETE /api/canary/{name}`. `parked`, `max_runs` and `expires` keys still parse and are ignored. New CANARY.md keys: `serve:` (seed files served from `/workspace/.canary-serve/<token>/` for one run, with `{{SERVE_BASE}}` in the prompt and gates) and `tools:` (only `http_get` / `browse_web`). `http_get` to Pernix's own https host:port now verifies against Pernix's own certificate instead of failing.
- **Skill self-healing: auto-apply now has checks.** Refine's SKILL.md proposals still apply themselves by default (`skill_proposal_auto_apply`, new, on), after the same 24-hour wait and 5-per-day cap, but only when they pass new checks: at most 1,500 characters, written as skill text (a note to an editor is unwrapped to the text inside, or refused), no near-copy of an existing heading, no push past the 5,000-character prompt limit, and at most 3 per skill per 30 days. A refused proposal waits in Explorer → Capabilities → Skills and is archived after 30 days — on an existing install the first cycle after upgrade may archive a backlog at once. Gone: the verify-canary automatic rollback and `core/canary/skill_verify.py` (a `verify:` block in SKILL.md is ignored), reflect's stuck-mode trial hints and the banner's trial tally, the setting `skill_proposal_auto_rollback`, and the notices `skills.auto_rolled_back` and `skills.verify_unsafe`. Rollback is manual: Roll back in the Skills tab. If an earlier auto-apply bloated a skill, its pre-apply copies are in `data/skill_backups/<skill>/`.
- **Scout plans in one round by default** (`scout_max_rounds = 1`, new). Scout answers from its preloaded baseline and is offered only `submit_report`, which cuts the wait before a turn starts. Set `scout_max_rounds` (up to 6, Settings → Agent → **Scout Rounds**) to give it back its search tools and revision loop. The `scout.done` event carries a new `fallback_reason` field.

### 2026-09-03 — v3.1.0

Migrations **v30–v35** ship with this release and run automatically: v30 adds `canary_runs.outcome`/`error` (separates timeout/error/noop from real gate failures); v31 adds `sessions.model_override` + `sessions.worker_kind` (a worker's pinned model and typed kind now survive a restart or idle reap); v32 converts the `refined:{sid}` snooze watermark from an ISO timestamp to a message-id high-water mark (refine can revisit a session that grew after its first pass instead of grading it once and never again — nothing re-processes on deploy); v33 adds the `spaces` table + `sessions.space_id`; v34 adds `sessions.archived_at`; v35 adds `space_suggestions`. Nothing to do for any of them.

Several behaviors are **on by default** and worth knowing:

- **The MCP client** (`mcp_enabled = true`): fully inert with zero servers configured — adding one in Explorer → Capabilities → Servers (MCP), or Settings → Integrations, is the opt-in. Set `mcp_enabled = false` if you'd rather the machinery not run at all.
- **Daily archive sweep** (`session_archive_idle_days = 30`): a plain chat idle for 30+ days is archived, not deleted — it leaves the sidebar, keeps every message, and reopens read-only with a Restore control. Pinned chats are exempt from the sweep; chats inside a space are archived by it same as any other, but `session_delete_archived_days = 0` (the default) means nothing archived is ever hard-deleted, space chats included. Raise `session_archive_idle_days`, or set `session_delete_archived_days` if you actually want old archives purged.
- **Forced follow-up nudge** (`forced_followup_enabled = true`): a turn that ends with a stated-but-undone intent and no tool calls (e.g. "Next, I'll update the settings file.") gets one bounded in-turn nudge instead of just ending — narrowly scoped, so trailing questions and courtesy closers never trigger it. Set `forced_followup_max_per_turn = 0` to disable.
- **Turn ledger** (`turn_ledger_enabled = true`): every turn's context now opens with a terse `[SINCE YOUR LAST TURN]` block — finished background work, a deferred reflect verdict that landed after the fact, canary regressions, restarts. Informational only; nothing to configure.

**Removed agent tools:** `get_tool_schema`, `delete_skill`, and `list_skills` — a ten-week usage audit found zero calls to any of them. Use `discover_tools` instead of `get_tool_schema` (it now injects full schemas directly); use the Explorer's skill delete action instead of `delete_skill` (skill deletion stays a human action); `discover_skills` already covers what `list_skills` did. If a skill or cron job prompt of yours calls one of these by name, rewrite it.

**`mobile.css` is gone**, replaced by `compact.css` (width-based rules) and `touch.css` (pointer-based rules), each gated on its own `<link media>`. If you maintain custom CSS or JS against the old file or the `isMobile()` helper, retarget it — `isMobile()` is gone in favor of `isCompact()` / `isTouch()`. See [internals/web-client.md](internals/web-client.md).

**The timeline's Graph tab is now Map** — the same state-machine diagram, hand-drawn as inline SVG instead of Mermaid (which is removed entirely, 3.3 MB off the page). It's a client-side tab rename with no setting or API behind it, so there's nothing to reconfigure.

**`canary_park_after_passes` replaces `canary_retire_after_passes`.** If you had customized the old setting, it is not migrated — a hand-saved value under the old name is silently ignored and the new one reverts to its default (25). Re-set it under the new name if you rely on a non-default value.

**Telos loses its goal-DAG half** (ordo/binding/hevel/reconcile/discharge) — a no-op removal if you don't run `telos_enabled` (off by default). If you do: `GET /api/telos/goals` is gone, and old `data/telos/ledgers/first_person/` directories on disk are inert and safe to delete by hand.

### 2026-08-26 — v3.0.0

This is the release where everything since v2.9.0 lands under one tag — including every dated entry below down to 2026-07. Migrations **v27–v29** ship with it and run automatically: v27 adds the `jobs` table, v28 makes answered questions an audit trail (`answer`/`answered_at` columns; rows are kept instead of deleted), v29 adds `rlm_runs.surfaced_at` (history backfilled). Nothing to do for any of them.

Two behavior changes are **on by default** and worth knowing:

- **Background jobs** (`jobs_enabled = true`): the agent gains `job_start` / `job_status` / `job_tail` / `job_kill` for detached long-running compute. Set `jobs_enabled = false` if you don't want the tools registered (restart required).
- **Round-cap auto-continuation** (`round_cap_auto_continue = 1`): a turn that exhausts `max_tool_rounds` while healthy (tools ran, no errors, no stuck spiral) gets one fresh round budget with a transcript notice. Set to `0` to restore the hard stop.

Smaller notes: `view_image` is a new safe tool (vision models only); the settings ceilings for `max_tool_rounds` and `rlm_max_iterations` rose to 1000 (defaults unchanged); a provider that 403s on an exhausted quota is excluded from failover for `provider_quota_cooldown_s` (default 600s).

### 2026-08-12 — The workflow engine was removed

**What's gone.** `run_workflow` and `cancel_workflow`, the `get_workflow_schema` / `create_workflow` / `discover_workflows` / `delete_workflow` / `validate_workflow` tools, the whole `/api/workflows` route family, the Workflows tab in the Explorer, the `workflows_dir` setting, and `WORKFLOW.md` parsing. Seven agent-facing tools in total — the boot line drops from 90 registered to 83 (builtin 35 → 30, extensions 55 → 53).

**Why.** It was never used. Not "rarely" — never: across the full message history of the reference deployment, from first boot to removal, `run_workflow` was called zero times, `create_workflow` zero times, `discover_workflows` zero times, and the `workflow_runs` table never held a single row. Six workflows sat parsed and registered at every boot for two months and not one ever ran. That is not a discoverability problem you fix with better prompting — the tool was in the agent's list the entire time.

The structural reason is that a workflow is a step graph you have to declare *before* the work starts, which is the one assumption an LLM agent lets you drop. Every capability built after it — goals, gates, heartbeats, worker specs — moved the other way, toward deciding the next step from what the last step actually returned. A declared graph cannot do that; when a step surprised it, its only options were retry, skip, or halt. Meanwhile it cost ~2,000 lines of dedicated code, a 1,400-line test file, and workflow-shaped conditionals threaded through `reflect.py`, `scout/runner.py`, `context/compiler.py`, `snooze.py` and `retention.py` — files you touch for unrelated reasons and had to reason around every time.

**How to do the same thing.** The capability is not gone, only the declarative wrapper around it:

| You want | Do this |
|---|---|
| A reusable multi-step procedure | Write it as a **skill** (`data/skills/<name>/SKILL.md`) whose instructions list the steps in order. This is the durable, shareable artifact — same role `WORKFLOW.md` played, but the agent can deviate when a step surprises it. |
| Steps that must not pollute the main context | `spawn_worker(task, ...)` per step. Each worker gets its own context and its own scout, exactly as workflow steps did. |
| Steps that can run at the same time | Spawn them together and collect with `await_workers`. That is precisely what a workflow "wave" was. |
| Data passed between steps | Have each step write its output to the workspace and give the next step the path — the same `output_file` discipline, without the manifest. |
| A step on a stronger model | `spawn_worker(model=...)`, or a worker spec. This replaces per-step `model:`. |
| Hard pass/fail between steps | **Gates** — deterministic shell checks reflect cannot overrule. Stricter than the old per-step reflect verdict. |
| Run the whole thing on a schedule | `schedule_job` with a prompt that names the skill and its steps. Cron jobs that previously called `run_workflow` need their prompt rewritten this way. |
| A long autonomous run with a budget | **Goals** — persistent objectives with continuation and token budgets. |

**What you need to do on upgrade.** Three things, all small:

1. **Rewrite any cron job whose prompt calls `run_workflow`.** It will now fail as an unknown tool. Point the prompt at a skill instead. Check with: `grep -l run_workflow data/cron_jobs.json`.
2. **Update any skill that references the workflow tools by name.** Same failure mode.
3. **Re-point saved API calls** from `/api/workflows/proposals*` to `/api/skills/proposals*` (see below).

**Your data is untouched.** `data/workflows/` is left exactly as it is — nothing reads it any more, so you can keep the `WORKFLOW.md` files as reference while you convert them into skills, or delete the directory. Delete it whenever you like; nothing depends on it.

**No migration ran.** The `workflow_runs` table and the `workflow_name` / `run_id` columns on `skill_improvement_proposals` are still there — migrations are forward-only, so dropping them would be the one genuinely irreversible part of this change. They are simply never written now (new proposals store `NULL`), and historical rows stay readable.

**One feature moved rather than died.** Skill-improvement proposals — reflect and refine noticing that a skill under-performed, and offering a `SKILL.md` edit for you to review — were served from the workflows router and applied by `core/workflows/apply.py`, but had nothing to do with workflows beyond sharing a module. They now live where they belong:

| Old | New |
|---|---|
| `GET /api/workflows/proposals` | `GET /api/skills/proposals` |
| `POST /api/workflows/proposals/{id}/approve` | `POST /api/skills/proposals/{id}/approve` |
| `POST /api/workflows/proposals/{id}/reject` | `POST /api/skills/proposals/{id}/reject` |
| `POST /api/workflows/proposals/{id}/apply` | `POST /api/skills/proposals/{id}/apply` |

The Explorer's Capabilities → Skills tab already points at the new paths; only external callers need updating.

### 2026-08-07 — Scheduled backups; one-active-goal index (migration v26)

**Backups now happen on their own.** The 24-hour maintenance tier takes a `VACUUM INTO` snapshot plus a copy of the memory corpus into `data/backups/`, keeping `backup_keep_count` generations (default 7). Nothing to do on upgrade; set `backup_keep_count = 0` to turn it off. `python scripts/backup.py` does the same on demand. See [Backups](#backups) above — in particular, stop using `cp` on a running server.

**Migration v26 makes "one active goal per session" real.** v23 documented the invariant but shipped a non-unique index, and the accessor's check could be raced. v26 adds a partial unique index on `session_goals(session_id)` over the live statuses. If your database somehow accumulated duplicate active goals for one session, the migration retires the older ones to `status='error'` (the highest id per session — the one `get_active_goal` was already returning — is kept) before creating the index. Nothing to do; goal budgets that were split across duplicate rows will now read from one goal.

### 2026-08-07 — Three model roles; `schedule_workflow` removed

**Model roles collapsed from six to three.** `scout_model`, `reflect_model`, `critical_model`, `rlm_root_model` and `rlm_sub_model` no longer exist. Everything is now one of:

| Role | Setting | Covers |
|---|---|---|
| Primary | `llm_model` | agent turns + compaction, reflect, eval, RLM root |
| Background | `background_model` | scout, titles, distill, snooze, dream, RLM sub-calls |
| Backup | `fallback_model` | any Primary or Background call that fails (from 3.5.2, only with `auto_backup_failover` on) |

**What to do:** if you had a distinct `scout_model`, copy it to `background_model` before or after upgrading. Everything else folds into `llm_model` and needs no action. Stale keys left in `data/settings.json` are ignored rather than erroring, so an un-migrated file still boots — it just runs scout on your Primary model until you set `background_model`. Nothing in the UI references the removed keys any more.

Backup failover also got more useful: it now allows a **different model on the same provider**. An Ollama-primary / Ollama-backup configuration previously had no failover at all, because failover required crossing providers.

**`schedule_workflow` was deleted.** The tool was a thin scheduling wrapper whose metadata never persisted. Schedule a workflow the same way you schedule anything else: `schedule_job` with a prompt that runs the workflow. Existing cron jobs are unaffected — only the tool is gone. If a skill of yours calls `schedule_workflow` by name, update it.

Two smaller defaults changed: `max_tool_rounds` is now **50** (was 10 — low enough that ordinary long tasks tripped the ceiling and had to be papered over by goal continuations), and view pruning is now budget-gated rather than unconditional (`view_prune_pressure`, `view_prune_keep_recent`, `view_prune_min_chars`). Neither needs action.

### 2026-08 — Autonomy, canary suite, adaptive layer (migrations v21–v25)

Nothing to do on upgrade: migrations v21–v25 run automatically at startup — v21 adds `cron_runs.fire_time` (claim-before-deliver scheduling), v22 the `gates` table, v23 `session_goals` plus `token_usage.goal_id`, v24 `canary_runs`, and v25 the `adaptive_*` tables. Every new feature is behind a flag that defaults **off** (`gates_enabled`, `goals_enabled`, `heartbeats_enabled`, `session_kernel_enabled`, `canary_enabled`, `adaptive_enabled`; semantic retrieval activates only when `embedding_model` is set), so behavior is unchanged until you opt in. The new OpenAI-compatible provider likewise stays invisible until `OPENAI_API_KEY` is set.

(The adaptive layer was retired in 3.2; see [What's gone in 3.2](#whats-gone-in-32). The canary suite was removed later; see [Upgrading to 3.5.2](#upgrading-to-352).)

### 2026-07 — RLM (recursive processing) add-on, off by default

Nothing to do on upgrade: migration v18 adds the `rlm_runs` table automatically (v17, from the same period, adds session pinning). If you want the feature, enabling `rlm_enabled` in Settings → Tools & safety → Large-input runs (RLM) requires a **restart** — the `rlm_process` tool registers at startup only. RLM has no model settings of its own: the root runs on your Primary model and sub-calls on Background. Runs leave residue in `data/workspace/rlm/<run_id>/`; snooze purges it after `rlm_run_retention_days` (default 30), and it's safe to delete by hand.

### 2026-05-05 — `data/agent/AGENTS.md` renamed to `SESSIONS.md`

If you customized your agent identity files and have an `AGENTS.md`, the file is now expected at `SESSIONS.md`. Rename it:

```bash
mv data/agent/AGENTS.md data/agent/SESSIONS.md
```

The system falls back to `INSTRUCTIONS.md` if `SESSIONS.md` is absent, so an old install with neither file just gets the empty default. Existing `AGENTS.md` files are not auto-renamed.

### 2026-05 — `search_web` now requires `TAVILY_API_KEY`

If you were relying on the DuckDuckGo fallback (which existed in earlier versions), it's gone. Set `TAVILY_API_KEY=tvly-...` in `.env` to keep web search working. Tavily has a free tier — sign up at [tavily.com](https://tavily.com).

Without the key, `search_web` returns a setup hint instead of failing silently or degrading.

### 2026-04-20 — Session state machine v2

The 5-state legacy enum (`IDLE | SCOUTING | PROCESSING | ERROR | DELETED`) was replaced with a 10-state machine. Existing sessions migrate to the new states automatically (migration v13 adds `session_state_log`; migration v16 persists `state_v2` and `watched_worker_ids`).

If you have **external integrations that read session state** via the REST API, the `state` field returned by `GET /api/sessions/{id}/status` now uses the new 10-value enum. A `compat_status` field is provided for legacy 3-value compat (kept for the CLI's benefit).

If your integration only reads via SSE events, no change — `session.state_changed` events flow as before with new state values.

### 2026-04-13 — Network mode introduced

If you ran older Pernix with `--host 0.0.0.0` to expose it to your LAN, that's no longer enough. Pernix now requires `network_enabled = true` in Settings (which forces HTTPS + Bearer token + SSRF lockdown). Plain HTTP-on-LAN is no longer supported.

Migration steps:
1. Restart with `network_enabled = true` in Settings.
2. Pernix auto-generates a self-signed cert and a Bearer token on first start.
3. Update your existing clients to use the new token (printed in the logs the first time, or visible at `GET /api/settings/auth-token` from localhost).

For a smoother mobile experience, replace the self-signed cert with mkcert — see [deployment/mkcert.md](deployment/mkcert.md).

### 2026-04 — `auto_approve_dangerous` is now CLI-only

Earlier versions allowed `auto_approve_dangerous = true` to be set via Settings or `.env`. It's now **only** settable via the `--dangerous` command-line flag at startup. This prevents a remote API client (or a prompt injection) from silently elevating its own privileges.

If you previously set `auto_approve_dangerous = true` in `data/settings.json`, the value is ignored. Use `python run.py --dangerous` if you genuinely want to bypass the gate.

For unattended cron jobs, no flag needed — cron sessions auto-skip the gate via `_is_unattended_session()`.

### 2026-04-03 — Initial v2 spec

If you were running a very early pre-release version of Pernix, there's no automatic upgrade path from that era. The data layer changed enough that a clean `git clone` of the current code with a fresh `data/` directory is the supported path. You can copy individual `data/skills/` and `data/memories/` files across if they're useful.

---

## After-upgrade housekeeping

After any upgrade, a couple of things are worth checking:

- **Did the server start cleanly?** Watch the startup logs — migration failures or schema mismatches show up there.
- **Is your model still accessible?** `GET /api/health/detailed` (localhost-only) shows provider connectivity.
- **Did your skills survive?** `data/skills/` is preserved across `--rebuild` and across normal upgrades, so they should be fine. If a skill stops loading, check the YAML frontmatter — syntax errors silently skip the skill (the error is logged).

---

## When something goes wrong

- **Schema mismatch errors at startup** — usually means you upgraded but didn't run the new code yet, or you copied an older `sessions.db` over a newer one. Check `git log -1` confirming you're on the version you expect.
- **"Module not found" Python errors** — you forgot to `pip install -r requirements.txt` after `git pull`.
- **Settings UI shows fields you didn't have before** — that's normal; new releases add settings. Defaults are sensible.
- **Sessions all stuck in old state names** — restart again. The state-machine v2 migration runs at startup and reconciles stuck states.

If something genuinely broke and you can't proceed, the nuclear option:

```bash
# Back up first! (see Backups above — do NOT cp a live WAL database)
python scripts/backup.py

# Wipe runtime state, keep settings + .env + skills + agent identity + certs
python run.py --rebuild
```

`--rebuild` requires typing `yes` to confirm. It deletes sessions, memory, workspace, and logs but preserves everything you configured.
