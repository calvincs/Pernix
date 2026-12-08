# Changelog

## v3.5.2 — 2026-12-08

Patch release on `main` as `v3.5.2`; application and API version: `3.5.2`.
Migrations v49 to v54 (forward-only; v54 drops the adaptive tables) and a
first-start cleanup that deletes `data/canaries/`, `data/eval/grader/`,
`data/adaptive/`, `data/workspace/.canary-serve/` and
`data/workspace/dreams/DREAM-*.md`. New settings: `auto_backup_failover`
(false), `reasoning_effort_tool_rounds` (""), `view_prune_prior_turns`
(true), `jobs_finish_notice` (true), `workspace_scratch_dirs` (""),
`workspace_scratch_retention_days` (14), `workspace_stale_venv_days` (7),
`workspace_cache_max_mb` (4096), `workspace_alert_gb` (75),
`legacy_backups_auto_rotate` (true), `settings_version` (1).
`view_prune_pressure` default 0.4; `max_tool_rounds` 500, `shell_timeout`
600, `rlm_timeout_seconds` 3600 (a saved value moves only if it equals the
old default). Renamed: `reflect_max_retries` and
`reflect_max_retries_worker` to `check_max_retries` and
`check_max_retries_worker` (old names read until 3.5.3).
Removed settings: every other `reflect_*` key, `grader_holdout_*`,
`gates_enabled`, `canary_*`, `canaries_dir`,
`dream_validation_replays_per_day`, `dream_report_interval_days`,
`dream_rlm_probe*`, `llm_session_timeout`, and 43 limits that are now
constants (table in docs/upgrade.md, values in docs/internals/limits.md).
Removed API: `/api/canary/*`, `/api/trust`, `/api/sessions/{id}/gates`.
See docs/upgrade.md.

- Failover. Automatic failover to the Backup model needs
  `auto_backup_failover` (off by default); a slot-wait timeout never fails
  over and the scout never calls the Backup model.
- Dream overhaul. Contradiction and stale-memory hypotheses only, each
  citing memory refs; an evidence-key ledger (v49) stops re-judging; a
  structured judge with mechanical quote checks; the loser is archived; the
  report, deep probe, replays and `open_question`/`lesson_ineffective`/
  `tool_pattern` kinds are removed; paraphrased re-derivations of settled
  hypotheses are dropped.
- Turn close. A deterministic post-mortem is written at every turn close;
  the LLM grader, deferred grading, the debrief, user observations, the
  hold-out and reflect notices are removed; `unchecked` verdict; lessons come
  from evidenced tool failures; worker checks treat inputs as non-deliverables
  and check stated size budgets.
- Removals. Gates (v51 deletes their transcript rows), canaries and the
  Self-checks/Trust tabs (v50), skill use/failure counters (v52), dream
  report table and dead state keys (v53), adaptive tables (v54), eval-retry.
- Secrets. `core/memory/secrets.py` masks credential-shaped text on every
  memory write and in a daily dream sweep; workspace files and the sessions
  database are scanned and reported in `dream.secrets_found`.
- Own pages. `http_get`, `browse_web` and `browser` read own `/workspace`
  and `/wsview` URLs from disk; shell reads of documents get the source
  stamp.
- Long sessions and workers. New `sessions.long_active*` notices; a busy
  parent holds its workers' transcripts for at most 7 days past the
  retention setting; workers are reserved under the spawn lock and count
  against `max_concurrent_workers` while unstarted or parked.
- Harness. A user message to a parent parked on workers runs at once;
  scheduled and worker messages wait for the resume; the worker-wait
  ceiling measures the workers and is not restarted by an interjection;
  slot waiters are served by priority then least recently served, with
  aging; scout, RLM and wait timers count model time only (slot-wait meter);
  RLM runs are capped per session and credited queue time; turn metrics end
  at the next real user row; superseded turns are recorded; the token
  estimate learns each model's error; background jobs announce their
  finish and `job_status` can wait.
- Daily workspace hygiene and `data/.backups` rotation.
- Limits. The session clock (`llm_session_timeout`) is deleted; slot waits
  have no limit. `max_tool_rounds` is a renewing checkpoint under
  `MAX_ROUNDS_PER_TURN` = 5000; `round_cap_auto_continue` is gone. Bash:
  `BASH_MAX_TIMEOUT` 7200. Jobs: no default limit, 7-day maximum, killed on
  session delete. Terminals: no lifetime cap, idle counts output. Worker
  wait: `WORKER_WAIT_CEILING_S` 86400, `WORKER_STALL_S` 3600. Queue:
  `MAX_PENDING_MESSAGES` 50. RLM: one run clock, queue credit capped at
  3600 s, `RLM_MAX_ITERATIONS` 500, sub-call concurrency from provider
  capacity (max 4), clock endings recorded as `timeout`, child stubs follow
  the run's hard deadline. Kernel: cap `max(3, max_concurrent_workers + 2)`,
  eviction only for `idle_ready` sessions. Dispatch timeouts for bash,
  `job_status`, MCP tools and `rlm_process` are read at call time.
- Settings. `settings_version` and a one-time default migration;
  `POST /api/settings` validates every key first and returns 400 on an
  invalid or locked key; locked: `mcp_stdio_enabled`,
  `trust_local_requests`, `cors_origins`; `vapid_private_key` redacted from
  `GET /api/settings`; schema publishes `restart_kind` and `locked`; a
  cleared `embedding_fallback_model` or `workspace_scratch_dirs` survives a
  restart; higher ceilings for six limits. Settings page: Advanced folds,
  "Changed from default" filter, OpenAI-compatible model editor.
- Names. Retry reason `check-retry`; events `check.exhausted` and
  `check.circuit_breaker`; `TurnState.retry_*`; `/turns` sends `retry_count`
  (and `reflect_count` until 3.5.3). Old names are still accepted on read.
- Sessions. One transition helper (`_go`) and one cancel-completion helper;
  a rejected transition no longer runs the step after it; a message whose
  turn could not start is requeued.
- Push keys. `vapid_private_key` and `vapid_public_key` are locked:
  `POST /api/settings` with either returns 400 and applies nothing.
- Jobs. A session delete records each running job as `killed`, removes the
  job log folders at once and keeps the rows for 24 hours; `job_kill` no
  longer overwrites a final state. The worker, cron, RLM-view and dream
  journal prunes delete sessions through the same step
  (`jobs_tool.delete_session_and_jobs`). A start-up cleanup removes job
  rows and `.jobs/<id>/` folders of sessions that no longer exist.
- Round renewal. The log, notice and `turn.round_renewal.rounds` give
  `max_tool_rounds - 1`, the tool rounds a window holds.
- `/turns`. The `eval` field is removed (old `eval` transcript rows are
  ignored). Each `reflect` entry carries `mode` and `checks`; the turn
  carries `checks_apply`.
- Web client. The check card and the Verify card show worker-check
  results and no longer use the grader's names; old `eval-retry` timeline
  rows read as "retry"; a worker wait that timed out and a refused worker
  steer are shown; end reasons have labels; the eval card is removed.

## v3.5.1 — 2026-12-05

Patch release on `main` as `v3.5.1`; application and API version: `3.5.1`.
No migrations. One dependency cap: `av>=11,<19` (faster-whisper 1.2 cannot
open audio with PyAV 19). New settings: `local_llm_retry_window_s` (90),
`model_price_auto_fetch` (true), `model_price_refresh_hours` (24),
`model_tags`, `paid_spend_alert_usd` (5.0), `paid_worker_requires_reason`
(true), `call_model_max_tokens` (8192), `openrouter_cache_rolling` (true),
`image_token_patch_px` (28), `token_estimate_factors`,
`thinking_echo_scope` ("turn"), `thinking_shed_step` (0.35),
`view_prune_step` (0.35), `reasoning_cap_retry` (true),
`steer_interrupt_stream_after_s` (10), `distill_cap_asserted_prohibitions`
(true), `rlm_worker_timeout_seconds` (900), `await_return_on_first` (true),
`token_usage_retention_days` (400). New SSE event: `model.external`.
`POST /api/settings` now answers 400 for an out-of-range value of the new
numeric settings. See docs/upgrade.md.

- Thinking models on vLLM (Qwen4). The `</think>` stop string is sent only
  when thinking is off, so thinking replies are no longer cut off before
  their answer. Effort levels the server rejects are learned per model and
  retried at the nearest allowed level; thinking-off is sent as `none`.
- A restarting local server is waited on (`local_llm_retry_window_s`)
  before a paid fallback; read timeouts on a slow server are not retried.
- Paid models only when needed. The scout's model pick is advice and needs
  a reason (`stuck`, `capability`, `user_request`); `spawn_worker` refuses a
  paid model without an accepted one. Prices come from the OpenRouter
  models list; the model list and `call_model` show LOCAL/free or PAID with
  prices, every usage row carries a cost, a notice shows once per session
  and paid model, and burnwatch alerts on paid spend.
- Every model call writes a usage row (scout, reflect, titles, `call_model`,
  RLM, compaction), and a call stopped mid-stream writes an estimated one.
  Deleting a normal session keeps its usage rows; incognito still removes
  them.
- Workers. A blocking `await_workers` returns `[Partial: k/n]` when the first
  worker finishes or a worker sends a message; `notify_parent` reaches a
  running or waiting parent. Progress shows the round, the running tool and
  elapsed time; results list the files a worker wrote; a resume lists only
  unread results. Sibling findings stay within one batch. A worker result
  starts with `# Worker result (...)` instead of `# AUTO-STAMPED (...)`.
- A user correction interrupts a running generation after 10 s; nothing of
  the stopped reply is saved.
- Long turns keep the prompt cache: thinking is echoed for the current turn
  only and shed in one step, old tool results are pruned in steps, and a
  compaction that ran applies to the same round. A correction the model
  already answered no longer blocks compaction. Each compile logs
  `context.prefix_diff` when the cached prefix changed.
- A reply that is only reasoning at the output cap is retried once at low
  effort; two in a row end the turn as `reasoning_cap`, and goals continue.
- Notices say "Harness note (not from the user)", name the repeated call
  and last one round. Worker checks no longer read "do not touch X" as a
  deliverable. A file-not-found error names a file with the same name
  elsewhere in the workspace. A WAV attachment no longer breaks a
  vision-only model.

## v3.5.0 — 2026-12-04

Minor release on `main` as `v3.5.0`; application and API version: `3.5.0`.
Three migrations, all forward-only: v46 `messages.reasoning`, v47
`sessions.reasoning_effort`, v48 `sessions.incognito_root` and
`sessions.purging_at`. The memory database gains a `memory_moves` table on
start. New dependencies: `Pillow`, `pyte`; the Docker image adds
`tesseract-ocr`. One changed default: `llm_session_timeout` 1800 → 0. Two new
tools: `terminal`, `browser`. New routes: `GET /api/sessions/{id}/privacy`,
`GET /api/workspace/thumb`, `GET /api/workspace/video-preview`,
`POST /api/workspace/zip`, `GET /api/workspace/zip/{ticket}`,
`POST /api/workspace/archive`, `POST /api/workspace/move`,
`GET /wsview/{grant}/{path}`. New SSE events: `stream.reasoning`,
`incognito.egress`. Reflect no longer re-runs turns (`reflect_llm_retry`,
default off). See docs/upgrade.md.

- Incognito sessions. Start one with the eye-off button beside "+ new" or
  `/incognito`. Memory is read-only for it, and no background pass reads it.
  Its files, uploads, tool output and worker reports stay in
  `data/incognito/<id>/`. Delete removes that folder and every database row
  of the session and its workers, and overwrites the freed space. It is not
  in transcript search, in backups or in the server log. It cannot be
  pinned, archived or put in a space.
- An incognito chat says where its text goes. A bar above the composer says
  it is only as private as the place the model runs. The chat shows a
  notice the first time text leaves this machine (model, search, web host,
  tool server), on every model failover, and when a tool leaves something
  that stays after delete (a scheduled job, a gate, a tool server, a
  package). Only the memory-write tools are refused; everything else runs.
  See [docs/security.md](docs/security.md#incognito-sessions) for the limits.

- Reasoning models on a self-hosted OpenAI-compatible server (Inkling 2 Mini
  on vLLM). The reasoning is read apart from the answer (`reasoning`, or
  `reasoning_content` on older servers), stored with the assistant message
  in the new `messages.reasoning` column, and sent back to the same model on
  later requests, tool rounds included, as the model expects. It is never
  sent to a different model, to api.openai.com or to OpenRouter. Search,
  reflect, titles, memory, summaries and exports still read the answer
  only. Context trim drops old reasoning before it drops any message.
- The chat shows the thinking as a folded "Thinking" block above the answer
  or the tool calls it led to: live while it streams, and again on reload.
  OpenRouter and Ollama (`ollama_think`) reasoning shows the same way.
- No 16K output clamp on self-hosted servers. Each request asks for
  `max_tokens` plus reasoning headroom for the effort (8K up to `medium`,
  16K for `high` or the default, 32K for `xhigh`/`max`). The total is cut
  to fit the model window from `/v1/models` (`max_model_len`), so prompt
  plus output never exceeds it. A small one-shot budget (scout, titles,
  JSON helpers) is no longer eaten by reasoning. api.openai.com keeps the
  16K clamp.
- `reasoning_effort` / `reasoning_effort_background` (Settings → LLM
  Providers) send `reasoning_effort` to a self-hosted server. Empty (the
  default) omits it and the model's own default applies.
- A response cut off while the model was still thinking
  (`finish_reason=length`, no content) is logged as a warning that names the
  cause, instead of passing as an empty answer.
- A keyless self-hosted server's models reach the model registry with
  their real window. The adapter sent `Authorization: Bearer ` with no key,
  which httpx rejects, and cached the failed `/models` fetch as an empty
  list until restart. Budgets then fell back to `context_budget` and
  `max_tokens`. No header is sent without a key now, and a failed fetch is
  retried after 30 s.
- Changing `openai_base_url` in Settings takes effect at once. Only the
  Ollama and OpenRouter URLs used to rebuild the LLM router, so the OpenAI
  provider kept the old URL: ConnectError on every call, then the paid
  fallback. Setting `OPENAI_API_KEY` or `OPENROUTER_API_KEY` in Settings
  rebuilds it too. Every rebuild now re-reads the model list. Before, a
  rebuilt router's registry stayed empty until restart, and bare model
  names went to Ollama.
- Pictures show in the chat. A workspace image in an answer
  (`![a dog](generated_images/dog.png)`) is a small thumbnail; several in a
  row form a grid of square tiles, two across for 2 or 4 pictures and three
  across otherwise. Click one for the full-size viewer: arrow keys step
  through the pictures of that message, with open-in-tab and download.
  The path may be workspace-relative or carry the `/workspace/` prefix.
  Before, a relative path did not load and a large image ran wider than
  the column.
- An image you attach to a message shows under it as a thumbnail and opens
  in the same viewer.
- Only raster images inside the workspace are treated this way. Remote
  images stay blocked by the page CSP, and SVG is left as it was.
- Reasoning effort per session. Pick it in the model menu, or send
  `reasoning_effort` to `PATCH /api/sessions/{id}`; `""` or `null` returns
  the session to the setting. It applies from the next turn.
- Two new tools, both `dangerous`. `terminal` runs a program on a real
  pseudo-terminal and keeps it open between calls (ssh, REPLs, installers,
  full-screen text UIs) and returns the screen as text. `browser` keeps a
  web page open to click, type, log in, take screenshots and run script,
  including pages drawn on a canvas. Input is text with named keys
  (`ls -la<enter>`, `<ctrl-c>`). A parent and its workers can share what
  either opened. A repeated `open` returns the one already open. New
  settings: `terminal_enabled`, `terminal_max_per_session`,
  `terminal_idle_timeout_s`, `terminal_max_lifetime_s`,
  `browser_max_sessions`, `browser_session_idle_s`. New dependency: `pyte`.
- Reflect is a debrief. An LLM verdict no longer re-runs a turn in any
  session type (`reflect_llm_retry`, default `false`). Reflect records the
  outcome, up to `reflect_max_lessons` (3) lessons as memory entries of type
  `lesson`, and user observations. Deterministic gates stay the automatic
  retry, and a worker that never wrote a named output file gets one retry
  (`worker_deliverable_retry`). Worker result headers come from
  deterministic checks (`worker_checks_enabled`). Reflect bell
  notifications are off (`reflect_notify`). Reflect asks for JSON output
  (`reflect_json_mode`).
- A stopped worker is reported by what it did. Its parent hears how it
  ended, how many tool calls it made, its last progress notes and the files
  it wrote, with `resume_worker` as the way forward, instead of "NO OUTPUT".
- Explorer: thumbnails for pictures and videos, and a grid view. Select
  several entries (Ctrl/Cmd-click, Shift-click, a drag box, Ctrl+A; on
  touch a long press or **Select**) and download them as a .zip (a
  single-use link that expires after 5 minutes), move them, archive them
  into a .zip in the folder, or delete them. New dependency: `Pillow`.
- Files open in an in-app viewer with Close and Delete. On touch devices
  and in the installed app, saving hands the file to the share sheet. A
  video the browser cannot decode (HEVC) plays from an H.264 copy made with
  ffmpeg; the original is not changed.
- Chat: workspace video and audio get inline players, and an HTML or SVG
  page gets a click-to-load "Preview here". Links the agent writes as
  localhost URLs, container paths or `file://` URLs open from this server.
- Workspace HTML pages run their scripts. Every workspace file is served in
  a CSP sandbox without `allow-same-origin`, so a page cannot read the app's
  token and sends no auth cookie. An HTML page redirects to a signed
  `/wsview/` link that reads only the page's own folder and expires after
  1 hour. PDFs render in the viewer.
- A signed-out browser load of `/workspace/...` goes to sign-in, then on to
  the file.
- The agent's web tools (`http_get`, `browse_web`, `browser`) and the
  notification webhook connect through a local egress proxy. It resolves a
  name once and connects only to an address it checked. Every address that
  is not globally routable is refused, 100.64.0.0/10 included; loopback is
  allowed only in localhost mode. On this server's own port, only
  `/workspace/` paths are reachable.
- Host check against DNS rebinding. Localhost mode refuses a Host that is
  not `localhost`, an IP address or a `cors_origins` host. Network mode
  trusts loopback only for those hosts. The app page sends
  `X-Frame-Options: DENY` and `frame-ancestors 'none'`.
- The bash denylist checks every command in a line (`;`, `&&`, newlines,
  subshells, `$( )`, backticks, `eval`), and judges each `rm` on its own
  flags. Lines typed into `terminal` pass the same check.
- Scratch files: bash, jobs, terminals and gates get
  `TMPDIR=<workspace>/tmp`. Snooze deletes entries untouched for
  `workspace_tmp_retention_days` (3). `rm -rf /tmp/<dir>` is refused.
- A message sent mid-turn stops a bash command that has run
  `shell_user_interrupt_after_s` (15 s) or more. Partial output is kept.
- Long batch turns: `llm_session_timeout` defaults to 0 (no cap),
  `goal_create` is a native tool, and compaction can fold part of
  the live turn.
- Images: `image_max_edge` (2048) scales a picture before it is sent, and
  `image_max_per_prompt` caps pictures per prompt. `view_image` calls in one
  round arrive together.
- `ollama_chat_enabled=false` keeps an embeddings-only Ollama's chat models
  out of the model registry.
- Memory: every sweep move goes through one ledgered path, which ends
  split/reroute churn (`memory_move_cooldown_days`, `memory_move_breaker`,
  `memory_reroute_high_cap`, `memory_compact_files_per_cycle`). Recall ranks
  hits by meaning, not by entry-type volume. Profile facts come only from
  your own sessions, through one write gate and a merge pass (`profile_*`).
- Lessons at the moment of need: a past-lesson hint on a matching tool
  error, a `[KNOWN PITFALLS]` block in the scout report, and a map of
  missing commands and blocked hosts (`lesson_hints_enabled`,
  `lesson_pitfalls_enabled`, `capability_map_enabled`).
- The sidebar opens with Today open and every other group folded. A fresh
  load opens the running conversation (a running worker opens its parent).
  Archiving a session archives its workers and RLM runs too.
- Phone and tablet: on a docked tablet the sidebar and Explorer edges
  resize by finger; dialogs stay clear of the iOS keyboard; a PDF in the
  viewer has a Share button on touch.
- Contributors: `.githooks` and `scripts/privacy_scan.py` block personal
  data and secrets before a commit (docs/dev/contributing.md).


## v3.4.2 — 2026-11-04

Patch release on `main` as `v3.4.2`; application and API version: `3.4.2`.
No migration, no setting, no API change.

- Reflect sees whole tool results. The per-result cap starts at 40,000
  chars (was 5,000) and tightens only when the transcript would not fit the
  grading budget. A cut keeps the head and the tail, and its marker gives the
  cut range and the section headers inside it. Field case: a deferred grade
  failed a web-search turn for "fabricated" Tavily results that sat past the
  old cut (session 4c454e7ccb0c).
- Tool results in the grading transcript carry the tool name, call id and
  length.
- Blindness guard: a non-pass verdict that disputes two or more things the
  answer cites, found only in tool output cut from the evidence, is
  downgraded to pass-with-lessons.
- A late deferred grade of the previous turn no longer appears inside the
  next turn's grading transcript.
- search_web caps its memory + prior-session block at 1,800 chars, cut at
  entry boundaries; memory still comes first and the "[!] Strong internal
  match" line is kept.
- The reflect card says when a grade was deferred and observe-only, so a
  late "retry" no longer reads as a retry that failed.

## v3.4.1 — 2026-11-04

Patch release on `main` as `v3.4.1`; application and API version: `3.4.1`.
Documentation and one test fix: no application code, migration, setting or
API change.

- Document `--server` (and `PERNIX_SERVER`) among the startup flags, with
  the uvicorn deprecation, in docs/installation.md.
- Document HTTP/2 and the PKCS#8 key requirement in
  docs/deployment/network-mode.md.
- Fix a flaky test: the worker-steer tests waited for a task name that
  `_spawn_detached` never sets, so under a parallel run they checked before
  the detached report had landed.

## v3.4.0 — 2026-11-04

Minor release on `main` as `v3.4.0`; application and API version: `3.4.0`.
No migration, no setting. New dependency: `granian`. New flag: `--server`
(env `PERNIX_SERVER`). **Deprecated:** serving with uvicorn. See
docs/upgrade.md.

- Serve with Granian, HTTP/2 over TLS. Every network install (TLS on) now
  negotiates HTTP/2, so all streams and requests of every tab share one
  connection, and the browser's six-connections-per-host limit on HTTP/1.1
  no longer queues requests behind open streams. Granian runs embedded, in
  the `run.py` process, so `--dangerous` and the log filters work as before.
- Keep uvicorn as a deprecated fallback. `--server auto` (the default) uses
  uvicorn only on plain HTTP, where browsers cannot use HTTP/2 anyway, and
  logs a deprecation warning. `--server granian` or `--server uvicorn`
  forces either. The uvicorn path will be removed in a future release.
- Stop in under a second instead of 15. A stop signal now ends every open
  stream before the server stops; open streams used to hold every stop for
  the full grace, and under Granian were then cancelled before the shutdown
  could drain turns and close the browser and MCP.
- End `/api/jobs/events` on shutdown. It forwarded the shutdown wake-up as an
  ordinary event and kept going, holding every stop for 15 s.
- Convert a custom TLS key to PKCS#8 when needed; Granian reads no other
  format. The converted copy sits beside the original, owner-readable only.

## v3.3.4 — 2026-11-04

Patch release on `main` as `v3.3.4`; application and API version: `3.3.4`.
No migration, no setting. One API change: `GET /api/sessions` no longer
includes each session's `system_prompt` (`GET /api/sessions/{id}` still does).

- Drop `system_prompt` from the session list. The UI never read it, and on
  one install it was 250 KB of a 425 KB page that every tab fetched every
  ten seconds.
- Stop scrolling once per message while a transcript loads. Each call read
  `scrollHeight`, a full layout of the growing transcript: 244 ms of a
  198-message open. The load scrolls once at the end.
- Open a session without rebuilding the sidebar inside the click. The
  highlight moves at once and the rebuild follows a frame later, while the
  transcript is fetched.
- Rebuild the sidebar off-document and swap it in whole, so it keeps its
  scroll position without a forced layout (55 ms in one trace).
- Reuse date formatters for message times and sidebar dates instead of
  building one per call.

## v3.3.3 — 2026-11-04

Patch release on `main` as `v3.3.3`; application and API version: `3.3.3`.
Web client only: no migration, no setting, no API change.

- Stop a deleted session from coming back and opening. After its undo window
  the sidebar let go of the id and repainted from a list that could be older
  than the DELETE, so the row returned for up to one poll and a click opened a
  session the server no longer had (a row of 404s). A settled delete is now
  remembered for the life of the page: every render hides it and
  `selectSession` refuses it.
- Report a failed delete. `deleteSession` swallowed the error, so the sidebar
  never showed "Could not delete" and the row silently returned.

## v3.3.2 — 2026-11-04

Patch release on `main` as `v3.3.2`; application and API version: `3.3.2`.
Web client only: no migration, no setting, no API change.

- Stop the Archived group from rebuilding every row on every list refresh.
  It had no row cap and built its rows even while folded; with 408 archived
  sessions shown, each rebuild (every ten-second poll while any session was
  working) blocked the page for 160-185 ms and typing lagged behind it. A
  folded archive now builds nothing, and an open one shows its first 50 rows
  behind a "Show all N" button, like the time groups.

## v3.3.1 — 2026-11-04

Patch release on `main` as `v3.3.1`; application and API version: `3.3.1`.
Web client only: no migration, no setting, no API change.

- Stop a reload from hanging for a minute. The service worker's page fetch had
  no deadline, and with every browser connection to the server held by other
  tabs' streams it waited 60 s. After 3 s it now answers with the cached app
  shell and refreshes the cache when the network answers.
- Give the session stream back in a hidden tab, while the session is idle. A
  hidden tab already closed its notification and jobs streams; the session
  stream now follows after 30 s, stays open mid-turn, and resumes from the
  last event when the tab returns. A hidden tab now holds no connection.
- Guard the session-list reload. Calls in a burst share one trailing fetch,
  spaced at least 250 ms apart, and a burst logs its caller once a minute. One
  browser was seen asking for the list ~58 times a second.

## v3.3.0 — 2026-11-03

Minor release on `main` as `v3.3.0`; application and API version: `3.3.0`.
One migration (v45). One new setting, `scout_first_turn_only` (default
`true`). One agent tool removed: `retry_worker`. Two tools added: `lookup`
and `use_tool`. See docs/upgrade.md.

- Stop losing memory entries moved into an archived file. The split sweep
  wrote live entries into dead files, where the next reindex would drop them;
  `move_entries` now reopens the file and keeps its old entries archived, the
  split no longer offers archived files, and the health check repairs files
  already left half live.
- Warm the memory store at startup. A stale index made the first user turn
  after a deploy wait 66 s for a rebuild.
- Log which files drifted before any reindex, and skip files over 50 MB when
  counting, as the rebuild already does.

- File each reflect grade under the model that ran the turn. A deferred grade
  read the session's model minutes later, after the user had switched.
- Fix refine reading tool calls in the wrong shape. It never saw `load_skill`,
  showed no tool use, and credited the wrong skill. Repl exceptions now count
  as failures.
- Make refine's skill code come from calls that worked. Code that calls
  anything the session never ran successfully is cut from the proposal, and
  the proposal waits for review.
- Skip distill and refine when the new rows are only a grade row or a "thanks"
  turn. Messages with any content still go through.
- In run-once mode, point the agent at the scout's skill with `load_skill`
  instead of pasting a cut copy into the briefing. The scout's tool picks now
  name tools outside the fixed list, shown in the briefing for `use_tool`.
- Label later no-LLM scout turns as planned that way, not "scout unavailable".
- Notify when a skill is too big for its proposals to apply.
- Log our compiled prompt size beside the provider's count and cache hits for
  each round.

- Remove `retry_worker`. It cancelled workers with no check and dropped their
  task. Use `resume_worker` to keep the work, or `spawn_worker` to start fresh;
  a failed worker's reply now shows its original task.
- Tell the model to wait with `await_workers` when it spawns a worker, and say
  who cancelled a worker and how old it was.
- Say a worker is still running when its result is asked for too soon. "No
  output, consider retrying" made the model cancel live workers.
- Run the scout LLM once per session, on the first real message. Later turns
  get a short memory search with no LLM. `scout_first_turn_only = false`
  restores the old behaviour.
- Keep the tool list fixed for a session, since one changed tool made the whole
  prompt cold. Add `lookup` and `use_tool` to reach every other tool.
- Move scout text and the goal block after the turn's user message, so a long
  chat reuses its history on each new turn.
- Give the container 45 s to stop. Docker's 10 s default killed Pernix before
  its shutdown ran on deploys with a connection still open.
- Run Files search, delete and upload off the event loop, so a search over a
  large workspace no longer freezes every session. Same for the embedding sweep.
- Run distill in the background, one run per session, so a follow-up message no
  longer waits for it at the end of a turn.
- Gzip the sidebar's session list, about 436 KB per poll from each open tab.
- Let memory merges finish: raise the merge reply limit, which cut most replies
  off mid-JSON. A fused entry now archives its original instead of deleting it,
  so a bad merge can be undone.
- Keep a merged memory file archived when it already holds archived entries,
  and give memory merges 240 s, since real ones take about a minute.
- Fix false fallback alerts when a user selects the configured backup model.
  Record actual routing provenance; keep historical routes unknown.
- Track one failover incident across midnight, with exact UTC windows and
  affected sessions, quiet updates, and automatic resolution.
- Stop self-hosted Qwen at a stray `</think>` so finished answers are not
  written twice, and name the weekday in the clock block.
- End repeat loops: after identical calls with nothing changing, interactive
  sessions get one reply with tools off instead of more advice. Waits and polls
  are exempt, and workers keep their tools.
- Stop greetings pausing on `ask_user`, require a source for stated facts, and
  give the clock block its UTC offset and part of day.
- Search on the two ends of a large paste. The whole message stalled scout for
  minutes and pushed it to the paid fallback.
- Run the `deep_recall` search off the event loop, and log the loop's stack when
  it stalls for 5 s. A stall freezes every session, scout and API route.
- Challenge a reply once when it cites a link, PubMed id or DOI that nothing in
  the turn showed.
- Stop grading from walking the whole workspace on every turn. It starved the UI
  and all sessions of CPU on a 285k-file workspace.
- Fold each sidebar time group at 50 rows. A day of 490 sessions froze the tab.
- Migration v45 adds routing fields and a durable model-selection audit;
  model-picker and agent session selections now survive restart.


## v3.2.1 — 2026-10-14

Patch release on `main` as `v3.2.1`; application and API version: `3.2.1`.
No migrations and no settings changes.

- fix(agent): identical bash loops trip the stuck detector again. A bash call
  now counts as a workspace change only when its output differs from the last
  run of the same command. In 3.2.0, every successful bash call counted as a
  change, so a pure bash loop never tripped Signal 2 (field case c021aa9b0c79:
  16 identical runs, same output each time, no nudge). Edit-then-rerun and
  polling a log that is still moving remain allowed.


## v3.2.0 — 2026-10-04

### Current release scope

See [the user-facing 3.2 summary](docs/changelog.md#v320--2026-10-04)
and [upgrade checklist](docs/upgrade.md#upgrading-to-32) for the final behavior.
Released on `main` as `v3.2.0`; application and API version: `3.2.0`.

- fix(skills): migration v44 journals exact application backups and revisions;
  application claims and writes are serialized, failed backups prevent changes,
  interrupted applications remain recoverable, and rollback refuses newer edits.
- fix(maintenance): immutable worker cancellation, bounded resumable consolidation
  and rerouting, inner-loop cancellation checks, activity timeouts and persisted
  degraded/last-successful-cycle diagnostics. Splits use revision-aware backoff
  and smaller validated batches so one failing file cannot monopolize the work.
- fix(reflect): factual corrections require attributable paired tool results;
  unsupported corrections cannot become notifications or retry lessons.
- fix(trust): expose total, attempted, graded, correct, failed and ungradable
  hold-out counts; separate conditional accuracy, whole-suite success and grading
  completion. Withheld factual corrections are ungradable, never credited passes.
- fix(jobs): bounded periodic reconciliation and atomic completion sidecars;
  preserve unknown legacy finish times and concurrent kill decisions.
- fix(operations): separate application/access logs with 35 compressed daily
  archives, destination-local atomic settings writes, resilient atomic schedule
  persistence, cached skill validation, bounded RLM previews and complete proposal
  pagination. Four redundant tests were removed while distinct regression cases
  were preserved; the final runtime suite passed 4,250 tests at 79.31% coverage.

### Development history

Entries below record intermediate branch changes, including systems subsequently
retired before the 3.2 release. They are not a list of currently available features.


- refactor(telos): Telos is retired. In its last month on the reference box it ran every idle cycle and the agent called its tools zero times. Removed: the `telos_status`/`telos_ask` tools, `/api/telos/*`, the Goals tab, the settings section and every `telos_*` key, snooze Activity 16, the daily slow-loop job, the post-task hook and the `[TELOS]` current-state line. `data/telos/` is left on disk, unread. See `docs/upgrade.md` → What's gone in 3.2.

- refactor(candor): Candor is retired. Zero tool calls in a month, and its scout and dream feeds showed no benefit. Removed: the three reliability tools, scout's `[OPERATIONAL INTEL]` brief, every emission path (turn end, deferred grade, gates, memory attestations, distillation audit, fetches), snooze Activity 12b and its adaptive routing-hint producer, dream's Candor evidence and `tool_pattern` generation, `http_get`'s reliability reroute and `force` argument, the `candor_*` and `fetch_routing_*` settings and the vendored wheel. Per-tool success/failure logging (tool metadata, `post_mortems.tool_summary`, scout tool signals) is unchanged. The Explorer's shared tab helpers moved to `static/js/components/modals/tab-kit.js`.

- refactor(adaptive): the adaptive layer is retired. In its last month on the reference box it minted 644 proposals and ran 29 trials, none of them significant, most never treated. Removed: `core/adaptive/` (entries, proposals, the veto-window drain, trials, the tripwire, the content lint, the usage/lint/trial sweeps), `/api/adaptive/*`, the `adaptive_note`/`adaptive_proposals`/`adaptive_proposal_decide` tools, the Explorer's Self-tuning → Learning tab, the adaptive block in the system prompt, scout's `[ADAPTIVE ROUTING HINTS]`, `search_adaptive` and `used_hints`, reflect's `cited_policies` and trial-arm records, refine's `adaptive_edits`, snooze Activity 15, the canary post-batch probe and confirm-rerun, the `adaptive.*` notice categories (an override for that area is now dropped on save), every `adaptive_*` setting and `canary_baseline_runs`/`canary_regression_delta`/`canary_post_batch_max`. Dream keeps its memory-hygiene effect: a validated contradiction or stale-memory finding writes its correction directly; `tool_pattern`/`lesson_ineffective` findings are report-only. `review.pending` counts skill proposals only and opens the Skills tab. `/api/trust` drops `entries` and `trials`. The `adaptive_*` tables stay as history; migration **v43** resolves any open `adaptive.*` bell row, and `scripts/export_adaptive_entries.py` snapshots the live entries to `data/adaptive/ACTIVE-AT-RETIREMENT.md`. `docs/internals/canary-and-adaptive.md` is now `docs/internals/canary.md`.

- feat(notifications): the bell is a short list of things that need you, and everything else is a log you read when you want. Measured on the reference box over 17 days: ~104 bell items (about six a day), ~95% of them receipts from self-maintenance that has its own tab, and the only items that tried to buzz the phone were reflect verdicts on synthetic canary sessions — all of which were cleared by hand. Now every notification belongs to a **category** (`core/notices.py`) and each category has one **tier**: *interrupt* (badge, live notification, Web Push — a question, a failed job, a stopped turn, a goal out of budget, the fallback model carrying the load), *bell* (a quiet item and a dot, never a number or a buzz — a parked canary, an embeddings outage, an unreachable MCP server), *log* (the new **Activity** tab, never a badge — skill and adaptive auto-applies, dream corrections, canary upkeep) or *drop*. The tier can differ by session type: canary and worker sessions record no reflect/timeout/stream-error/`notify_user` alert at all, a cron session's stopped turn is a quiet item (its failed *job* still interrupts). The bell panel has two tabs, **Needs you** and **Activity** (grouped by day, filter chips, `×N` for repeats, links to the session or tab, "N new since your last visit"); **Dismiss no longer deletes** — it moves an item to Activity until `notification_retention_days`. Items close themselves when their cause goes away (embeddings back, MCP reconnected, canary un-parked, tripwire flag cleared). Proposals waiting for your decision are one item — "N proposals wait for your decision" — instead of one per proposal. `notify_user` is quiet while you are in the session and pushes from cron/background sessions or when marked urgent, at most three times per session per hour. Settings → Integrations → Notification tiers sets a tier per area (`notify_tier_overrides`, default `{}`); `notify_tiers_enabled=false` is a no-restart kill switch back to the old behaviour. Migration **v42** adds the columns; `GET /api/notifications?view=bell|log`, `/api/notifications/counts`, `dismiss-all`, `read-all`. Guide: `docs/guides/notifications.md`.

- fix(push): an iPhone's Web Push subscription was deleted ten times in 17 days. A 401/403 from the push service means *our* credentials were refused — almost certainly the placeholder `vapid_subject` (`mailto:admin@localhost`), which Apple rejects — but any of 401/403/410 deleted the subscription, so the phone silently dropped off and re-subscribed on the next page load, and nothing logged the status code. Only 404/410 ("gone") delete now; a refusal is kept, logged with its status and reason (endpoint host only), counted in `/api/health` (`push.push_sent_ok`, `push_rejected`, `push_gone`, `push_failed`), and after three in a row raises one bell item. Pernix warns at start-up when `vapid_subject` is empty or a localhost placeholder — set it to a real `mailto:` or `https:` contact.

- fix(snooze): the fallback-burn alert has never fired since 08-27. `_fallback_burn_check` called its stats counter without the required amount; the resulting `TypeError` was swallowed, and the only trace was a "Fallback-burn watch failed" warning. It notifies again.

- fix(notify): `ask_user` statements no longer push the phone (they have nothing to answer); a skill-verify rollback leaves one notice instead of two; a maintenance sweep whose only change is `skills_changed` stays silent (the skill apply already announced it).

- feat(learning): every proposal in Self-tuning → Learning now explains itself. The card used to be the database row: a producer name, a rationale one model wrote for another, `create policy` edits and `pm:`/`hypothesis:` ids — and nothing that said whether the item would apply on its own, was waiting for a click, or had been refused by the clock. Each card now carries three plain sentences: **What** (who proposed it — "Dream, the overnight review…" — and the concrete change), **Why** (what was seen, in which session, how many graded turns or tracked facts back it) and **If you do nothing** ("Applies on its own in 22 h unless you reject it first" / "Waits for you. New self-tests never apply on their own" / "Held for you. Its evidence points to nothing the system recorded"), with a colour badge for the same three fates and the raw rationale, edits and evidence folded under *Details*. The text is template-built from the row (`core/adaptive/explain.py`) — no model call, the same row always reads the same — and rides the API as `explanation` on every proposal. **Chat about this** opens a normal session titled after the proposal and sends an opener asking the agent to explain it; the agent reads the row with the new `adaptive_proposals` tool and, only when you tell it to in that conversation, can approve or reject with `adaptive_proposal_decide` (same engine and rollback as the button; both tools are denied to canary, worker and cron sessions). `POST /api/adaptive/proposals/{id}/discuss`.

- fix(adaptive): a proposal that only removes entries is no longer held as "unfounded". The receipt guard keeps the veto clock from turning unbacked prose into permanent policy, but dream's retirement sweep proposes *deleting* a rule whose hypothesis has vanished with a `retired: …` note as its only evidence — so on the reference box proposal #499 sat pending for three days, logged as held every twenty minutes, kept alive by the check meant to stop unbacked rules. Deletes go to the clock; creates and updates are held exactly as before.

- refactor(canary): canaries are change-driven, small and relevant. In its last month on the reference box the suite ran 361 times for ~23% of all recorded tokens at a 92% pass rate; 33 runs were "contaminated", almost all false positives, and auto-admission never admitted anything. Now: no nightly heartbeat (`canary_schedule`, `canary_heartbeat_per_night` gone); no self-growth (refine's `canary_proposals`, auto-admission, holdout resemblance, `canary_auto_admit`, `canary_max_suite`); no auto-maintenance (snooze Activity 12d with promotion, flap tagging, parking and `PATCH /api/canary/{name}`, probe retirement, suite-health alerts, the staleness nudge, `canary_auto_maintain`, `canary_vetting_runs`, `canary_park_after_passes`; retention 12c now purges `.retired/`); no skill-change targeted sweep; no `canary_run` agent tool (`canary_status` stays). Triggers are deploy (debounced 15 min), model swap and Run / Run all, recorded as `deploy` / `model-swap` / `manual`; each full sweep posts one notice, `canary.sweep_failed` (bell, coalesced) on a gate failure, else `canary.sweep_result` (log), and the eight old `canary.*` categories are gone. Contamination is a record, not an alarm, and its heuristic ignores single-segment tokens, the skills dir, served fixtures and other canaries' bare names. New CANARY.md keys `serve:` (fixtures served from Pernix's own `/workspace` route for one run, `{{SERVE_BASE}}`) and `tools:` (only `http_get` / `browse_web`); `http_get` verifies Pernix's own https host:port against its own certificate. The suite is four canaries: `gen-file-create`, `gen-json-transform` (now asks for the REPL), `link-digest` and `youtube-captions-digest`; eight seeds are removed. The memory round trip is a plain pytest (`tests/test_memory_roundtrip.py`).

- feat(skills): skill self-healing auto-apply keeps its default (on, new `skill_proposal_auto_apply` toggle in Settings → Autonomy) but gains checks built from the reference box's month of 52 auto-applies: a change is at most 1,500 characters; an instruction addressed to an editor ("Add a note under Usage: …", 33 of the 52) is unwrapped to the skill text inside or refused; a section that nearly copies an existing heading is refused; a skill under the 5,000-char injection cap is never pushed past it (9 of 12 edited skills had been); and a skill takes at most 3 auto-applies per 30 days (youtube-whisper had taken 20 in two weeks). Replayed on those 52, 25 would apply. Refused proposals wait in the Skills tab and count in `review.pending`; pending ones archive after 30 days. Removed: the verify-canary automatic rollback and `core/canary/skill_verify.py` (a `verify:` block is now ignored), reflect's stuck-mode skill trial hints and the Skills banner's trial tally, `skill_proposal_auto_rollback`, and the notices `skills.auto_rolled_back` and `skills.verify_unsafe`. Refine now writes the literal SKILL.md text to insert rather than an instruction to an editor.

- feat(scout): one planning round by default. The turn waits on scout, and its time was in rounds 2-6 (one round p50 8.9 s; a normal multi-round turn 29.7 s, each extra round ~6 s plus a re-sent 15-19k-token prefix). New `scout_max_rounds` (default 1, 1..6, Settings → Agent → Scout Rounds): at 1 scout answers from the preloaded baseline with `submit_report` only and its prompt drops the search tools and procedure; above 1 the prompt states the configured budget. `scout.done` gains `fallback_reason` (`bypass` / `degraded` / null). The multi-round tools and revision loop stay for now

- refactor(db): dead workflow and artifacts leftovers are gone. `archive_proposals_for_run()` had no caller since the workflow engine was removed, and `/api/health` stopped reporting `database.artifacts`, a table nothing writes. Both tables and their migrations stay.

- refactor(tools): the toolmaker is retired. `create_tool`, `update_tool`, `list_custom_tools` and `restore_tool_packages` are gone with the custom-tool import path: the toolmaker wrote model-authored Python into the server's own source tree and imported it in-process, and saw almost no use. Leftover `core/tools/builtin/custom_*.py` files are skipped with a `legacy custom tool … ignored` warning, never imported. `install_package` stays, now in its own small `packages` extension. The `system.tool_quarantined` notice is gone with it.

- refactor(skills): the skillmaker tools are retired. `create_skill`, `update_skill`, `add_skill_script`, `add_skill_reference`, `remove_skill_script` and `remove_skill_reference` are gone; skills are plain `data/skills/<name>/SKILL.md` files. You edit them in the Skills panel; the agent writes them with `bash`, and its system prompt now spells out the file contract. Loading, proposals, manual apply, backups and rollback are unchanged.

- refactor(planning): the feature registry and the feature-eval loop are retired together. `add_feature`, `mark_feature_passed`, `list_features`, the `evaluate` tool, the `eval_auto` post-task hook and its prompt block all revolved around `data/registry.json`, which only the planning tools wrote. The settings `eval_auto`, `eval_threshold`, `eval_max_retries`, `eval_browser_verify` and `plan_review_timeout` are gone (stale keys in `settings.json` are ignored). The deterministic-gate tools stay.

- refactor(scheduling): heartbeats are retired. `set_heartbeat`, `clear_heartbeat`, `list_heartbeats`, `GET|PUT|DELETE /api/sessions/{id}/heartbeat` and `heartbeats_enabled` are gone; leftover heartbeat entries in `data/cron_jobs.json` are dropped at the next start. Cron jobs and the maintenance loop are unaffected.

## v3.1.0 — 2026-09-03

Pernix 3.1 — everything since v3.0.0 (2026-08-26) in one tagged release: a week of field campaigns on the reference box, one commit per finding. The headline arc: **Spaces** (named, coloured groups of long-lived sessions that share directives, memory, workspace and kernel — and, off by default, suggestions for the work you keep coming back to), a native **MCP client** (external Model Context Protocol tool servers, local or remote, as first-class Pernix tools with scout curation and the safety gate), and a **front end built for someone who did not write it**: a light theme, accessibility as a floor, a real phone and tablet tier, the Explorer and Settings regrouped by what you came to do, a resizable sidebar, archive-not-delete with a Storage tab, and a State timeline that tells each turn as a lane, a story and a map. Underneath: the September stability audit (122 findings across 11 passes; the Critical and High ones fixed one commit each with dated regression tests), skill self-healing that actually fires, a change-driven canary suite, outcome-driven adaptive retention, a scout audit and a reflect calibration pass.

Migrations **v30–v35** run automatically. Two defaults worth knowing: the MCP client is on (inert until you add a server), and plain chats idle for 30 days are archived — never deleted — by a daily sweep (`session_archive_idle_days`; pinned chats and chats in a space are exempt from deletion). Gone: the never-used `get_tool_schema`, `delete_skill` and `list_skills` tools, Mermaid (3.3 MB) from the timeline, and `mobile.css` (now `compact.css` for width and `touch.css` for pointer).

Credits: built by Calvin ([@calvincs](https://github.com/calvincs)) with Claude (Anthropic) pair-programming the whole arc — and Pernix itself, which ran the field campaigns on the reference box, surfaced its own failures, and validated the fixes.

- fix(context): looking at an image no longer kills the chat. `view_image` writes its note into the conversation while it is still running, so the note lands between the assistant's call and that call's own result. The pass that fills in tool calls left unanswered by a round that died mid-flight read the note as the end of the round, stubbed a call that had already returned, and the stub — a row with no message id — crashed the turn before it reached the model. Because message order is stored, every later message in that chat crashed the same way within milliseconds and its Context tab returned 500. Answers are now matched by call id across the whole conversation rather than by what sits next to what, and the context compiler no longer assumes every row it holds came from the database. Chats already stuck recover on their own.

- fix(workspace): a folder holding a circular symlink can be deleted again. Before removing a directory the Explorer walks it and refuses any link that points outside the workspace; a link pointing at itself raises rather than answering, so the whole delete came back 500 and the folder was stuck for good. Links that cannot be resolved are now passed over — they have no target to escape to, and the delete unlinks them without following — while a link that really does resolve outside the workspace is refused exactly as before.

- feat(spaces): Pernix notices work you keep coming back to and offers to make a space for it — off by default (Settings → Autonomy & idle work → **Space suggestions**; migration v35, guide: `docs/guides/spaces.md`). At idle, at most once a day and only once ten new chats have appeared, one background-model call groups the last 30 days of ordinary chats by the kind of work they are, and a code gate keeps only the substantial ones: five chats over three distinct days, nothing that reads as small talk, nothing already pending or declined, two per scan and five waiting at a time. A survivor lands as a sparkle row under Spaces in the sidebar — *Suggested · Fact checking*, or *3 chats belong in Pernix* — plus one notification. Opening it gives a review sheet: the name and colour, a tick per chat, and, where that kind of work would benefit from a standing instruction, the drafted directive shown as the current default with the addition appended — editable, or droppable with "Use the default instead". Accepting creates the space and its workspace folder, writes only the directive files you kept, and moves the chats you left ticked without touching their recency; **Don't suggest this** declines the grouping and remembers its topic and its chats, so the same habit is not proposed again until you clear it from the **Declined** list in settings; a suggestion you ignore expires after 14 days and can come back. Nothing is created, moved or written without your click — a scan's only side effect is a pending row and a notification. `GET|DELETE /api/space-suggestions`, `GET /api/space-suggestions/{id}`, `POST /api/space-suggestions/{id}/accept|reject`, `POST /api/space-suggestions/scan {dry_run}` (the settings section's **Scan now** preview runs the last one).

- feat(sidebar): a space looks like a space, and the list below it says where it starts. Every open space now draws a thin rail in its own colour down its left edge, from its first row to its "Show all" button, and everything inside — the Today/Yesterday buckets, the sessions, their workers — sits one level in beside it, so a row still reads as "inside YouTube" after its bucket header has scrolled away. The buckets inside a space are sentence case ("Today") where the list's own are uppercase ("TODAY"), and a **Sessions** heading with a hairline now marks where the last space ends and the ordinary list begins. The heading only appears when there is a seam to mark — at least one space above it and at least one session below it. The cost is ten pixels of title width inside a space; nothing nests any deeper than before.

- fix(sidebar): session titles get the width back. The row's five hover controls — copy id, pin, rename, move to space, delete — kept their 24px targets inside the line, which in a 270px sidebar left the title about seven characters and made two conversations impossible to tell apart. They are an overlay now: out of the line, fading in over the title's tail when you point at the row or tab into it, still 24px when you aim at one, and no longer clickable while invisible. A pinned session keeps a small pin in the line, since the toggle that sets it is now hidden at rest.

- fix(sidebar): space names get the width back too. A space header's three controls — new session, space settings, delete space — were laid out in the header whether or not you were pointing at it, so a 270px sidebar showed about seventeen characters of a space's name and two long names read the same. They move into the same kind of overlay the session rows use: the name now gets the full width of the header, and the three controls fade in over its tail when you point at the header or tab into it. Each is a proper 24px target when it appears — they were 12 and 18 pixels wide before, well under the floor every other control was given — and none of them can be clicked while invisible. Tab still reaches all three, in the same order. Under a finger nothing changes: the header keeps its "+" and its overflow button at full size.

- feat(sidebar): the sidebar's width is yours to set. Drag its right edge — anywhere from 200px to whichever is smaller, 520px or 45% of the window — and the width is remembered in that browser and applied before the next load paints. Double-click the edge to put it back. The edge is also a keyboard control: focus it and the arrow keys move it 16px at a time, Home and End go to the ends. Under a finger, and in a window narrow enough for the sidebar to be a drawer, there is no handle and nothing changes.

- feat(timeline): the state machine as a map of its own, and it all moves with the turn. The Graph tab is now Map: the ten states and their thirty-one transitions hand-laid as one SVG, painted straight from the state palette (no colour bridge to break, and no more dark box for idle on the light theme), the edges this session took drawn solid with their counts, the current state lit. Mermaid is gone, and 3.3 MB with it. While a turn runs, the lane's last segment grows and its clock ticks, tool calls land as ticks the moment they start, the map's lit state follows each transition, and the story's Act card fills in call by call, with the server's record replacing the live sketch once the turn ends. Reduced motion keeps every update and drops the pulses.

- feat(timeline): a lane of turns, and the story of the one you pick. The State timeline opens on a new Lane tab: one row per turn, the turn's phases as proportional segments in the state palette, tool calls as ticks with errors in red, the duration at the edge, and a running turn marked as such. Pick a row (click, or arrow keys and Enter) and the Story below tells that turn in the agent's own words, in the order the machine ran it: Plan (the scout's approach, the tools it chose and why, what it recalled), Act (the calls with latency, the tokens, the model), Verify (the reflect verdict and reasoning, the gates with their commands and exit codes), Remembers (compaction summaries and notices). The Timeline list's turn headers open the same story. Data comes from the new per-turn endpoint; the Graph tab is unchanged for now.

- feat(api): one record per turn for the timeline. `GET /api/sessions/{id}/turns` (newest first, `before_turn` paging) assembles, server-side, what the agent produced in each turn: the phases with durations, every tool call with latency and the executor's error flag, the scout report, the reflect chain, the eval gates, compaction summaries, notices and token totals. Two corrections to what the old timeline computed: a turn's elapsed no longer includes the idle time before its prompt arrived, and a tool call counts as an error when the executor said so, not when its output happened to contain the word "traceback".

- feat(sidebar): the list scales. Hiding a type in the legend now changes what the server sends (`GET /api/sessions?exclude_types=canary,…`), so a hidden type no longer eats page slots — on a box where 277 of the first 500 rows were canary runs, page one is now the sessions you actually look at; the legend keeps the hidden type's count from a `type_counts` census. Inside a space, sessions fall into the same Today / Yesterday / This week / This month / Older buckets as outside, "Older" starts folded, and past 15 rows a "Show all N" control folds the long tail.

- feat(sessions): archive, not delete. A chat can be archived from its row (the hover controls on a desktop, the `⋯` sheet on touch) or from a space's actions ("Archive idle sessions…"). An archived chat leaves the sidebar and its space group, keeps every message, still turns up in search with an "archived" chip, and opens read-only with a Restore control. The legend gains "Archived (N)" to show them in a collapsed group. A daily sweep archives plain chats idle for more than `session_archive_idle_days` (default 30; pinned chats are exempt; chats in a space are archived, never deleted), and `session_delete_archived_days` (default 0 = never) hard-deletes chats archived longer than that. `GET /api/sessions?archived=1`, `PATCH /api/sessions/{id} {archived}`, `POST /api/sessions/archive-idle {days, space_id, dry_run}`. Migration v34 adds `archived_at`.

- feat(settings): the Storage tab owns the archive: both knobs live there, with "Archive idle chats now" and "Delete archived chats older than…" as preview-then-confirm actions, and the sweep counters in the ledger. `POST /api/storage/prune-archived {days, dry_run}` (dry run by default).

- fix(backup): two backup directories, both reported and rotated. Besides `data/backups`, an older `data/.backups` still receives a snapshot on every deploy; it held 2.7 GB in three naming schemes, one of which (`sessions.20260825T183703Z.db`) rotation did not even recognise. The Storage tab shows it as "Pre-deploy copies (legacy)" with its own preview-then-confirm rotation; `GET /api/storage` reports `legacy_backups`, and `POST /api/storage/backups/rotate` takes `dir: primary | legacy`.

- fix(health): `sessions_active` in `/api/health` now counts sessions doing work (mid-turn by the state machine, canaries excluded), and `sessions_loaded` carries the old number, sessions held in memory. The old field read nine on an idle box.

- fix(sessions): the session purge sees the whole table and deletes only what it says. `POST /api/sessions/purge` used to read the 1,000 most recently updated rows, so on a box with 1,032 sessions the 32 oldest chats were invisible to it, and it deleted every session type, pinned chats included. It now selects plain chats only (never pinned, never in a space; automation sessions keep their own retention), takes `dry_run: true` and answers with the same counts, sample titles and skipped tallies the real run uses.

- feat(settings): a Storage tab. Sessions by type, database size with what a compaction would reclaim, the backup snapshots with a preview-then-confirm rotation, a Compact database action, and the Session Cleanup section moved here from Environment & network with its Preview now asking the server. `GET /api/storage`, `POST /api/storage/backups/rotate`, `POST /api/storage/optimize`. Compaction checkpoints the write-ahead log so the file actually shrinks.

- fix(backup): snapshot rotation counts every snapshot it ever wrote. Three generations of the backup script named files three ways, and rotation only saw the newest naming, so 2.7 GB of copies of a 168 MB database had accumulated. `scripts/backup.py --dry-run` lists what rotation would remove.

- fix(theme): the State timeline's graph gets its colours back. Every state box and label had gone black: the palette tokens became `color-mix()` expressions, the browser reports those as `color(srgb 0.81 0.85 0.86)`, and the token-to-hex helper read the 0–1 floats as 0–255. The helper now resolves any colour syntax through a canvas. A second fault found on the way: under reduced-motion the same helper read a colour mid-transition, which collapsed the whole palette (sigil and editor included) for those users.

- fix(status): the "Scout: N tools · 1.2s" line no longer lingers over the chat on a phone. On touch the status line is a strip floating above the composer, and the only thing that cleared the scout summary was the answer's first streamed token — so a turn that ran tool calls first kept the box over the transcript for all of them, and a turn that ended without text kept it for good. It now clears the moment the turn moves on (first tool call, first token, or the turn ending), and on touch any status message that states a finished fact fades after six seconds, while in-progress ones (retries, compaction, "Stopping…") stay until their own event ends them. Desktop is unchanged.

- fix(ui): the app's own words catch up with the interface pass. `/help` and the voice-input notices point at Settings → Integrations → Voice Input and at Explorer → Automation → Jobs / Capabilities → Skills, with the folder emoji gone; the Ctrl+K palette names every Explorer pane as `Open Explorer → Group → Tab` using the labels the panel shows (Servers, Self-checks, Goals, Learning), derived from the Explorer's own table so the two cannot drift again, while `canary`, `telos`, `mcp` and `adaptive` still find them; and closing Settings with unsaved edits asks with the app's own dialog (Keep editing / Discard) instead of the browser's confirm box.

- feat(ui): the interface pass — three phases over the whole front end, aimed at someone who did not write it. Nothing about agent behaviour changed:
  - **Accessibility as a floor, not a polish layer.** Landmarks, a page `h1`, a skip link, a global `[hidden]` rule, and `prefers-reduced-motion` honoured; every icon-only control named; disclosures, tool rows, sidebar rows, status controls and the Explorer/Timeline operable from a keyboard with a visible focus ring and 24px targets. New `static/js/a11y.js` gives the app real modal overlays (focus trap, `inert` behind, restore on close, Escape) and one live region, so what a sighted user reads off the screen — a turn finishing, a job failing, a save landing — is announced instead of silent. Global shortcuts stop firing through an open dialog, and the offscreen sidebar drops its `inert` when the drawer takes over.
  - **One button system, one icon language, honest contrast.** `static/css/buttons.css` replaces inline `style=` attributes and the near-duplicate `.btn-sm` variants with one set of classes; `static/js/icons.js` replaces the text glyphs and per-panel SVG snippets with one inline set every panel and the status bar draw from. Text contrast raised to AA, one pulse keyframe, one transition vocabulary.
  - **Light theme.** A complete light palette in `tokens.css`, every colour in every stylesheet resolved through a token (canvas, editor and diagram included), a System / Dark / Light control under Settings → Providers & models → Appearance (browser-local — it belongs to the device, not the agent), and `theme-boot.js` applying the stored choice before first paint so there is no flash.
  - **Explorer: two levels of navigation.** Nine flat tabs become five groups — **Files / Knowledge / Capabilities / Automation / Self-tuning** — with sub-tabs underneath. Leaf keys are unchanged, so every existing deep link still lands. Every empty state now says what to do next instead of showing an empty box, and Explorer failures reach the user instead of the console.
  - **Settings: grouped by what you came to do.** One 21-section "General" tab plus four specialists become six — **Providers & models / Agent behaviour / Autonomy & idle work / Tools & safety / Integrations / Environment & network** — with a search that spans all six at once. Every field appears exactly once (the grouping is a `tab` key on each section, so a field cannot be listed twice or dropped), old deep links alias to the new tabs, and controls now show their default, range and unit read from `GET /api/settings/schema` instead of a hardcoded copy in the browser.
  - **User-facing names, internal terms kept.** Scheduled, Large-input runs, Self-checks, Servers, Learning, Goals — with cron, RLM, canary, MCP, adaptive and Telos riding along in tooltips and section titles so search, the docs and the code still connect.
  - **Editing that cannot silently lose work.** The workspace, skill and memory editors send the mtime they read back as `base_mtime`; a save whose base is stale is refused with a 409 and the user is offered Reload or Overwrite instead of one of the two versions vanishing. All three ask before discarding unsaved edits, as does Settings.
  - **Destructive actions ask once, in one voice.** Every `window.confirm()` and `alert()` is gone: one shared confirm dialog, one stacked toast primitive (`feedback.js`), and deleting a session is undoable from the toast rather than a point of no return.
  - **Transcripts that read like they streamed.** Replay draws a tool round the way the live stream drew it; a turn lost in an SSE gap says so; the empty streaming bubble is cleared on every turn-ending path; earlier messages load by prepending (`before_id`) instead of re-rendering the whole transcript; every answer carries a chip naming the model that wrote it and what it cost.
  - **Sessions, workers, palette.** One worker card per fan-out with a strip that updates in place and a revive on dead chips; a worker or RLM view says which session it belongs to; the session list reaches past the 500 most recent instead of stopping there; memory browses at corpus scale (paged search, **Load more**, strong/good/weak labels); and the Ctrl+K palette runs commands as well as finding sessions.

- feat(ui): the mobile and tablet pass — the same interface on a phone, a tablet and a monitor, with the device tier decided by two questions instead of one (design notes: `docs/internals/web-client.md`):
  - **A real tablet tier.** "Mobile" used to mean one thing, so a 1180px iPad in landscape got the phone layout. Layout now follows the viewport (under 900px: drawer, sheets, full-screen Explorer) and input follows the pointer (finger: 44px targets, 16px inputs, no hover-only controls), independently. A landscape iPad keeps the docked sidebar and puts the Explorer beside the conversation, at touch sizes. Recognising an iPad at all takes JavaScript — iPadOS desktop mode reports a Mac, `hover: hover` and `pointer: fine`, so no media query can see one.
  - **One menu per row instead of hover-revealed icons.** Sessions, spaces and Explorer files carry a single `⋯` control that opens an action sheet naming every action in words; on a phone the session header's title opens the same sheet rather than turning into a rename field under your thumb.
  - **The model picker is a bottom sheet below 900px** — full width, 48px rows, a scrim and Escape — instead of a menu as wide as the longest model id hanging off a 19px badge.
  - **The file editor is a plain textarea on touch**, never Monaco: native selection handles, 16px text, and lines that wrap instead of demanding a horizontal scroll nobody can aim at.
  - **Keyboard sending that suits the device.** Ctrl+Enter / Cmd+Enter always sends, on every device — the answer for a tablet with a keyboard. Enter sends under a mouse and adds a line on touch (where it is the on-screen keyboard's newline key), and the default is flippable under Settings → Providers & models → *This browser*, whose two rows are stored in that browser and never synced. The composer's hint always names what the keys actually do.
  - **The worker strip is one line below 900px** — `N workers · M RLM · K finished`, tap for the worker sheet — instead of three rows of 16px chips over the transcript.
  - **Targets, type and edges.** Every control reaches at least 28px (44 where it is a row's primary action) and no text sits under 11px; every input is at least 16px, below which iOS zooms the page on focus and never zooms back. Code blocks get a header strip so the copy button stops covering the first line; code and tables that really do overflow fade at the edge that continues; scrolling tab strips say which way they scroll; the jump-to-bottom button moved off the text it was covering.
  - **`mobile.css` is now `compact.css` (width) and `touch.css` (pointer)**, each gated on its own `<link media>`, and `isMobile()` is gone in favour of `isCompact()` / `isTouch()`. `tools/ui-gate/` drives the app across seven viewports and asserts the tier contracts, the touch floors and an unchanged desktop layout, and `docs/mobile-device-checklist.md` covers what a headless browser cannot: the iOS keyboard, native text selection, rotation and VoiceOver.

- feat(api): the endpoints and parameters the interface pass needed (all documented in `docs/api.md`): `GET /api/settings/schema` (per-field type, default, min/max, step, unit, restart, locked); `limit`/`offset` with `returned`/`has_more` on `GET /api/memory/search`; `PUT /api/memory/files/{name}` (`content`, optional `base_mtime`, 409 `changed_on_disk` + current `mtime`) with `mtime` added to the matching GET; `total`/`has_more` on `GET /api/sessions`; `before_id`/`has_more` on `GET /api/sessions/{id}`; `POST /api/jobs/{name}/run` and `POST /api/jobs/{name}/validate`; the same `base_mtime` → 409 contract on `PUT /workspace/{path}` and `PUT /api/skills/{name}`, with the read side handing back `X-File-Mtime` (workspace) or `mtime` (skills); and a `path` field on `POST /api/upload` so an upload lands in the folder the Explorer is showing.

- feat(spaces): **Spaces** — named/colored groups of long-lived sessions that share their work (migration v33; guide: `docs/guides/spaces.md`):
  - **Grouping + never-roll-off**: spaces render above the time buckets in the sidebar (collapsible, per-space `+`/gear/delete); their sessions leave the buckets entirely and are unioned into the sidebar payload past the 500-row window. Move sessions in/out via the row's space picker — membership changes never touch recency. Space chips in session search and the Ctrl+K palette.
  - **Per-space directives**: `data/agent/spaces/<slug>/{SOUL,RULES,SESSIONS}.md` override the defaults per file (undefined files fall back); modal editor with read-only default → Customize → Revert; compiler and scout both resolve through `core/spaces.directive_path`. Birthdate stays on the default SOUL.md.
  - **Workspace home, not a jail**: bash cwd/HOME and relative paths default to `data/workspace/spaces/<slug>/` via a new `WORKSPACE_HOME` ContextVar; read/write roots stay global (a real `workspace_override` sandbox always wins), and reads prefer the candidate that exists so bare names still find global files. Workers inherit the parent's space + home.
  - **Memory**: writes auto-route to `pernix.space.<slug>.*` (explicit names stay a contract; the routing Jaccard step gained a bucket guard so `space.alpha.research` can never map onto `space.beta.research`); searches from space sessions surface space entries first by ORDER ONLY — the documented score scale is untouched, with a noise-floor guard; consolidation/reroute sweeps never cross bucket boundaries; Memory tab badges space files. `MemoryStore.delete_file` added for cascade deletes.
  - **Cron**: `space_id` rides job `extra_meta`; each firing creates its fresh `Cron:` session inside the space; `schedule_job` inherits the calling session's space (`space_id="none"` opts out); Jobs tab shows a space chip and the add form a space picker. Fixed en route: pinned `Cron:` sessions are now excluded from the 7-day title sweep, and `/api/sessions/purge` skips space sessions.
  - **Shared kernel per space**: all member sessions share one REPL kernel (`space-<id>` registry key, cwd pinned to the space home); the mid-turn eviction/reap guard widens to "any member processing"; member-session delete never purges it, space cascade-delete does; the busy error names the space.
  - **RLM**: runs from space sessions mint under `spaces/<slug>/rlm/`, are listed per-space (`/api/rlm/runs?space_id=`), and `continue_from` resolves run dirs through the registry row so sibling sessions can continue them.

- feat(mcp): native MCP client — external tool servers as first-class Pernix tools (a3ab8e5, ec725d6, 62a87f1, 2caf73d; design: `docs/dev/mcp-integration-plan.md`, guide: `docs/mcp.md`):
  - **Registry-first architecture** on the official `mcp` SDK 2.1.\*: each server configured in `data/mcp_servers.json` (the ecosystem-standard `mcpServers` shape — Claude Code / Cursor / VS Code configs paste verbatim) gets a supervised connection on the main event loop, and its tools register as `mcp_<server>_<tool>` with `source="mcp"` — scout curation, the dangerous-tool gate, per-tool health metrics, post-mortems and Candor grading apply unchanged. Enabled by default but fully inert with zero servers configured (configuring one is the opt-in); `mcp_enabled` toggles hot both ways.
  - **Transports**: stdio (local subprocess; `mcp_stdio_enabled=false` = remote-only mode, the supply-chain valve), Streamable HTTP, and the deprecated legacy SSE. Lifecycle: background connect that never blocks boot, exponential-backoff reconnect with one-shot incident notifications, idle stdio suspend/resume (child reaped after `mcp_idle_seconds`, respawned transparently on the next call — validated live), `listChanged` + periodic tool refresh with diff-aware re-registration.
  - **Safety posture**: default level `caution` per tool, server-sent `destructiveHint` escalates to `dangerous` (annotations can never loosen), per-server `safety`/`timeout`/`tool_allowlist` overrides, canary sessions denied MCP outright, descriptions length-capped and provenance-prefixed `[MCP:<server>]` (untrusted text headed for the system prompt), secrets only as `${VAR}` references into `.env` — literal-looking tokens in config are rejected.
  - **Surfaces**: Explorer → Capabilities → Servers (MCP) (status dots, paste-import with dry-run Test, per-row edit/reload/toggle/remove), Settings → Integrations → MCP Servers, REST `/api/mcp/*` (list/add/delete/toggle/reload/test), and four agent tools (`mcp_add_server` is dangerous-gated; `mcp_list_servers`, `mcp_reload_server`, `mcp_remove_server`). Private-to-the-box deployment patterns (sibling container on the compose network with no published ports; host process bound to the docker gateway IP) documented in `docs/mcp.md` after live validation.
  - **Core changes**: `ToolRegistry.unregister()`; safety overrides in `tools.json` are now retained for tools that register after boot (previously a user's override on any late registrant was silently dropped on the next save); the no-scout fallback surface excludes `source="mcp"` tools except ones the session already used.
  - Fixes from live burn-in: the refresh sweep no longer races the idle reaper (spurious "Connection closed" warning every suspend), and anyio TaskGroup wrappers are unwrapped to the real cause everywhere a person sees an error ("All connection attempts failed", not "unhandled errors in a TaskGroup").

- fix(scheduling,memory): two bugs from the 2026-08-31 curiosity-drive session audit (1537815d412f):
  - **Phantom coalesced catch-ups.** The boot-time missed-run counter rebuilt the cron grid with a hardcoded UTC timezone while live job triggers run on the container's local zone (`from_crontab` with no tz → America/Chicago) — five hours of every day the two grids disagreed, and any restart in that gap dispatched a catch-up for a slot that had already fired (the 17:00 UTC slot completed at 17:03; an 18:30 UTC deploy restart "coalesced" a nonexistent 18:00 UTC slot, spawning a spurious run and run-numbering confusion). `_count_missed_fires` now counts on the job's own live `job.trigger`, so the grids can never disagree, DST included.
  - **remember() honored over content gravity.** `_resolve_file_name` filtered its exact-match candidates to `entry_count > 0`, making an explicitly named EMPTY file invisible — its first entry could never land by name — and the content-dominance step then hijacked the write to whichever file already held similar entries, self-reinforcing with every mis-route (pernix.findings sat at 0 entries while 4 runs' findings were silently diverted to a look-alike file; reflect burned two retries on it). Exact match now sees all known files (explicit writes to archived files still flow to add_entry's revive path), and a valid explicit name that matches nothing existing is honored instead of content-routed: an explicit target is a contract, not a hint. Content-based placement still decides when no file is named.

- feat(refine,skills,snooze,db): skill self-healing — when a skill fails and a session finds a workaround, the loop that folds the workaround back into the skill now actually fires (audit of session 83dc931a8596: youtube-whisper failed 5×, the CPU-on-llm-host workaround succeeded, and the skill was only fixed because the user asked — zero refine proposals had ever reached the table). Five pieces:
  - **Multi-signal skill attribution.** `_identify_active_skill` detected only `load_skill` tool calls, but scout-planned sessions run skill scripts directly and never call it — so refine silently dropped every proposal it wrote. It now also attributes from `skills/<name>/` path references across assistant/tool/scout messages and from registered skill names in the scout plan, validated against the registry (a stray path can't route a proposal to a nonexistent skill). `load_skill` still outranks both.
  - **Re-armable refine watermarks** (migration v32). `refined:{sid}` stores the max message id seen at selection instead of a timestamp — a session that grows (ask_user answered, resumed, workaround found late) qualifies again instead of being one-shot graded mid-story. Legacy ISO watermarks convert to "processed up to now" so nothing re-refines on deploy. Refine's selection also stops treating `awaiting_user`/`awaiting_workers` as idle: mid-task pauses aren't finished stories, and the re-arm makes waiting safe. Proposals dedupe against existing non-rejected rows per skill so re-refines can't mint the same change twice.
  - **Failure-arc evidence.** Refine's prompt saw only the last 8000 transcript chars — a long session's failure→workaround arc never fit. Failing tool/job results (Error prefix, `state=failed`, tracebacks, non-zero `exit=`) are now extracted chronologically (re-polls deduplicated), paired with the assistant intent that preceded them, and pinned into the prompt with a machine-signal line ("N failures then success — the workaround is what the skill is missing") alongside the original task and the tail.
  - **Veto-window auto-apply** (snooze Activity 13b). Pending SKILL.md proposals older than `skill_proposal_auto_apply_after_hours` (24; 0 disables) are machine-validated (skill exists + enabled, change ≤ 4000 chars, confidence ≥ 0.6) and applied with a timestamped backup under `data/skill_backups/<skill>/`, status `auto_applied`, day-capped (`skill_proposal_max_auto_applies_per_day`, 5), idle-only, announced as a notification — the SKILL.md counterpart of adaptive's `auto_approve_stale_proposals`, per the snooze philosophy: veto windows + rollback, not approval gates. Proposals whose target skill is gone archive instead of parking forever.
  - **Skill-change → memory re-validation** (snooze Activity 13c). Each enabled skill's SKILL.md + scripts are content-hashed (`skill_content_hash:{name}`, baseline stored silently on first sight); when one changes — auto-apply, in-session agent edit, or human edit on disk — memory entries mentioning the skill are cited into `memory_stale` dream hypotheses (hash-guarded refs, capped 6/skill, deduped against pending, one skill per cycle) so stale claims like "the script lacks a CPU flag" get re-judged by the dream validator instead of contradicting the fixed skill for months.

- fix(scout): four fixes from the 2026-08-28 scout audit (506 runs / 8 days aggregated, 215 graded turns joined, live reproduction before every change):
  - **Hint echo un-starved.** `used_hints` was echoed in 0 of 215 organic graded turns while the mechanism provably works (a live repro with a dead-center-relevant hint bumped the signal immediately) — and routing hints have no other usage channel, so the v3.1 usage sweep would have retired every non-exempt hint at epoch+45d regardless of value. The echo criterion is softened from "actually shaped this plan / do not echo every hint" to "influenced the plan, even partially", the field guidance explains the retention stake, and `used_hints` joins the schema's required list ([] allowed) so emission is the norm and echo density is measurable.
  - **scout.done becomes auditable.** The event (and the persisted scout message) now carries `used_hints`, `task_type`, `execution_mode`, `viability`, `scout_rounds` (new report field — LLM rounds the loop actually spent), and prompt/completion token counts. The audit had to reconstruct all of this from post-mortems; echo density and latency drivers (searching vs prompt size) were unmeasurable per-turn.
  - **Worker-resume turns reuse the suspended turn's scout report** (same mechanism as ask_user answers). Resume scouts measured 17–25s each and every sampled plan restated the action the resume message already mandates. Gap-1 resumes (parent already idle) still scout fresh by design.
  - **The report cache is deleted.** 0 hits in 506 live runs (exact-string key + session + phase + 25%-utilization bucket, 5-minute TTL — real traffic never repeats that precisely). The hint-usage counting that lived in its write path moves to the fresh-report acceptance seams unchanged; `from_cache` stays on the report (always False) for downstream compat; the 2026-08-07 cache-on-retries regression test retires with the cache it pinned.

- fix(reflect): verdict-calibration pass from the 2026-08-27 audit — 63 non-pass verdicts over 5 live days read one by one; ~⅔ were justified, the rest clustered into four repeatable over-strictness patterns, each now addressed:
  - **Plan-literalism (prompt):** the `deliverables` field instruction told the grader to "grade each plan item", which dragged verdicts back toward scout's invented artifacts even though the plan-literalism rules forbid it (field case: a complete inline answer retried because scout's plan wanted a report file the user never asked for). The instruction now states outright that an unmet plan item the user's request doesn't require cannot justify a non-pass verdict.
  - **Punitive process retries (prompt):** completed work is never retried for efficiency/procedure violations (call-cap breaches, forbidden re-reads, stray formatting) — those are pass-with-lessons. Field case: a turn that delivered everything was retried over a 2-call budget breach, and the retry attempt — with nothing left to do — was then failed for "not verifying" work its charter forbade it from re-reading.
  - **Escalate-as-messaging (prompt):** escalate grades the TURN, not the situation — a cron run the verdict itself called "delivered cleanly" was escalated to surface a stale-thread question, poisoning verdict stats with a failure that never happened. Completed turns pass; open questions go in `experience.note`.
  - **Verifier blindness (prompt + mechanics):** a verdict whose only nameable failure is that the *verifier* couldn't see the evidence (elided tool bodies, unrenderable image bytes, sandboxed workspaces) grades pass with low confidence. Mechanically: `_build_evidence` now lists the session's EFFECTIVE workspace (`workspace_override` honored, labeled as a sandbox) instead of always the shared one — a job test-run had been escalated for "ignoring" real-workspace files it could never see.
  - **Materiality floor (mechanics):** new `reflect_nonpass_confidence_floor` (0.5; 0 disables; Settings → Reflect) — a retry/escalate the grader explicitly rates below the floor downgrades to pass-with-lessons, matching the prompt's own "<0.5 = ambiguous" definition. Coerced/malformed grades and grades that omit confidence stay conservative.

- feat(adaptive,scout,synthesis,llm): outcome-driven retention + a real task taxonomy + decoupled cost/latency channels — three lessons adapted from the JIT-Agent paper (arXiv:2608.25593), scoped hard to measure-and-advise: **nothing here routes, switches models, or changes execution**. The pieces:
  - **Failure-dominated retirement.** The adaptive value sweep now reads the OUTCOME half of the `adaptive_entry` signal, not just usage: an entry with ≥ `adaptive_harmful_retire_min_uses` (5) attributed outcomes whose success share is below `adaptive_harmful_retire_max_success` (0.3) retires even though it is used. Usage-only retention had the perverse edge — a harmful hint cited every turn was immortal *because* it was cited. No age/epoch gate (the outcomes are the observed window); candor/user sources stay exempt; deletions stay journaled with one-click rollback. The scout hints block also re-ranks by Laplace-smoothed success share `(s+1)/(n+2)` (unattributed entries neutral at 0.5) before usage, so when the 12-line cap bites, a reliable hint outranks a much-cited failing one.
  - **Task-type taxonomy.** Scout classifies each turn (`task_type`: research | coding | data_analysis | writing | ops | conversational — advisory statistics label, clamped against one shared enum on both parse paths) and reflect stamps it as the post-mortem's `task_category`, falling back to the legacy `execution_mode` stamp for reports that predate the field. `model_route` counters and the `[MODEL ROUTING INTEL]` brief therefore aggregate per real task type instead of per execution mode (whose two live values made every category read "inline"). The brief drops rows whose counters haven't moved in 45 days, so legacy-keyed subjects age out without a migration.
  - **Decoupled resource channels.** Reflect stamps `turn_metrics` (tokens + LLM calls + wall-clock, retries included, anchored on the turn's user message) into every post-mortem; synthesis accumulates per-(model, category) averages in the signal payload (read-merge-write — metric-less observations preserve the totals); the routing brief renders them as "avg ~Nk tok, ~Ns/turn" context. Reward stays the primary signal; the resource channels are observability only.
  - **Fallback-burn watch.** A new snooze activity encodes the 2026-08-19 silent-reroute incident (primary provider key died on rebuild → every call billed to the paid fallback for days) as a standing check: when `fallback_model` served ≥ `fallback_burn_alert_share` (25%) of the trailing 24h's tokens with at least `fallback_burn_min_tokens` (50k) of volume, one high-urgency notification/day fires naming the share, volume, and the compose-level-.env fix. Watch-only; `share=0` disables.
  - **cost_estimate finally written.** `token_usage.cost_estimate` was a dead column (never computed). The stream ladder now prices each usage frame from the new `model_prices` setting (`{model_id: {"in": $/Mtok prompt, "out": $/Mtok completion}}`, exact-id match only); unpriced/local models keep NULL, and the existing per-session cost sums light up on their own.

- feat(scheduling,harness,ui): the strengths-spec follow-up batch — closing the gaps the first batch shipped with, plus Feature 7. The pieces:
  - **Job validate + test-run** (spec Feature 7). Creating or editing a scheduled job validates the spec (cron parse, non-trivial prompt, `allowed_tools` exist — hard errors; unknown model — warning) and stamps the result on the job. `test_job` / `POST /api/jobs/{name}/test` dry-runs the prompt ONCE in a throwaway temp workspace under the job's own model + allow-list (canary-runner mechanics, 5-minute bound), records **no** cron_runs row, keeps the transcript as a `Job test: <name>` session, flags an `ask_user` call as the hang it would be unattended, and lands the outcome as a `job.test_done` event + bell notification + a per-job `last_test` stamp. The jobs panel gains valid/invalid/unvalidated + test badges and a per-job **test** button.
  - **Deploy detection survives same-version rebuilds.** The boot stamp's git-sha half never existed inside the image (no .git baked), so every rebuild between releases read as "no deploy" and the full canary sweep never fired. A content hash over the shipped code (py/js/css/html, deterministic) now stands in when git is absent — the stamp changes exactly when the code does, hand-patched containers included.
  - **The nudge is measured.** Each forced follow-up records whether the agent then acted or re-idled — one aggregate `scout_signals` row (`forced_followup`/`global`) plus a `turn.forced_followup_outcome` event — so a week of live traffic answers "is this feature earning its keep" with one query.
  - **Dead workers get a UI home.** The worker strip now keeps up to 4 recently-finished workers as dimmed chips (kind + termination reason) with a ↻ revive button wired to the resume endpoint — revival was tool/API-only before.
  - **Gate hardening**: `enum` membership is enforced (after coercion, so `"5"` still matches an integer enum) and array parameters validate their scalar item types with per-element coercion — both reject in-round with the constraint spelled out.
  - **Resume parity**: `resume_worker` gains `auto_resume_parent` (watch-set registration, same contract as spawn) and extends the parent's LLM wall-clock on revival so revive-then-await doesn't die on the parent's spent clock.

- feat(orchestration,harness): four capability adds from the strengths-spec review (DB schema → **v31**: `sessions.model_override` + `sessions.worker_kind`). The pieces:
  - **Typed worker kinds.** `spawn_worker(kind=...)` selects a named bundle — role preamble, an *exclusive* tool allowlist (enforced at the existing two charter points: schema intersection + executor refusal), a default model, and verification criteria reflect grades against. Built-ins: `research`, `code`, `explore`, `debug`, `transform`; operators override or add kinds via `data/worker_kinds/<name>.json` (re-read per spawn, `"model": "background"` resolves the Background role). `research`/`explore` also get a cheap deterministic gate in `get_worker_result` (`# KIND GATE` warning when a summary names zero sources / zero file citations). `retry_worker` replacements inherit the kind; `worker.started` events, `check_workers` lines, worker-strip chips and the `/workers` API all show it.
  - **Resumable workers.** `resume_worker(worker_id, note?)` unifies "bring the worker back": paused → released (unchanged); cancelled / errored / round-capped / reaped / restart-lost → **revived** from persisted state — history rehydrates (compacted if long), the kind allowlist and pinned model are restored on `get_or_create` (the v31 columns), a vanished model falls back to the default with a model-visible note, the stale summary stamp is cleared so an old `# CANCELLED` header can't shadow the new result, the worker re-attaches to its parent, and a continuation turn starts carrying the note. Emits `worker.resumed`; `POST /api/sessions/{id}/workers/{worker_id}/resume` revives too (optional `{"note"}` body) and now checks parentage against the DB row so it works after a restart.
  - **Forced follow-up nudge.** A turn that ends with a future-intent tail ("Next, I'll update the settings file.") and no tool calls gets one bounded in-turn nudge naming the unfinished item (active goal objective, else the model's own announced intent) instead of ending the turn and paying for a reflect retry. Deliberately narrow trigger: last-two-sentences scope, trailing questions and courtesy closers ("let me know if…") never fire it. `forced_followup_enabled` (on) / `forced_followup_max_per_turn` (1, bounds 0–5), surfaced in Settings → Agent; emits `turn.forced_followup`.
  - **Pre-execution argument validation.** The tool-call gate now type-checks arguments against the live JSON schema before dispatch: numeric strings / `"true"` / scalars-for-strings are coerced with a `[note: coerced…]` prefix on the tool result, unknown parameters are dropped with a note instead of reaching the tool, and uncoercible mismatches are rejected in-round with the expected type spelled out — no more burning a full round on a TypeError-shaped tool error. Gate actions (alias rewrites included) emit `tool.call.intercepted {action, reason}`; alias rewrites get a visible system line in the UI.
- feat(adaptive,dream,telos): the value redesign — content gates, a usefulness signal, self-curation, and the TELOS carve, from the 2026-08-27 live audit (21 of 24 policy slots held Dream narrative complaints auto-approved unread; ~2,300 tokens of adaptive content in every turn, uncapped; no per-entry benefit signal anywhere; TELOS 89% question abandonment with a goal tree of one root node). No migrations. The pieces:
  - **The actionability floor.** `core/adaptive/lint.py` under every machine producer: narrative shapes refused, negative tool claims require the fix clause, policy/hint content must carry a directive. Dream's two adaptive channels pass a promote-time rewrite gate (imperative rule or `reported:not-actionable`, terminal, finding stays in the dream report); refine's contract gains Do-NOT-capture rules + a worked example + a mechanically-enforced confidence floor and 2-edit cap; telos hints drop the "Supported hypothesis" framing and must pass the lint or stand as claims. One-shot cleanup script `scripts/adaptive_cleanup_narratives.py` retires the standing pre-lint noise (journaled, rollbackable).
  - **The usefulness signal.** Rendered entries carry ids; scout echoes `used_hints` (counted once at the fresh-report seam), reflect cites `cited_policies` against a new id-carrying evidence section; both land as `adaptive_entry` rows in `scout_signals` (no migration) and surface as usage badges in the Explorer's Self-tuning → Learning (Adaptive) tab.
  - **Self-curation.** `retire_unused_entries`: zero-use entries retire after `adaptive_usage_retire_days` (45) of *instrumented* life (usage epoch stamped on first run — pre-instrumentation entries get a full observed window); `prompt_note` gains its first retirement loop (90d TTL backstop). Passive-only suspect flags auto-clear after `adaptive_suspect_ttl_days` (7) — they could never self-clear by construction. Cap-reached notifications dedup per producer per day; approved-proposals-that-applied-nothing annotate their rationale. Rendering is capped: scout hints ranked by usage, 12 lines/1.6k chars with a truncation marker (making `search_adaptive`'s trigger real); the agent block capped at 12 policies with deterministic source priority (user > refine > candor > telos > dream), prefix-cache-safe.
  - **Authorship.** `POST /api/adaptive/entries` + an Adaptive-tab form (human: immediately active, journaled, deliberately unlinted) and the `adaptive_note` agent tool behind `adaptive_agent_notes_enabled` (lint, 2/day, prompt_note+routing_hint only, normal pipeline + tripwire).
  - **Carves.** `worker_spec` removed end-to-end (fully-built consumption, zero live rows, no reachable producer; −2 DB reads/compile). TELOS loses its goal-DAG half — ordo/binding/hevel/reconcile/discharge (~950 LOC + 6 settings + the goals API/tab) — all provably no-ops with a root-only tree; deletion also removes the binding-ack daily-renotify bug and the never-written `closed` question state. **Two regression tests are deleted with the modules they pinned:** `test_2026-08-07_telos_reconcile_bounds_check` and `test_2026-08-07_introspective_measurement_honesty`. Old `data/telos/ledgers/first_person/` directories on disk are inert and may be removed by hand.
  - **TELOS yield + perf.** Tool-failure questions mint only when Candor has no record (kills the abandoned-question class), open questions cap 120→24, one OPEN line of inquiry per source; the turn-end hook does one corpus scan instead of six, `TelosStore.open()` ensures dirs once per process, the compiler's drive block is fully behind its 60s TTL.
  - **System-wide hygiene.** Notifications get retention (`notification_retention_days`, pruned from snooze + the maintenance tier), an opt-in per-day `dedup_key`, and a bounded read. The compiler mtime-caches directive files (SOUL.md was read twice per compile, up to 100 reads per turn).

- feat(canary): the canary suite becomes **change-driven** — a ground-up redesign after a 15-day live audit showed the suite saturated (99% pass rate), 80% of run volume re-testing tasks nothing had touched, and the tripwire's canary signal mathematically unable to fire (one failure among 8 canaries = a 12.5% drop against the 0.15 aggregate delta; the armed auto-rollback had never run once). The DB schema lands at **v30** (`canary_runs.outcome` + `error` — timeout/error/noop stop masquerading as gate failures; legacy failed rows keep outcome NULL and never feed the tripwire). The pieces:
  - **Per-task tripwire.** A non-flaky canary whose trailing `canary_baseline_runs` (now 5) runs before the apply were all green testifies on its own: a post-batch `gate_fail` is confirm-rerun once inside the same sweep; two gate_fails = confirmed regression (auto-rollback eligible), one = suspect-only. Timeouts/errors/noops neither trip nor certify. `canary_regression_delta` survives only for the passive post-mortem signal.
  - **Heartbeat instead of nightly full sweeps.** The scheduled job runs the `canary_heartbeat_per_night` (2) least-recently-run active canaries. Post-batch probes are targeted: canaries whose `covers:` matches the batch's edit kinds first, `sentinel`-tagged ones riding along, capped at `canary_post_batch_max` (4). Full sweeps (model swap via either switch path, deploy detection via a boot version stamp, "Run all") run everything including parked canaries and retry instead of being eaten by the sweep lock.
  - **Parking replaces cadence demotion.** After `canary_park_after_passes` (25, renamed from `canary_retire_after_passes` — a hand-saved old value silently reverts to the default) consecutive passes a canary is parked: off the heartbeat, still in the suite, still coverage/full/manual-run, auto-unparked by any red run. The 2026-08-07 "retirement starved the tripwire" regression pin is consciously revised to the successor invariant: parked, never removed. `canary_max_concurrent` (dead config) is deleted.
  - **Full lifecycle control.** CRUD API (`POST /api/canary`, `GET/PUT/PATCH/DELETE /api/canary/{name}`, `POST /{name}/reviewed`) and matching Canary-tab controls: create (allowlist-proof verdicts as warnings, never blockers), edit, park/unpark, mark reviewed, retire into `.retired/` with the purge grace window. One-off **probes** (`max_runs`/`expires`) run, report a pass/fail tally notification, and retire themselves — exempt from the Goodhart lock because retirement-with-tally IS the report.
  - **Skills finally get measured.** A sha256 watermark per SKILL.md (`snooze_state['skill_hash:*']`) detects every mutation path including hand edits; a changed skill fires one targeted sweep of its covering canaries at idle. A skill can embed its own behavioral test as a `verify:` block, materialized as the managed canary `skill--<name>` and resynced/retired with the block. Verify gates execute on the host and SKILL.md is machine-editable, so they must pass the same allowlist proof as canary auto-admission.
  - **Canary sessions are tool-allowlisted** (computation + reads only, enforced at the three existing charter points): machine-authored prompts and injected skill bodies cannot reach workers, jobs, notifications, or skill/tool/memory mutation. The executor's allowlist refusal wording is generalized accordingly.

## v3.0.0 — 2026-08-26

Pernix 3.0 — everything since v2.9.0 (2026-06-11) in one tagged release. The headline arc: **long-running autonomy** (deterministic gates, persistent goals with budgets, heartbeats), the **persistent session kernel** (a per-session Python REPL whose variables survive turns, compaction, and restarts), **RLM recursive processing** with live trace visibility, **semantic memory retrieval** (hybrid BM25 + vector with wiki-links), the introspection-and-self-improvement stack (**Candor**, **Dream**, the **canary suite**, the governed **adaptive layer**, and **Telos**), **background jobs** for detached long compute, **voice input**, **view_image** (the agent can look at images it renders), a native **OpenAI-compatible provider**, and model roles consolidated to three (Primary / Background / Backup). Removed: the never-used **workflow engine** (see docs/upgrade.md for the conversion table) and the six-role model scheme. The DB schema lands at **v29**; migrations run automatically on first start.

Credits: built by Calvin ([@calvincs](https://github.com/calvincs)) with Claude (Anthropic) pair-programming the whole arc — and Pernix itself, which ran the field campaigns on the reference box, surfaced its own failures, and validated the fixes.

- feat(tools): view_image — the agent can look at what it renders. The compiler inlines image bytes for exactly one location (an `[attached:]` reference in the latest user-role message, vision models only) and every agent-side path was text, so agents ground ASCII coordinate tables for hours while the answer was visible at a glance in their own PNG renders (ARC-2 field case 136b0064). `view_image(path)` validates the file (allowed roots, extension, inline byte budget) and inserts a clearly-labelled synthetic user-role note carrying the `[attached:]` reference — next round that note is the latest user message and the existing battle-tested expansion delivers real pixels, with no compiler or provider changes; the label states it is harness-injected on the agent's own request so reflect never quotes it as the human. Follow-up fix, same release: the note now stamps `metadata.injected` like `/api/chat/inject` — without it the turn-scoping filter silently dropped every note (and every image) from the live compile; a falsifiable end-to-end smoke (render a SECRET color, name it) cornered the drop and now pins the stamp

- feat(ui): bell items link back to their source session — a notification said something happened but not where. Each notification and agent question in the bell panel now carries a monospace session-id chip in its header; clicking it closes the panel and opens that session

- feat(harness): ARC-2 review fixes — five field failures from the 136b0064 campaign, each fixed at its mechanism. **Budget is not failover**: a per-session LLM time-limit error no longer triggers a model failover (switching models cannot buy time on a spent clock) — previously the fallback's own quota-403 masked the budget error so the BUDGET_EXHAUSTED soft-landing never ran; plus a quota circuit breaker (`provider_quota_cooldown_s`, default 600s) refuses failover to a model that 403'd on an exhausted key while the original error survives. **RLM cancel fidelity**: a child death during an active cancel reports "cancelled", not "failed: Broken pipe". **RLM orphan surfacing** (migration 29, `rlm_runs.surfaced_at`, history backfilled): a terminal run whose tool result was abandoned by a turn teardown is announced once as a system note on the next turn, with the partial answer and a continue_from pointer. **Plain checkpoint names**: bare `STATUS.md`/`NOTES.md`/`NEXT.md` join the `*_STATUS.md` scout-surfacing convention (a checkpoint file sat invisible next to the feature built to surface it). **StuckDetector Signal 13**: ≥8 consecutive repl/bash results that each falsify another candidate fit queue a one-time hypothesis-CLASS escalation hint (per-element → relational → sequential/recursive → global). **Distill grounding guard**: a <10%-grounded enumerated candidate gets its claim prefixed UNVERIFIED and high weight clamped to normal, and recall headers render the marker — "solved it" at 1% grounding was being recalled as authoritative

- fix(llm): the openai provider honors `vision_model_overrides` — supports_vision was derived purely from OpenAI name prefixes, so a self-hosted multimodal model behind vLLM was treated as text-only and images were dropped from the compiled context; the ollama path already honored the override list

- fix(settings): raise the edit bounds for deep work — max_tool_rounds 100→1000 and rlm_max_iterations 100→1000. The settings API silently reverted Calvin's 500s ("rejected by the server... out of range"); both ceilings dated from the pre-campaign era, and the floor plus round-cap-continuation machinery keep runaway risk bounded

- feat(harness,ui): the second ARC-3 sweep batch — six approved fixes. **Workers get kernel steering**: the worker charter now carries the hold-live-state-in-repl guidance (nine solver workers ran repl:0, paying the cold-start tax every probe). **Round-cap continuation**: a turn that exhausts max_tool_rounds while healthy (tools ran, no error, no stuck spiral) receives `round_cap_auto_continue` (default 1) fresh round budgets with a transcript notice and an LLM-wall extension — the cap had become the binding constraint agents burned cognition managing. **Grind detector sees bash**: Signal 12 now counts file paths inside cat/sed/grep/head/tail commands, so the rlm_process hint can fire on how agents actually read big files. **Reflect guards**: a grade missing its verdict coerces to retry (matching the invalid-verdict precedent — absent data must not read as approval), and a contentless "pass" on a substantial turn (≥5 tool calls) gets one re-prompt, then an explicit low-confidence marker. **Questions become an audit trail** (migration 28): answering marks answer/answered_at and keeps the row; the pending queue filters answered rows; retention pruning unchanged. **Bash log-noise collapse**: runs of identical output lines (6+) collapse to the first three plus a count — 54 identical API-key banners drowned one session's solver output. **UI: active dots blink again** — the sidebar's activity check still read the legacy `state` column, which stopped updating when state_v2 landed; activity now derives from state_v2 (processing/scouting/finalizing/awaiting_workers) with the legacy fallback for RLM view sessions

- fix(tools): the bash timeout error now points at job_start. First A/B field case from the harness-v2 cn04 retest: the agent ate a 600s and a full 1800s solver timeout without ever considering the job tools — the scout-time LONG COMPUTE rule doesn't reach the moment of need, so the pointer now rides the timeout error itself (mirroring the RLM truncation hint), gated on jobs_enabled

- feat(harness): the ARC-3 findings implementation — four phases from the 13-session friction study (approved "do all", vision experiment deferred). **Background jobs (Phase A)**: job_start/job_status/job_tail/job_kill make detached long compute first-class — output captured to a log, completion durable via an exit-code sidecar (survives server restarts; zombie-aware liveness), wall-clock capped by coreutils timeout, whole-group kill, per-session concurrency cap, same rlimits as bash; job_status/job_tail register idempotent=False so time-varying polls never dedup-cache; scout gains a LONG COMPUTE rule and bash's docstring points heavy compute at job_start (field: 15+ bash timeouts across the campaign, nohup+pkill hand-rolls condemned by the agents' own reflects). **Knowledge reuse (Phase B)**: new `stateful-env-reverse-engineering` skill encoding the probe→model→replay-validate→checkpoint loop the reflect verdicts kept re-teaching; scout now surfaces `*_STATUS.md`/`*_NOTES.md`/`*_NEXT.md` workspace checkpoint files (the convention the agents invented but successors never found — one lost a whole retry re-deriving a recorded fact). **Capability pointers (Phase C)**: StuckDetector Signal 12 queues a one-time rlm_process hint after 5 windowed reads of the same file (1 RLM use in 13 sessions while 12 ground huge sources through 50KB windows); the truncation footer names rlm_process for whole-file analysis; the kernel appends a memory-watermark warning to cell results past kernel_rss_warn_bytes (4GB default) instead of crashing at the 8GB cap with no warning. **Paper-cuts (Phase D, approved)**: /tmp joins the file-tool roots (bash always wrote there — the jail bought no containment); the `python -c ...exec(` denylist narrows to obfuscated payloads (base64/fromhex/hex-escapes); `rm -rf` allows paths inside the agent workspace (bare globs and the workspace root itself stay blocked)

- fix(orchestration): an unwatched worker's finished result no longer lands nowhere. A parent spawned a worker without `auto_resume_parent`, planned to await it, then hit the round cap and returned to idle with an empty watch-set — `_on_watched_worker_done` early-returned for unwatched workers, so completion triggered no resume and no notification and the finished transcript just sat there (field case: cd82 parent 41e10cf3c7bd, worker ef7758503a20). An unwatched worker completing while its parent watches nothing and sits IDLE_READY now routes through the documented Gap-1 idle-resume (synthesis turn with the standard per-worker status message). Parents mid-turn, awaiting the user, or deliberately watching other workers keep the old semantics

- fix(kernel): the idle-reaper no longer kills a kernel whose session is mid-turn. "Kernel idle" is not "session idle": a long bash call (a 10-minute solver run) kept the agent away from the repl past `kernel_idle_seconds` (1500s), the reaper snapshotted + shut the kernel down, and the live game env — a socket-backed object dill cannot carry — was gone on revival; the agent paid a NameError and a full env rebuild (field case: cd82 session 41e10cf3c7bd). Kernels of sessions in state_v2='processing' are now never reap or cap-eviction candidates regardless of repl idleness; `any_reapable` stays cheap on the event loop and the authoritative check runs off-loop in reap_idle. On a lookup error the reap proceeds (snapshot still preserves picklable state) so kernels can always be collected

- fix(ui,api): RLM runs surface correctly in the UI (reported by Calvin 2026-08-25). `/api/sessions/{id}/workers` returned every child session, so an RLM run's view session rode the workers list and the activity strip drew it as a teal worker chip named "RLM: ..." — mismatching the pink RLM legend key — and never retired it (a finished view session parks at state 'idle', not 'idle_ready'). The router now keeps only session_type='worker' children (the manager's rlm-child lookup is untouched); the strip's RLM chips come exclusively from `/api/rlm/runs` (pink, self-retiring), with a defensive type/state skip client-side. Second fix: the sidebar nested only one level, so an RLM run owned by a worker fell to the flat orphan list at the bottom — grandchildren now render under their worker with a second indent, the summary line counts them ("1 worker · 1 RLM run"), and the time group force-opens when a nested run is active. Also: file-panel's `sessionTypeDot` learned the rlm/snooze/canary types instead of falling back to the chat color

- fix(agent,reflect,scout): the harness stops scaring its own agent out of finishing (field case 17683100ecf8, the ARC-AGI-3 attempt). Three fixes from one post-mortem. **Budget display**: `[RESOURCE STATUS]` divided lifetime session spend — which re-counts the re-sent context on every LLM call — by the context window, so any long tool loop read "over budget" within a dozen rounds; the field session showed "1,299% of budget" while its largest prompt filled 36% of the window, and the agent narrated budget panic for ~20 straight messages before quitting 2-3 rounds short of a verified win with 84 of 100 rounds unused. The status line now shows context fullness against the window (the only number the window constrains, auto-compacted), lifetime spend as an explicitly informational count, and names tool rounds as the only binding limit — and the system prompt tail says exactly that. **Deferred verdicts get an effector**: deferred reflect is observe-only, so its "retry" verdict — with a correct 3-round finish strategy — sat unread in post_mortems while the session idled; a non-pass deferred verdict now raises a notification carrying the strategy ("no retry ran — reply in the session to have the agent act on it"). **Scout steers to the kernel**: the agent drove a live game environment through ~20 cold bash heredocs (fresh process, new anonymous API session, state re-fetched every round) while the persistent repl kernel sat unused; scout gains a STATEFUL ENVIRONMENTS rule (gated on `session_kernel_enabled`, like the RLM rule) telling approach_guidance to hold live objects in the kernel across rounds

- fix(retention): the sweeps see every session, and two record types that were never pruned now are. The canary-session and dream-journal pruners walked `list_sessions(500)` — the 500 most recently updated rows — so once the table passed 500 the OLDEST sessions, the ones due for pruning, were invisible (161 outside the window on the live box; a journal already past its 14 days with no way to be deleted). They now query by type and age. New: `worker_session_retention_days` (30; workers a parent is still waiting on are kept) — worker sessions had no pruner at all (36 on the box, eleven older than a month, 7 MB of messages); `dream_hypothesis_retention_days` (90) for terminal statuses only (refuted/expired/archived/promoted; pending and validated are work) — hypotheses grew ~57/day with nothing pruning them and the readers cap scans at 500 rows. Both run with the canary retention sweep (snooze Activity 12c). Normal sessions and the adaptive audit trail are deliberately untouched

- fix(tools,reflect,candor): a policy refusal is not a tool failure. A scheduled job's allow-list refused bash/glob/discover_tools 15 times in a week; each refusal was a `was_error` tool result, so tool_summary counted it as a failure — reflect read "bash: 7 failures", candor emitted `tool_ok(bash)=False`, telos minted "discover_tools failed 1/1" about tools that never ran. The executor now tags refusals (allow-list, retry exclusion, disabled tool, approval gate) and `record_tool_outcome` counts them as `refusals` with their own previews; `failures` means the tool ran and failed. Reflect shows them as "policy refusal(s)" and the rubric says what they mean. Second rubric guard from the same session: a non-pass verdict that attributes a requirement to the user must quote the user's words — a requirement found only in the scout plan cannot justify retry/escalate (a deferred escalate on a correct reply cited two memory entries "the user explicitly called out" that only the scout plan named; 4 of the 22 deferred non-pass verdicts that week had the same shape)
- feat(dream,adaptive): memory corrections apply on promotion and the caps go up. A validated contradiction / stale-memory finding is additive (the corrective entry sits beside the disputed ones, nothing is deleted), so the veto window never protected anything — yet 280 hypotheses queued behind a 12-row per-producer share and a 10-a-day drain. Promotion now mints the proposal row for the audit trail and applies it immediately (`auto_applied`, provenance "auto-applied on validation — dream finding, no veto window"), bypassing the queue caps; each correction is narrated in the dream journal and the operator gets one notification per day; the same (kind, file) correction is not re-applied within a week. Defaults raised across the board: `adaptive_max_pending_proposals` 40→200, `adaptive_max_pending_per_producer` 12→60, `adaptive_max_auto_approvals_per_day` 10→40, `adaptive_max_auto_applies_per_day` 6→24, `adaptive_max_entries_per_kind` 12→24, `dream_max_pending` 60→200, `dream_hypotheses_per_cycle` 3→6, `dream_validation_replays_per_day` 4→8, promote limit 3→10 per step
- feat(llm): a local CPU embedding fallback, and a sweep that survives a poison batch. After `embedding_fallback_after_minutes` (30) of continuous remote failure the active embedding model becomes `local:BAAI/bge-small-en-v1.5` (fastembed/ONNX, pulled once into `data/models/fastembed`): queries embed on the box's CPU, snooze re-embeds the corpus under that name over the next idle cycles, and search reads whichever model is active — the two vector spaces never mix. The snooze sweep probes the remote and switches back only after it has answered for `embedding_fallback_recover_minutes` (60), so a flapping server cannot trigger a corpus re-embed every few minutes. Both switches notify. `fastembed` is in requirements; without it the fallback is inert and behaviour is unchanged. Also: `embed_pending` skips a failed batch and carries on (three in a row means the server — stop) instead of parking the whole backlog behind one poison entry, and its log line reports the real backlog rather than the 256-row slice it fetched; the query-path backoff's zero-sentinel bug is fixed
- fix(memory): distill no longer restates — or invents a variant of — what the agent already saved. 35 seconds after the agent wrote a merged decision list to `pernix.decisions`, the automatic distill pass wrote a second `pernix.decisions` entry on the same topic with a fabricated top-6. Entries the agent saved during the session (read back from the SAVED/UPDATED tool results) are now shown to the distiller as authoritative, and any candidate that restates one (same file with modest word overlap, or strong overlap anywhere) is dropped. Enumerated candidates whose word trigrams barely occur in the transcript are tagged `unverified-distill`

- fix(adaptive): the two adaptive notifications say what happened and how to undo it. Asked to explain four of them, the agent on the live box (session dce9a6de7f81) mapped every proposal id to the wrong thing: the notices gave it bare ids, the queue-full text named the global 40-cap while the 12-row per-producer share was what had tripped, and the auto-approve text promised "roll back the batch in the Adaptive panel" for memory corrections — which create no batch and nothing the panel can roll back. The auto-approve notice now carries one line per proposal (producer, what it was, where it landed, the real undo path: batch rollback / delete the tagged memory entry / nothing); the queue-full notice names the cap that actually refused the insert and counts the canary proposals that never auto-approve; corrective memory entries say `auto-approved after the 24h veto window` instead of claiming a human approved them. `/api/adaptive/proposals` documents its status enum, answers an unknown status with a 400 that names it (it returned `[]`, which read as "the rows vanished"), serves `status=all` and `?id=` plus `/proposals/{id}`, and annotates every row with `summary`, `auto_approve_exempt` and `auto_approve_after`. The agent's `[SERVER CONTEXT]` gains a SELF-INSPECTION paragraph — the sessions.db path, `GET /openapi.json` before guessing an endpoint, the code root to read before asserting why, and "write 'not retrieved' rather than rebuilding an id→content mapping from timestamps"
- feat(reflect): a mechanical grounding check rides with the evidence. The same session's 5-row id→policy table passed reflect at 0.95 with every token real and every pairing invented; reflect had the tool results and the answer side by side and nothing asked it to check that any result showed a row's two halves together. The evidence blob now ends with a GROUNDING CHECK that lists identifiers the final response cites that appear in no tool result (nor the user's message), and markdown table rows whose id ↔ name pairing no single tool result shows within ~1500 chars. It is a flag, not a verdict: the rubric treats flagged rows as factually false under the materiality bar unless the cells are labelled inferred/not retrieved, one incidental token is not a retry, and a reconstructed mapping cannot be graded above 0.6 while a row is flagged. The flags are stored on the post-mortem (`payload.grounding`) and quoted back into the next attempt's retry context, which is the feedback channel the agent said would actually move its behaviour. Replayed on the live transcript, all five rows flag

- feat(adaptive): the proposal queue is a veto window, not an approval gate. A pending proposal older than `adaptive_auto_approve_after_hours` (default 24h) is approved by the system itself — the same apply path as a human approval (journaled, post-batch-swept, rollback-able), resolved as `auto_approved` so the audit trail keeps who-decided — oldest first, capped at `adaptive_max_auto_approvals_per_day` (10), idle-window only. The old shape held a structural contradiction: dream hypotheses are evidence-judged *before* they mint a proposal, the validation that measures anything real (tripwire drift, canary sweeps) can only run *after* application, yet application waited on a scarce human click — so on the live box 12 validated proposals sat pending for days with 39 more hypotheses parked behind them, all headed for TTL lapse. Reject inside the window to veto, roll back the batch to overrule; `0` restores the human-only gate. Canary-suite proposals never auto-approve — materializing a canary keeps its human invariant (I6) and has its own graduated-autonomy path (`canary_auto_admit`). The queue-full notification now explains the drain instead of demanding review

- fix(llm): batch embedding no longer dies 30 minutes after startup. `embed_texts` acquired the Ollama scheduler as pseudo-session `_embeddings`, which opted it into the 1800s wall-clock session budget — a stamp only SessionManager ever clears, and only for real sessions. The clock started at the first post-restart embed and never reset, so from 30 minutes of uptime every embed raised `LLMSessionTimeoutError` until the next restart (the live box embedded nothing for days at a stretch; new memories silently degraded to lexical-only recall). The acquire now uses the scheduler's documented background-caller contract (`session_id=""`, no budget); `session_created_at=inf` already ordered it behind all real sessions
- fix(maintenance): the daily backup survives restarts. It ran in the 24h tier, keyed on `tick % 1440` — and the tick counter starts at zero every process start, so a box that deploys daily never reached tick 1440 and silently took no backup at all (the live box: none between Aug 11 and Aug 15, across a four-day deploy streak). Due-ness now comes from the newest snapshot's own name-encoded timestamp (`hours_since_last_backup`), checked hourly, so the schedule is anchored to the data rather than to process uptime; the 24h tier's mutating sweeps keep running with a backup at most ~24h old since the hourly check shares the tick-1440 boundary and runs first
- fix(adaptive,dream): a full review queue is one warning, not a third of the log. Producers re-derive and re-offer the same findings every cycle while the queue is at cap, and every refusal logged at WARNING (plus dream's per-row INFO "deferring") — ~2,270 pairs in 21h on the live box, 32% of all log lines, drowning the actual signal. Refusals now warn once per producer per fill episode (a successful insert re-arms the warning; repeats log at DEBUG), and dream's promote pass emits a single per-cycle summary — "N validated hypotheses waiting on proposal review" — which is the line a human can act on
- fix(llm,memory,dream,telos): background JSON calls tolerate the model's bad output days. The memory file-split, dream hypothesize and telos soup parsers were three ad-hoc fence-strippers, and the qwen3.8 MTP tag broke all three at once (81 file-split parse failures in two days on the live box): its output sometimes arrives fenced or wrapped in prose, and sometimes the engine early-stops mid-generation leaving `[` or a cut-off object — a known MTP-variant failure mode in other engines too. The recoverable shapes now go through one extractor, `core/llm/jsonx.extract_json` (think-block strip, closed and truncated fences, balanced-scan for JSON embedded in prose), and each site retries the call once on an unparseable response — a resample usually lands — logging the head of what actually came back instead of a bare "could not parse"

- feat(llm): reasoning mode on Ollama is a setting, per role — `ollama_think` (Primary) and `ollama_think_background` (Background), both off, which is the behavior that was previously hardcoded. `think` was pinned to `False` on both native paths, so a reasoning-tuned model (the qwen3 family, nemotron3, …) ran with its reasoning suppressed and no way to say otherwise: invisible from outside, and it reads as the model simply being weaker under Pernix than in a terminal. Measured on `qwen3.8:27b-mtp-q8_0`, same prompt: `think=false` → 0 reasoning chars, 173 output tokens, 3.2s; default → 596 reasoning chars, 228 tokens, 4.0s. Roles are told apart by which settings key names the model, so **when Primary and Background are the same model the two cannot be distinguished and Primary's setting applies to both** — point Background at a different (ideally smaller) tag to run the tiers differently. Backup follows Primary. The reasoning chain is never surfaced or stored, matching the OpenRouter adapter; models without a thinking mode ignore the flag
- perf(scout): scout's AVAILABLE MODELS block is rendered from the registry instead of a live provider listing. Every field it prints — id, provider, context length, vision — was already in the registry, but it called `list_models()`, which goes out to `/api/tags` plus an `/api/show` per uncached model on **every scout run**: 4.7s of an 18.3s scout when warm, up to 20s cold, and as the slowest gatherer it set the floor for the whole gather phase. Related: a failed `/api/show` was neither cached nor logged, so the same handful of models were re-requested by every caller, through a 5-connection pool, re-creating the timeouts that caused the misses (three back-to-back `/api/models` calls measured 23.4s → 2.0s → 0.38s as the cache slowly filled). Failures are now negative-cached for 5 minutes and logged at warning, the guess is still never stored as metadata so it can never become a `num_ctx`, and the pool is sized to the fan-out
- perf(context): the tiktoken BPE cache lives under `data/` and is warmed at startup. tiktoken downloads cl100k_base (1.7MB) from a CDN on first use into an ephemeral temp dir, so every container rebuild re-downloaded it — 40s on the first turn after a deploy, measured, on the request path — and it was built lazily on the first compile, which put that download in front of a user's message. It now caches on the persistent volume (downloaded once, ever; `TIKTOKEN_CACHE_DIR` still wins if set) and is warmed in the background during startup. The load also caught only `ImportError`, so on an offline box the network error raised out of the constructor and took the turn with it instead of falling back to the character heuristic
- fix(llm): Ollama no longer 500s on the volatile system tail. On models using Ollama's newer chat renderer (the qwen3.8 family and anything else off the new template path), `/api/chat` rejects a system message that is not first — `chat prompt error: "system message must be at the beginning"` — before the model is reached. The compile emits later system messages by design: the compaction summary, trim notices, and the volatile clock/resource/telos tail, appended last so the cache-busting content sits in the prompt suffix. `normalize_for_openrouter()` has always rewritten those into user-role carriers, but only for the strict OpenAI providers, on the premise that "Ollama is more permissive and gets the raw compile output". The result was that every local-model turn failed three times (10s and 15s backoff, ~45s burned) and then failed over to the backup model, so the local model was never actually used and sessions looked hung. `_to_native_format()` — the single funnel for both Ollama chat paths — now carries mid-conversation system messages as user-role text
- perf(ui): opening Settings no longer downloads the OpenRouter catalog once per curated model. `/api/models/validate` fetched `openrouter.ai/api/v1/models` in full on every call, so a modal open fired a dozen multi-megabyte requests that queued behind one another (~18s on the reference box). The catalog is cached for 5 minutes behind a single-flight lock. Relatedly, the lazy registry repopulate added above uses `populate` rather than `refresh`, keeping each provider's per-model metadata cache: learning one newly pulled model cost an `/api/show` for every model on the host (~35 × 2s, on the turn's critical path), and a name that stays unknown after a repopulate now backs off to 15 minutes instead of retrying every minute
- fix(llm): a model pulled onto the host after startup no longer wedges every session. The model registry is populated once at boot, so a newly pulled model is absent from it; `derive_model_budget` is a catalog lookup with no network, returned `None`, and the agent fell back to the manual `context_budget` — on the reference box 16,384, which is smaller than the fixed cost of a turn (system + tool schemas + margin + history floor + a minimal completion), so every turn died in the compiler with `ContextBudgetError` until the registry was refreshed by hand. `GET /api/models` showed the model's real 262,144 window throughout, because that endpoint queries providers live and never writes back. The active model missing from the registry now triggers one refresh before derivation (rate limited per model, so a typo'd name cannot storm the provider list endpoints), at turn start, on an in-turn `switch_model`, and in `/api/context/{id}`. When the fallback is taken anyway it is stated rather than inferred: a one-shot warning per model, and the `ContextBudgetError` names the manual fallback as the budget's source instead of reading as though the model itself had a 16k window
- prune(workflows): the workflow engine is removed — `run_workflow`, `cancel_workflow`, `get_workflow_schema`, `create_workflow`, `discover_workflows`, `delete_workflow`, `validate_workflow`, the `/api/workflows` route family, the Explorer's Workflows tab, `workflows_dir`, and `WORKFLOW.md` parsing (seven agent-facing tools — 90 registered → 83 — and ~2,000 lines of dedicated code plus workflow-shaped conditionals in `reflect.py`, `scout/runner.py`, `context/compiler.py`, `snooze.py` and `retention.py`). It was never used: across the reference deployment's entire message history, from first boot to removal, `run_workflow` was called **zero** times and `workflow_runs` never held a row, while six workflows were parsed and registered at every boot for two months. The structural reason is that a workflow declares its step graph before the work starts — the one assumption an agent lets you drop — so when a step surprised it the only moves were retry, skip, or halt; everything built since (goals, gates, heartbeats, worker specs) went the other way. The capability survives as its parts: write the procedure as a **skill**, run steps with `spawn_worker` / `await_workers`, pass data through workspace files, enforce hard pass/fail with **gates**, schedule with `schedule_job`, and bound long autonomous runs with **goals**. `data/workflows/` is left untouched (nothing reads it — keep it as reference or delete it), and no migration runs: `workflow_runs` and the `workflow_name`/`run_id` proposal columns stay in the schema, simply never written. Rewrite any cron prompt or skill that calls `run_workflow` by name. See docs/upgrade.md
- fix(skills): skill-improvement proposals moved off the workflows router to `/api/skills/proposals*`, with the apply logic now at `core/skills/proposals.py`. They were only ever there by accident of where post-run reflect lived — proposals target `SKILL.md` files and `core/refine.py` writes them on ordinary sessions — so the workflow removal would otherwise have silently taken a live feature with it. External callers must re-point; the Explorer already does. Regression-pinned, including the route-ordering trap that makes `GET /api/skills/proposals` resolve as a missing skill if it is declared after `/api/skills/{name}`

- fix(core): correctness pass over the machinery the last four feature waves added — the semaphore's session identity no longer collapses distinct sessions onto one slot; blocking DB and filesystem work on the hot paths moved off the event loop; the adaptive tripwire anchors its comparison window on when a batch **applied** (earliest non-rollback journal event, ascending) rather than when it was queued, and reads the "after" window oldest-first so a batch is judged against the turns that actually followed it instead of a moving newest-first target; RLM's sub-call limiter is one semaphore shared across every recursion depth (peak concurrency was `max_concurrent ** max_depth`); kernel result binding became an exclusion set so `bash`/`grep`/`glob` — the three tools most likely to return megabytes — bind, and tools added later bind by default; the telos binding ladder blends the goal's real `token_usage` into budget share and only un-suspends goals it suspended itself; and Backup failover permits a **different model on the same provider**, so an Ollama-primary/Ollama-backup config finally has failover instead of silently having none
- feat(reflect): cross-retry circuit breaker — when reflect asks for another retry and the last two attempts of the turn failed identically (same `failure_cause`, reasoning ≥ 0.7 similar), the retry is refused rather than spending budget to reproduce the same failure a third time; emits `reflect.circuit_breaker`, writes a transcript notice, and notifies. Reflect also gains its first mechanical effector, `retry_without_tools`: up to five registry-validated tool names withheld from the retry attempt, enforced both in the schema slice and at the executor
- feat(adaptive): memory-correction effector — approving a dream contradiction/stale-memory proposal now writes something. `apply_memory_correction` appends a high-weight `CONTRADICTION RESOLVED` / `STALE-INFO CORRECTION` note (`source=dream_fix`) to each cited file, additively; the disputed entries stay in place, so the correction is reviewable and the original record survives. Previously these proposals were review-only and the overwhelming majority of a long-running install's pending queue had no effector at all. Adds `DELETE /api/adaptive/entries/{id}` (soft, journaled, rollback-able) as a release valve for a per-kind cap that producers can only ever fill, splits mixed-tier batches into one proposal per risk tier so approval isn't all-or-nothing, retires candor routing hints when the tool recovers, and makes tripwire dismissal durable via `cleared_at`
- refactor(config): three model roles instead of six — `scout_model`, `reflect_model`, `critical_model`, `rlm_root_model` and `rlm_sub_model` are gone. **Primary** (`llm_model`) runs agent turns and everything quality-critical (compaction, reflect, eval, RLM root); **Background** (`background_model`) runs the cheap tier (scout, titles, distill, snooze, dream, telos, RLM sub-calls); **Backup** (`fallback_model`) catches any Primary or Background failure, including a one-shot `chat_with_backup` retry around every non-streaming call site. Copy a distinct `scout_model` to `background_model`; stale keys are ignored, not fatal
- refactor(caps): defaults modernized for current models — `max_tool_rounds` 10 → 50 (ten was a weak-local-model-era value that manufactured its own `round_ceiling` failures and forced goal continuations to paper over them; goal budgets and the stuck detector are the real guards), view pruning is budget-gated instead of an unconditional stub-everything-over-300-chars hardcode (`view_prune_pressure`/`_keep_recent`/`_min_chars`, emits `context.view_pruned`), the context budget is derived per session from the model registry with `context_budget` demoted to a fallback, and the result caps were retuned to match (memory search 10, grep 400 matches, glob 300 paths, 24h spill-file TTL)
- refactor(snooze): `core/snooze.py` split — memory-store surgery to `core/memory/sweeps.py`, retention pruners to `core/retention.py`; the module keeps the lifecycle, idle gate and ladder. Prunes: Activity 2b and `core/snooze_reflect.py` deleted (folded into the Activity 13 refine pass), and the `schedule_workflow` tool deleted — it was a scheduling wrapper whose metadata never persisted; use `schedule_job` with a prompt that calls `run_workflow`
- feat(telos): actuation ports — anomaly-minted questions bind to the session's real `session_goals` row (mirrored as `g_db_<id>`) instead of collapsing onto `g_root`, which made the binding monitor structurally unfireable; `supported` claims with evidence and confidence ≥ 0.65 queue adaptive routing hints; open questions and live alarms render into the compile's volatile tail (suffix-only, so the prompt-prefix cache survives); and the L1→L2→L3 ladder monitors suspended goals so L2 is not terminal, with an ack silencing the notification while keeping the ladder's place
- feat(autonomy): goal budgets are checked every third tool round mid-turn (`goal.budget_exceeded`) rather than only between turns, where a single turn could overshoot without bound; cron sessions carry and auto-continue goals; goal continuations are snooze-transparent so an unattended overnight goal doesn't starve the box of maintenance; and no-op heartbeat ticks return before inserting a `cron_runs` row (a 30s heartbeat was writing ~2,880 rows/day recording that nothing happened)

- fix(telos): binding-monitor escalation is time-anchored — the L1→L2→L3 ladder climbs per ~20h the Goodhart signature persists, not per monitor run, so raising `telos_schedule` to a 4-hourly cron cannot compress "persists 2 windows" from ~2 days into ~8 hours (the spec §8 deep-push false positive)
- feat(telos): the teleological layer (`telos_enabled`, off by default) — a non-convergent drive with correction machinery derived from docs/dev/telos-spec.md. Fast loop: turn anomalies (surprise scaled by Candor priors) mint first-class Questions; at idle the SOUP generates cross-domain hypotheses at three analogical distances (band mix 50/30/20) with a testability gate (falsifier + cost + EIG floor) — rejected hypotheses join a recombinable speculation pool, admitted ones are judged against recorded evidence and commit claims under hard epistemic-class confidence caps (self_report 0.60, escapable only via trace corroboration). Slow loops (daily cron + weekly watermarks): Ordo Pass re-ranks the goal DAG and suspends orphans (never deletes), Binding Monitor detects Goodhart signatures (budget share + stalled parent question) with an L1 log → L2 freeze → L3 operator ladder, Hevel Audit scores goal discharge and marks never-discharging classes vapor (discounted, never banned), weekly reconciliation diffs the agent's compiled autobiography against the append-only JSONL trace ledger (trace > autobiography, always; divergence alarmed), and Entropy Control raises soup temperature when exploration goes cold. All state is markdown+YAML under `data/telos/`; 15% serendipity budget structurally reserved for non-goal questions; canary-isolated; four agent tools (`telos_status/ask/goal_add/goal_complete`), `/api/telos/*`, Explorer Telos tab, settings section, docs/internals/telos.md

- feat(llm): native OpenAI-compatible provider — `openai_base_url` (api.openai.com, vLLM, LM Studio, llama.cpp), env-only `OPENAI_API_KEY`, `openai_models` whitelist routing bare names (`gpt-4o`) away from the Ollama heuristic, same rate-limit fallback to the local model; router generalized from two hardcoded providers to a provider map
- feat(llm): prompt-cache breakpoints for `anthropic/*` models via OpenRouter (`openrouter_cache_control`, default on) — `cache_control` markers at the static-prefix and turn-section boundaries; cache read/write shown in the session cost tooltip
- feat(memory): semantic retrieval — set `embedding_model` (Ollama) and memory search turns hybrid BM25 + vector with RRF fusion; embedding runs as background snooze sweeps, empty setting = lexical-only, vectors are a rebuildable sidecar
- feat(memory): wiki-links — `[[file-name]]` / `[[file-name@epoch]]` in entry content expand one hop at recall (results labeled `source=link`); consolidation preserves the refs
- feat(kernel): session kernel — persistent per-session Python REPL (`repl` tool, `session_kernel_enabled`): variables survive rounds, turns, compaction, and (via dill snapshots) restarts; tool results over `large_result_bind_threshold` auto-bind as `tool_result_<n>` variables with head/tail stubs in context; `GET /api/kernel/status`
- feat(autonomy): gates, goals, heartbeats (three flags, all off) — deterministic shell gates that clamp Reflect's verdict before the post-mortem (with watch_paths reuse guard); persistent goals with token/time/continuation budgets and auto-continuations on round-ceiling/budget-exhausted turns (`goal_complete` refused while gates fail); heartbeats steered into running work at round boundaries, user/agent namespaces separated (`/api/sessions/{id}/heartbeat`, `/goal`, `/gates`)
- feat(canary): golden-task canary suite (`canary_enabled`) — `data/canaries/<name>/CANARY.md` (gates + optional `files:` fixtures) run headlessly through the full pipeline in isolated temp workspaces, excluded from FTS/distill/candor/memory-writes and snooze-transparent; scheduled/post-batch/manual triggers, `canary_run`/`canary_status` tools, `/api/canary*`; refine proposes new canaries from failed turns, human approval materializes + vets them; 90-day staleness nudge
- feat(adaptive): adaptive layer (`adaptive_enabled`) — governed machine-editable policy store (prompt_note/routing_hint auto-apply low-risk; policy/worker_spec proposal-gated) fed by refine/snooze-reflect/dream/candor with mandatory evidence; full event history, exact rollback, apply-on-approve proposals, canary-delta + post-mortem-drift tripwire flagging suspect batches; `worker_spec` templates consumed by `spawn_worker(spec=...)`; `/api/adaptive/*`, read-only `data/adaptive/ADAPTIVE.md` mirror
- feat(scout): learned model routing — post-mortems now record the turn's real model + task category; synthesized into `model_route` counters and a `[MODEL ROUTING INTEL]` exception brief steering scout's `recommended_model`
- feat(ui): Explorer gains Adaptive and Canary tabs (entries/events/proposals with rollback; suite pass rates with run buttons); settings modal gains Autonomy, Canary Suite, and Adaptive Layer sections; goal/gate/kernel state in the session header
- feat(voice): voice input for chat — a mic button with four engines selectable in Settings → Voice Input, each with an explicit where-does-my-audio-go disclaimer: `local_whisper` (faster-whisper on the Pernix server, audio never leaves the box; optional dep, 501 with install hint when absent), `remote_whisper` (OpenAI-compatible `/audio/transcriptions` endpoint, key via `VOICE_STT_API_KEY`), `model_direct` (recording attaches to the message and rides the existing ffmpeg→WAV pipeline into an audio-capable model), and `web_speech` (browser dictation — flagged as sending audio to the browser vendor). Whisper/model unavailability falls back to browser dictation only when the user enables the fallback toggle, which carries its own acknowledgment text. New `GET /api/voice/status` + `POST /api/voice/transcribe`; The mic button and Ctrl/Cmd+Shift+M (Discord/Teams muscle memory) share one gesture model — tap to toggle, press-and-hold for push-to-talk (release stops and transcribes); starts are instant (cached engine status instead of a blocking refetch), key auto-repeat can't flicker the mic, Esc cancels a live recording, send stops dictation, 5-minute hot-mic auto-stop, and an opt-in auto-send fires the message once dictation produces a non-empty transcript (never on silence; model_direct voice notes stay manual). A Test button in the settings section round-trips the saved engine (record → transcribe → show what it heard), and the language hint is a curated dropdown instead of free-form ISO codes
- feat(ui): clipboard paste lands in chat — a copied screenshot or file pasted anywhere outside another input becomes a pending attachment chip (same pipeline as drag & drop); generic clipboard names (`image.png`) get timestamped. Plain-text paste keeps native behavior

- fix(tools): `--dangerous` now suppresses the approval ritual end-to-end — `approve_dangerous_tool` is not registered, the `delete_skill`/`delete_workflow` descriptions drop the ask_user + approve sequence, and the system prompt states that approvals are bypassed. Previously the model had no way to know the gate was off and kept running the full ritual for tools that were never even gated (session 0dbee64fcd43: 13 ask_user + approve rounds for caution-level `bash`)
- fix(dialog): `ask_user(question_type="statement")` no longer parks the session in AWAITING_USER — statements land in the question panel as FYIs while the agent keeps working; only real questions pause the turn

- fix(ui): the sidebar legend wraps instead of clipping — five session types (RLM made it five) no longer fit the 270px sidebar on one line, and the centered no-wrap row clipped at both edges, leaving the Session toggle unreachable
- feat(rlm): live run visibility — every `rlm_process` run now gets a read-only view session nested under its parent in the sidebar (migration v20, `rlm_runs.ui_session_id`); selecting it opens a trace viewer that tails the run live (root reasoning per iteration, collapsible REPL cells with stdout/stderr, sub-call rows, caps progress, final answer, nested-run navigation) via `GET /api/rlm/runs/{id}/trace?after=` byte-offset paging. The launching session's stream carries `rlm.started/activity/heartbeat/done` (engine `progress_fn` seam + 10s heartbeat from the broker's live counters), the activity strip shows a live RLM chip next to worker chips, and `rlm_runs` counters update mid-run so lists/orphans stop reading `0 it · 0 calls`. Read-only gating is now a shared predicate (`sessions/policy.py`) with `read_only`/`read_only_reason` on session payloads — dream journals and RLM views use the same path; deleting a view session purges the finished run's dir + rows, and retention deletes view sessions with their runs
- feat(dream): Phase 4a deep probes — an RLM run over the whole memory corpus (every active entry with file@epoch markers + hypothesis list + Candor brief) hunts cross-file contradictions the one-file-per-cycle dream step cannot see; maintenance-tracked outside the cycle, evidence resolved to content-hash refs at ingest, same filters as cycle output, visible in the RLM runs panel (`dream_rlm_probe`, off by default)
- feat(memory): claim-origin provenance — distilled entries carry `@origin: external` when the session used web tools (`internal` otherwise), the origin survives moves/fuses (external taints), and dream evidence packs mark and discount web-derived entries
- feat(memory): the advertised `@tags:` filter now works — `recall("deploy @tags: alpha")` compiles to a real FTS5 column filter; inferred tags now reach the markdown too instead of silently dying on the next reindex
- feat(snooze): the hang backstop scales 4x when the background model is local (Ollama) — slow local inference is free and user activity preempts instantly; remote models keep the configured cap. Dream journal sessions now prune past `dream_journal_retention_days`
- fix(api): localhost-gated endpoints accept IPv4-mapped-IPv6 loopback (`::ffff:127.0.0.1`) via a shared `is_local_client` helper; docker-bridge sources stay rejected
- chore: removed the stale SCOUT SIGNALS block from the scout prompt (nothing has produced that section since signals became UI-only) and the dead `memory_recall_min_score` setting; added a full-lifespan boot smoke test

- feat(snooze): cycles now run until the activity ladder completes instead of being killed by a 60s wall clock — user activity (prompt/cron/shutdown) aborts even in-flight LLM awaits immediately via a per-cycle cancel event, interrupted activities resume next cycle via their watermarks, and `snooze_max_cycle_seconds` (default now 900) is demoted to a hang backstop; `run_cycle` returns ran/yielded/backstop/error, and the admin trigger reports `idle_blockers` when the idle gate refuses

- feat(dream): idle-time introspection add-on, Phases 0–2 of docs/dev/dream-plan.md — snooze Activity 14 generates typed hypotheses over memory, Candor evidence, and post-mortems (labeled evidence packs, fc329cb claim filter, dedup vs refuted), validates them (Candor re-predict, evidence judge, counterfactual scout replay with a per-day budget), and writes periodic reports to workspace/dreams/; sidecar tables via migration v19, all state in dream_* keys; off by default (`dream_enabled`)
- feat(snooze): `run_cycle(force=)` skips only the cadence gate and returns the gate outcome; localhost-only `POST /api/admin/snooze-cycle` triggers a cycle for testing/ops
- fix(memory): consolidation integrity — fused entries keep entry_type/tags/weight, bypass the dup gate that silently blocked them, key hit counts to the real post-collision epoch, and supersede their target contributor; entries a merge verdict omitted are rescued to the target instead of stranded in the archived source (previously unbounded silent data loss); archive stats count only real retirements; `updated` and non-default `weight` now roundtrip through markdown

- refactor(context): SOUL.md/RULES.md/SESSIONS.md now injected whole by the context compiler's fixed-prefix directives block — the single reader. Scout no longer echoes them (submit_report drops `identity`/`rules`/`instructions`, 14 fields → 11), the three duplicate `[:4000]`/`[:1200]` fallback loaders are gone, RULES.md stops losing its tail to silent truncation (32K guard warns loudly), and the byte-stable placement extends the prompt-prefix cache across turns
- fix(scout): the final round keeps `submit_report` instead of losing every tool, and revisions are only spent on issues the post-scout sanitizer can't fix — the old pairing made a round-5 revision unwinnable by construction (17 revisions logged, 0 second submits)
- fix(scout): a scout that never submits no longer hands the agent a blank report — it degrades to the deterministic fallback (identity, rules, memory, real tool list) instead of stripping the turn down to CORE_MINIMUM; degraded reports are kept out of the cache and no longer short-circuit the fallback model
- feat(rlm): recursive long-input processing add-on (arXiv 2512.24601) — sandboxed child REPL engine, sub-call broker, `rlm_process` tool, settings + model roles, migration v18 (`rlm_runs`), snooze retention, scout/nudge/prompt discoverability wiring; off by default

## v2.9.0 — 2026-06-11

- docs: accuracy audit pass — correct tool names, defaults, routes, and safety claims

## v2.8.0 — 2026-06-11

- chore: gitignore data/tool_approvals.json (runtime state)
- feat(skills): media-cast youtube subcommand + linkedin formatter voice guidance
- feat(ui): group session model picker by provider
- fix(ui): mobile usability pass — viewport, overflow, touch affordances
- feat(model_mgmt): add scope param to switch_model (turn|session)
- fix(state): harden turn workflow — reaper guards, multi-compaction, turn-scoped reflect
- feat(ui): state timeline upgrades + chat session UX enhancements
- chore: remove dead API/DB helpers
- chore: remove dead code across core, config, and sessions
- chore(memory): remove dead recall_enhanced
- fix(memory): length-normalize BM25 scores so documented thresholds hold
- fix(memory): temporal results pad hybrid search instead of displacing matches
- feat(memory): show entry age and provenance at recall time
- refactor(memory): single home for routing vocabulary and name canonicalization
- fix(memory): stop hit-tracking on automated recall paths
- feat(memory): point duplicate-skipped saves at the entry to supersede
- fix(memory): neutralize bare '---' lines in entry content
- fix(memory): enforce unique (file, epoch) entry identity
- fix(memory): stop reindex from resurrecting archived files
- chore(pwa): bump shell cache to v2 for the wave-3 UI changes
- feat(ui): de-emphasize cron sessions in the sidebar
- fix(ui): login hint covers the QR path, not just the server console
- fix(ui): stop infinite SSE reconnects to a deleted session
- perf(ui): skip sidebar/health polling while the tab is hidden
- fix(ui): model-generated links open in a new tab; strip inline styles
- fix(ui): offline banner instead of blocking modal; gate restart by host
- feat(sessions): user-facing pause/resume for any session
- feat(ui): worker activity strip — live view of the fleet during fan-outs
- feat(ui): surface per-session cost
- feat(ui): upload progress, client-side size precheck, and no silent partial sends
- feat(ux): make the product's capabilities discoverable
- feat(ui): sidebar session search over the existing FTS index
- fix(mobile): Enter inserts a newline instead of sending
- fix(ui): stop-button errors, visibility recovery, notification stream, rejected bubbles
- fix(agent): LLM scheduling fairness was silently disabled (created_at AttributeError)
- feat(pwa): precache the app shell in the service worker
- fix(ui): vendor marked.js and add a Monaco load timeout (LAN-only deployments)
- perf(ui): incremental streaming render — stop re-parsing the whole answer per tick
- feat(ui): paginate session history — bounded initial load + load-earlier
- perf(scout): make the report cache hittable + bypass conversational follow-ups
- perf(scout): gather baseline searches concurrently
- perf(db): move hot DB work off the event loop
- fix(tools): run long-poll tools on a dedicated executor (pool starvation)
- fix(state): marshal tool-thread state transitions onto the event loop
- fix(events): marshal subscriber-queue delivery onto the event loop
- style: black formatting for orchestration gate and db tests
- fix(snooze): dedup must not archive entries that carry unique information
- fix(orchestration): exact sentinel match in worker quality gate + visible truncation
- fix(reflect): hard do-not-repeat guard for executed side-effecting tools
- feat(ux): gesture-driven notification enable + cron schedule presets
- feat(ux): first-run setup card when no model is configured
- fix(ux): require confirmation before destroying sessions
- fix(ux): show status text on mobile as a floating strip instead of hiding it
- fix(ux): pinned scrolling — stop yanking readers to the bottom, follow the stream
- feat(ux): emit tool.start so the UI shows live progress during tool execution
- perf(db): bound the tail-reader get_messages calls
- perf(context): memoize attachment base64 encoding across tool rounds
- perf(context): cache token counts instead of re-encoding history every round
- perf(db): reuse SQLite connections per thread
- perf(context): keep volatile state out of the system head (prompt cache)
- fix(db): run each migration in an explicit transaction (crash no longer bricks startup)
- fix(db): stop leaking messages_fts rows when sessions are deleted
- fix(boot): sweep all non-terminal session states at startup, not just 2 of 8
- fix(scheduling): create cron job sessions with session_type="cron"
- fix(ui): resync when server event_seq goes backwards (restart left UI dead)
- fix(tools): enforce dangerous-tool approval scope and require an answered ask_user
- fix(web): validate every redirect hop in http_get (SSRF bypass)
- fix(sessions): don't reaper-unstick PROCESSING sessions with a live agent task
- fix: invalidate bash cross-round dedup after file mutations
- feat: add paperclip attach button to chat input (desktop + mobile)
- docs: reconcile SPEC_v2 with current code state (audit pass)
- feat: refine pass — whole-session skill/lesson extraction at snooze tail
- fix: scope reflect verdict to ask_user answer when user replied to a question
- chore: identify as Pernix.cc to OpenRouter attribution
- fix: salvage XML-style tool calls that leak as text

## v2.7.0 — 2026-05-19

- chore: black auto-format core/llm/providers/ollama.py
- feat: default browser_enabled=True; pin browse_web independence
- feat: per-session memory recall dedup ledger
- fix: skip primary scout retries on wall-clock timeout
- fix: gate audio inlining on supports_audio, mirror vision strictness
- feat: audio attachments — pass WAV to Ollama, transcode others via ffmpeg
- fix: quote every FTS5 query word as a literal phrase
- fix: strip `:` `.` `/` `=` from FTS5 search queries

## v2.6.0 — 2026-05-11

- test: pin internal_recall contract + search_web augmentation
- feat: surface internal memory + prior-session hits alongside search_web
- fix: subscribe SSE client to all server-emitted event types
- docs: sync SPEC_v2 with 2026-05-08–11 commits
- fix: search_sessions actually finds rows — escape %, log FTS errors, resolve id prefixes
- feat: trim-aware short-term memory recovery (pin user msg, trim notice, current-session search)

## v2.5.0 — 2026-05-08

- fix: route injected messages to prompt() outside live-loop states
- fix: prevent RuntimeError in Ollama stream generator on HTTP 500 + retry
- feat: UTC+local temporal context, session-history guidance, docs update
- feat: inject current datetime into scout context; gate web tools on settings flags
- fix: SSE watchdog reconnect now replays missed events via query param
- docs: reflect that memory is no longer strictly append-only
- feat: cap retry budget gate + add update_memory / forget tools

## v2.4.0 — 2026-05-08

- fix: patch bugs found in post-merge validation
- feat: reflect emits turn_digest, sees per-attempt transcript with verbatim tool results
- fix: raise scout memory preload cap, uncap active recall, scrub spec links from public docs
- feat: folder delete + mobile swipe-to-delete in Explorer
- docs: tighten quickstart, contributing, and workflows examples
- docs: write changelog and upgrade guide
- docs: write internals reference (extensions, reflect+snooze)
- docs: write deployment guides
- docs: write authoring guides + refresh writing-skills staleness
- docs: write user-facing guides
- docs: write contributing guide
- docs: write quickstart and FAQ
- docs: update state-machine references to 10-state model
- docs: reorganize into role-based /docs/ tree
- fix: persist ask_user dialog on refresh and unblock agent on dismiss
- feat: remove DuckDuckGo fallback, gate search_web on Tavily API key
- fix: approve_dangerous_tool finds ask_user in tool_calls column

## v2.3.0 — 2026-05-07

- chore: exclude agent-created custom tools from formatters and git
- fix: inject custom tool into active schema immediately after create_tool
- feat: workspace Explorer column headers, folder metadata, and sort fix
- feat: custom tool venv routing, requirements tracking, and release prep

## v2.2.0 — 2026-05-07

- feat: make inline file paths in chat clickable to open Explorer
- fix: expand fallback reasons, gate workflow retry on budget, and misc cleanup
- fix: offload remaining sync blocking ops to asyncio.to_thread
- fix: keep event loop responsive during snooze consolidation
- fix: unify log format by routing uvicorn through root logger
- docs: correct stale facts in AI tooling.md and add check.sh + companion docs
- fix: stop FTS5 syntax errors from punctuation in BM25 queries
- docs: update SPEC_v2 for 2026-05-05 changes
- feat: overhaul cross-session tools with rich metadata
- docs: update state_v2.py to reflect Stage 1 completion
- refactor: extract _run_scout_and_process, migrate to v2 state machine
- feat: overhaul memory search — query fix, ripgrep fallback, deep_recall agent
- feat: add delete_skill and delete_workflow tools
- feat: seed SESSIONS.md with spec-informed default structure
- refactor: rename PROJECT.md to SESSIONS.md
- refactor: rename agent instruction files for clarity, add proactive behavior rules
- fix: recover from orphaned skill dirs and stale registry on load_skill
- chore: disable clean-room-release skill, remove test-mini-flow workflow
- fix: block internal message roles from reaching LLM providers
- feat: enhance state timeline modal with richer workflow context
- fix: scout bypass fires incorrectly on short first-turn messages
- fix: improve kimi native-token error hint and surface reasoning deltas
- fix: close three stuck-loop gaps exposed by session b8e40e45925e
- feat: raise workspace upload limit from 10MB to 250MB
- fix: exclude reflect role from LLM context, unbreak OpenRouter multi-turn
- feat: filter disabled skills/tools across every agent surface
- ui: align UI brand styling with pernix-website
- docs: patch SPEC_v2 for 2026-05-03–04 commits
- fix: state badge and soft-reload streaming sync
- fix: prevent infinite orphan re-queue loop on consecutive ask_user answer chains
- fix: yes/no quick-answer buttons, mobile tab wrapping, ask_user session stuck bug
- fix: harness prompt nudges from session edb605c3e045 audit
- fix: 7 issues from session cb41c12d92fe audit
- docs: add playwright install chromium step to README, INSTALLATION, and Docker outline
- docs: update AI tooling.md — venv restart caveat, playwright setup, cron gate exception
- fix: bypass dangerous gate for cron sessions, hint file_read on stale edit, update playwright pin
- fix: preserve notification input, mobile layout, auto-close on empty
- docs: add Amendment 21 — Explorer panel search coverage + focus-safe pattern
- feat: add search to Skills, Workflows, and Jobs Explorer panels
- fix: retain search focus in Explorer → Tools by rendering list in-place
- docs: update spec, security, architecture, and install docs for recent changes
- feat: Security tab in Settings + Run Dangerously mode via --dangerous flag
- fix: per-invocation dangerous tool approval with persistent scope memory
- fix: implement per-session dangerous tool approval via ask_user handshake
- fix: state machine correctness — 4 session lifecycle bugs + graph completeness
- docs: modernize model recs, add Swagger UI references, add ARCHITECTURE.md
- chore: gitignore docs/spec and release tooling

## v2.1.0 — 2026-05-02

- docs: add comprehensive end-user documentation; cleanup .gitignore and dead stubs
- chore: add black/ruff/flake8 linting pipeline with check.sh
- feat: rename --fresh to --rebuild with confirmation; set tool safety defaults
- refactor: merge evaluate_one into evaluate; remove validate_workflow_content
- refactor: remove VCS extension — all 6 git tools replaced by bash
- feat: bring Tools tab in line with other Explorer tabs
- feat: show and edit tool safety level in Explorer → Tools UI
- fix: revert bash to safety_level=caution
- fix: ensure agent always sees tool output — close 3 silent-failure paths
- fix: second-pass safety level corrections (3 tools)
- refactor: tool audit — safety levels, merged pairs, orphan registration
- feat: add TEAM skill — 16 specialist agents for technical enablement
- chore: post-change cleanup from signals refactor
- refactor: replace scout signals with simple tool/skill performance tracking
- fix: recover orphaned user messages and harden tool call parsing
- perf: set PRAGMA synchronous=NORMAL on all SQLite connections
- fix: track injected message element before the await, remove on failure
- fix: persist model_divider and fix from/to fields on override restore
- fix: switch_model — validate model exists before accepting override
- fix: session 444e33b3968e — allow self-loopback through SSRF in network mode
- fix: session 220a71bb post-mortem — 6 reliability fixes
- docs: sync SPEC_v2 with 2026-04-27–30 reliability & observability wave
- feat: persist model switches in chat as pill dividers + reflect-model chip
- feat: surface reflect model in reflect.done event and card
- fix: switch_model now actually moves the LLM mid-turn
- feat: post-mortem fixes from session 7b5c19c78dde
- feat: detect max_tokens truncation and continue in-turn instead of retry
- feat: harden agent system prompt with three new behavioral rules
- fix: force dark background on workspace sort select and its options
- feat: expose bulk session cleanup in Settings; fix select dark-mode
- feat: add Name / Date / Size sort to the workspace file list
- fix: stop sidebar group toggle from un-collapsing on every SSE redraw
- fix: stop reflect lessons from leaking into the queued-popped turn
- fix: persist reflect-skipped marker so it survives page reload
- fix: tighten auto-eval prompt + surface reflect-skipped to the UI
- fix: make auto-eval discoverable and self-closing
- feat: render eval results as a card instead of raw JSON
- fix: eval tools now reach the running event loop
- fix: parent no longer auto-resumes when worker pauses on ask_user
- fix: cap consecutive stuck-loop nudges so an unresponsive LLM stops the turn
- fix: idempotency_key dedup actually persists the key now
- fix: cascade cancel no longer respawns workers via auto-resume race
- fix: stop turn-scoping filter from dropping /api/chat/inject messages
- chore: add test-mini-flow workflow as a harness regression fixture
- fix: reaper now unsticks SCOUTING sessions when the agent task is gone
- fix: record dropped queued messages on session cancel
- fix: workers-complete notification used to truncate ids the agent then copied verbatim
- fix: render assistants in logical-turn order via parent_user_msg_id metadata
- fix: scope agent + reflect view to the current turn's user message
- fix: collapse rapid-fire user messages into one queued turn
- fix: surface scout's planned approach to reflect to stop skill false-negatives
- feat: surface skill provenance + cancellation marker in session transcript
- fix: align scout system prompt round counts with SCOUT_MAX_ROUNDS
- feat: notify user when a session's LLM time budget is exhausted
- test: AWAITING_USER answer also resets LLM time budget
- fix: reset LLM time budget on each user prompt (no more locked sessions)
- feat: per-step model override in WORKFLOW.md + ai-tech-daily-brief refinements
- fix: workflow stale_threshold=300s + reflect coerces invalid verdict to retry
- chore: parallel pytest by default (-n auto via pytest-xdist)
- feat: per-call timeout override for bash tool + workflow guidance
- test+fix: workflow harness handles AWAITING_USER, cron rerun, and LLM outage
- fix: harness recovers when pass-verdict worker writes deliverable to a different path
- fix: correct has_started check in await_workers (Task != None ≠ turn started)
- fix: drain queued worker_ids appends in await_workers + extend asyncio.timeout fix
- fix: harness remediation from 2026-04-27 ai-tech-daily-brief audit
- fix: stop reflect-retry leak from suspended turn into synthesis turn
- chore: add _finalize_step tests + gitignore TLS keys, .AI tooling/, *.bak
- feat: handle worker.failed event in frontend + bundle system-message markdown
- feat: persist v2 state and watched_worker_ids for restart recovery
- fix: close AWAITING_WORKERS deadlock paths in worker orchestration
- fix: cron orchestrator sessions dying mid-flight from sticky LLM session timeout
- fix: ai-tech-brief workflow hallucination + reflect/finalize fidelity
- fix: harden workflow orchestration after session 7b97cf7 post-mortem
- fix: scout LLM priority starvation and cancelled-worker manifest fidelity
- fix: schedule_workflow failed to persist job to cron_jobs.json
- fix: add refresh button to Jobs panel and fix new-job visibility
- fix: clarify cron times are UTC in Jobs UI
- feat: expose llm_session_timeout in Settings UI
- feat: session-aware LLM scheduling with FIFO, priority, and timeout
- fix: prevent AWAITING_WORKERS deadlock when early workers complete before suspend
- feat: harness improvements from session-42550cc spiral post-mortem
- chore: switch DuckDuckGo search to renamed ddgs package
- feat: extend self-improvement loop to non-workflow sessions
- fix: rescan skills dir on GET /api/skills
- fix: wrap file panel tabs on narrow screens
- fix: harden workflows feature — state machine, context isolation, self-healing
- chore: add linkedin-post-formatter skill, ignore whisper summaries
- chore: add initial workflow definitions
- fix: align workflow editor with workspace/skill editor pattern
- fix: add workflow tools hint to BASE_SYSTEM_PROMPT
- fix: add create_workflow tool and fix agent workflow creation failures
- feat: workflow visualization, validation, and agent self-healing
- feat: skill workflows — reusable multi-step skill pipelines
- feat: move Scout Signals into Explorer panel as dedicated tab
- feat: retry LLM stream errors with backoff and cross-infra fallback
- fix: skip post-hooks when session is AWAITING_USER to prevent spurious reflect retry
- feat: tool activity icons and model switch indicator in status bar
- chore: remove redundant status text and model pulse covered by state badge
- fix: always live-query Ollama for model dropdown so new models appear
- fix: persist user message immediately and scope UI state per session
- feat: show tool call tally in state timeline graph tab
- fix: always show expand toggle when tool output overflows 150px clip
- fix: replace opacity pulse with brightness to prevent badge bleed-through on mobile
- fix: skip reflect when session is AWAITING_USER
- fix: prevent reflect retries from re-doing completed work
- feat: inject server URL into agent system prompt
- chore: add MCP tool permissions + remove youtube-video-gallery skill
- feat: youtube-whisper — add timeline, diarization, and speaker labels
- refactor: clean and consolidate skills — 5 skills → 4
- refactor: status bar — consolidate CSS, add divider, abbreviate scout info
- feat: async multi-agent communication — AWAITING_WORKERS state + 4 gaps
- fix: four state-machine v2 correctness issues found in post-merge review
- feat: state-timeline modal — Mermaid graph + tool-call interleaving
- feat: state-machine v2 (Stage 1) — wire 9-state machine alongside legacy
- fix: harness remediation from session a79b9ebdc7ba deep dive
- fix: treat touch-primary devices as mobile so iPad gets the drawer
- fix: harness remediation from session b493 post-mortem
- feat: crawl4ai browse-fallback skill + skill-index hardening
- fix: worker-reliability remediation + 24h audit follow-ups
- feat: session id badge in sidebar — hover to view, click to copy
- fix: worker reliability — round-budget warnings, reflect retry, scout recovery
- fix: vision self-awareness + stuck→ask_user + tool cohort expansion
- fix: scout signals modal mobile layout + type filter active state
- fix: honest ctx indicator + surface compaction state to UI
- style: align signals-btn with settings-btn styling + force text flag glyph
- fix: stop inlining base64 attachments in the DB; expand at compile-time
- fix: bound memory and CPU on file_read / file_edit for large files
- fix: harden file tools against silent edits, binary corruption, and wrapper bypass
- feat: graceful frontend offline mode with reconnect pinger
- fix: stop SSE consumer task leaks at shutdown and on disconnect
- docs: spec alignment pass for 24h feedback-loop baseline
- feat: post-mortem TTL cleanup with configurable retention
- feat: snooze gates on idle state and runs every 15 min (was 1 hour)
- fix: deduplicate retry post-mortems in synthesis (one signal update per session)
- feat: search_post_mortems scout tool for targeted failure lookup
- feat: scout self-check gets two revision attempts instead of one
- fix: scout session brief uses per-session context budget
- refactor: remove workers from execution_mode enum (unfulfilled, deferred)
- docs: clarify synthesis attribution for cache vs fallback scout
- Phase 0-4 baseline: scout signals, synthesis, post-mortems, metrics
- Add scout retry with detailed error logging for transient Ollama failures
- Fix scout fallback: handle native tool-calling models on last round
- Fix scout: restore pre-gathered baseline context for hybrid approach
- Convert scout from single-shot to multi-turn tool-calling agent
- Audit and fix agent prompt ↔ source code alignment
- Add multimodal image support for user attachments
- Fix false positive in curl pipe security check
- Suppress expected CancelledError tracebacks during graceful shutdown
- Add pytest suite: 782 tests, 68% code coverage (up from 21%)
- Fix 9 agent reliability issues with full test coverage
- Fix inter-session queueing: raise LLM semaphore timeout from 60s to 1800s
- Fix notification bell panel clearing user input on SSE updates
- Fix clean shutdown by replacing BaseHTTPMiddleware with pure ASGI
- Fix push notifications for reflect escalations and job failures
- Fix VAPID private key format for pywebpush
- Suppress /api/notifications polling logs
- Fix Web Push for network mode: auth + SW scope
- Add Web Push (VAPID) background notification support
- Style bell icon to match status bar theme + add mkcert setup docs
- Add standard mobile-web-app-capable meta tag alongside Apple-specific one
- Add notification bell with unified panel for questions + notifications
- Add notify_user tool and browser push notification support
- Add PWA support, revoke-access button, SSE task cancellation fix, localStorage auth
- Fix DB integrity, memory routing, reroute clusters, suppress polling logs
- Add ask_user chat-flow display and multi-client modal sync
- Fix DB integrity gaps + update SPEC_v2.md for memory routing changes
- Balance reroute file creation: allow clusters, block single-entry new files
- Fix _REROUTE_PROMPT: restrict moves to existing files only
- Add snooze Activity 3c: re-route misplaced memory entries
- Fix memory distillation routing: rich file catalog + explicit routing rules
- Fix H4/H5/H7/H8/H9/M1/M5/M11/M12: concurrency and safety hardening
- Mobile UI polish: fixed viewport, compact input, modal grab handles
- Fix H2/M2/M3/M13/M14: security guards, symlink fix, swipe UX, job flicker
- Mark M6/M7/M8/M9/M10/H6 as fixed in REVIEW_ISSUES.md
- Fix M6/M7/M8/M9/M10/H6: thread safety, cancel race, state machine
- Update SPEC_v2.md: document 10 commits since last amendment
- Fix auth cookie reload bug, epoch collision loop, and dedup threshold
- Fix token-in-URL security: use cookies for SSE auth, gate QR on --qr flag
- Add workspace/ to gitignore
- Enhance memory system: consolidation, ingestion, improved distillation and snooze
- Fix mobile breakpoint mismatch and unblock browse_web tool
- Add auth middleware, remote client onboarding, and critical bug fixes
- Add LogAct-inspired reliability features: diagnostic reflect, tool safety levels, execution metadata, worker cross-pollination
- Replace recursive workspace scan with directory-level navigation and search
- Milestone: Mobile UI, scout grep awareness, settings Network tab, youtube skill
- Add network access with HTTPS support and graceful server restart
- Update SPEC_v2.md: align with milestone commit (15 features documented)
- Milestone: App branding, Jobs UI overhaul, and quality-of-life improvements
- Move source image and video assets to assets/ folder
- Add app icon with animated GIF, favicon, and touch icons
- Add per-provider concurrency, Ollama model list, and Settings reorganization
- Overhaul tool call display with three-tier progressive disclosure
- refactor gallery-7HKVvcNOQb0: apply AI tooling Sonnet improvements
- Fix live SSE message ordering so assistant text and tool calls interleave correctly
- Add memory provenance, usage tracking, staleness pruning, and skill cooccurrence
- Fix stream GeneratorExit crashes, unstick dead PROCESSING sessions, and update youtube skill
- Restrict ticker scroll to live activity, not idle previews
- Fix stale activity ticker persisting for cron sessions after completion
- Make truncation visible and actionable for LLMs
- Add Monaco editor, file dates, and save button state management to Explorer
- Fix workers silently dying on LLM errors and misrouted model names
- Update SPEC_v2.md: align with 34 commits from past 72 hours
- Fix ReferenceError: pathChildren is not defined in file viewer
- Eliminate artifact abstraction, unify Explorer into Workspace
- Harden APIs, fix stream persistence, add glob tool, rewrite gallery skill
- Unify workspace/artifacts, protect skills, fix session deletion and shutdown
- Guard against empty base URLs clobbering defaults
- Fix settings: restore URL fields and refresh models on whitelist change
- Enforce workspace venv for all Python package installs (never system pip)
- Harden security and stability across 4 waves (27 fixes)
- Add mid-turn message injection: send messages while agent is processing
- Fix Explorer crash on large/binary files: add media preview, size guards
- Fix auto-title: route Ollama chat through native API with think=False
- Fix session cancellation: cascade to workers, kill processes, skip post-hooks
- Fix thinking-process title display and restore ticker scrolling
- Rename Chat to Session, add live activity ticker, fix thinking-process titles
- Rename Files panel to Explorer, add Skills tab with full CRUD management
- Fix settings tooltip clipping by using fixed positioning above modal overlay
- Add settings section tooltips and wire auto-evaluation into post-task hooks
- Fix snooze distillation crash when memory file parent directory doesn't exist
- Add typed failover errors, compaction-retry, deterministic tool ordering, session lane queuing
- Add disk-backed truncation, shlex bash security, structured tool metadata, atomic writes
- Fix send/stop button state bugs, modernize input area, add /cancel and /retry commands
- Polish UI: sidebar toggle, scrollbar placement, wider content, modal improvements, responsive fonts
- Add skill resource management: delete tools, overwrite feedback, executable fix, file_write access
- Fix toolmaker callable check, scout truncation, stuck detection drift, skill path messaging
- Add Skills system — filesystem-based capability packages with progressive disclosure
- Fix worker diagnostics, LLM slot starvation, memory bugs
- Fix reflect reading tool names from DB-stored tool_calls
- Fix tool name mapping for both tool_calls JSON formats
- Preserve browse_web enriched card on page refresh
- Pulse sidebar dots for active sessions (scouting/processing)
- Fix Playwright greenlet thread-affinity crash
- Update SPEC_v2.md: SSE drift prevention, reflect retry fix, model dedup
- Add SSE drift prevention: gap detection, reconciliation, health monitor
- Fix reflect retry state transition crash and model warning spam
- Fix asyncio task leaks and streaming state recovery after refresh
- Update SPEC_v2.md: single-stream SSE, stop button, snooze user insights
- Refactor to single-stream SSE: eliminate dual-stream race condition
- Add user insight extraction to Snooze idle-time agent
- Add stop button, fix stale question cleanup race
- Add ask_user notification system, reflect UI card, browse_web discovery
- --fresh now wipes memory files; filter polling endpoints from access logs
- Fix asyncio task leak, add tool arg visibility, add env settings tab
- Update SPEC_v2.md: Reflect hardening, DB hygiene, maintenance schedule
- Add DB hygiene: prune orphaned rows, WAL auto-checkpoint
- Skip duplicate user message save on Reflect retries
- Fix Reflect retry: use bounded while loop, verify each attempt
- Fix Reflect lifecycle: eliminate double hooks, off-by-one, add context
- Document Reflect in SPEC_v2.md: section 14.6, config, amendment
- Add Reflect SSE events and frontend handling
- Integrate Reflect into session lifecycle with retry support
- Implement Reflect: post-execution verification agent
- Add Reflect configuration: settings, session state, and UI section
- Improve scout intent matching: respect user's explicit tool preferences
- Always register browse_web, gate on browser_enabled at call time
- Add browser status bar indicator and enriched browse_web tool card
- Emit live browse.start/browse.done events from browse_web tool
- Add web access guidance to RULES.md and tool co-occurrence links
- Harden browse_web: SSRF protection, context isolation, resource limits
- Update SPEC_v2.md: audit fixes, browse_web tool, state machine cleanup
- Add Web/Browser section to settings modal
- Add Playwright browser cleanup to app lifespan shutdown
- Implement browse_web tool with Playwright + trafilatura
- Add trafilatura to optional requirements for browse_web content extraction
- Add browser settings: browser_enabled, browser_headless, browser_timeout
- Fix search_web type coercion bug for num_results parameter
- Show 'offline' in status bar when backend is unreachable
- Fix question modal auto-reopening after dismissal
- Fix shutdown event initialization race with threading lock
- Log cron protection list read failures instead of silently swallowing
- Lower compaction compression ratio gate from 50% to 35%
- Move compaction metadata to dedicated column, optimize session listing
- Remove dead RESETTING state from session state machine
- Protect emit_event sequence counter with threading lock
- Add thread-safe locking to scout cache
- Fix Phase C trimming: preserve _pinned messages during last-resort drops
- Fix worker spawn: remove deprecated asyncio.get_event_loop() fallback
- Add scheduler shutdown to app lifespan cleanup
- Fix scheduler init race condition with double-checked locking
- Fix markdown XSS: sanitize iframe, object, embed, form, style elements
- Fix FTS5 silent deletion failures: log errors instead of swallowing
- Fix done_sent flag: eliminate duplicate stream.done events
- WIP: snapshot before audit fixes
- Replace session badges with colored type dots and add legend footer
- Add sidebar session organization: time grouping, badges, tooltips, worker nesting
- Add jobs management system, global event bus, and scheduling enhancements
- Fix cross-session search: include user messages, add multi-query decomposition and context expansion
- Add scout cross-session FTS5 search and deep memory decomposition
- Auto-restore default model after agent-initiated switches
- Fix model switch registry gap and add cross-session artifact discovery
- Add model registry, fix OpenRouter streaming tool calls, normalize tool call formats
- Add tabbed settings modal with OpenRouter model management
- Redesign scout window: collapsed by default, show full report
- Add temporal context, tool call grouping, artifact viewer, code copy buttons, UI tweaks
- Add Snooze: idle-time memory consolidation and self-optimization
- Add tool output toggle, ephemeral scout visibility, and semantic dedup
- Fix event loop threading for tool extensions and harden scout fallback
- Add model-aware workers and scout-driven model selection
- Second-pass hardening: 9 fixes from verification audit
- Harden codebase: fix 15 critical/high issues from audit
- Fix tool chaining and final response after tool calls
- Add question notification and answer modal
- Fix bash fork error, ask_user aliases, and argument resilience
- Preserve settings.json on --fresh start
- Add --fresh flag and clean shutdown handling
- Fix 500 error on stale session SSE connection
- Fix Ollama native API tool message format
- Add OpenRouter model filtering and improve web search
- Add settings modal to frontend
- Fix duplicate token streaming and Qwen3 thinking mode
- Implement CAI v2 core system (Phases 1-10)
- Add project specification, docs, and configuration
