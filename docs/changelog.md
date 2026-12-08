# Changelog

A reverse-chronological summary of user-visible changes. For the full details of any entry, follow the git commit.

This is **not** a complete commit log — only changes you'd actually care about as a user. For the implementation-side history, see `git log`. For migration-induced upgrade steps, see [upgrade.md](upgrade.md).

---

## v3.5.2 — 2026-12-08

Version 3.5.2 is a patch release on `main`, tagged as `v3.5.2`. Migrations
v49 to v54 and a first-start cleanup of files the removed features left
behind; **copy any `DREAM-*.md` reports and adaptive data out before you
upgrade**. See [upgrade.md](upgrade.md#upgrading-to-352).

- **Automatic Backup-model failover is now a setting, off by default.**
  If you relied on it, turn on Settings, Providers & models, Model Roles,
  "Switch to the Backup Model Automatically When a Call Fails"
  (`auto_backup_failover`). The scout never uses the Backup model.
- **Dream is smaller and stricter.** It finds contradictions and stale
  memory only, judges each finding once, requires a quote from both
  entries, and archives the losing entry instead of writing a note. The
  periodic report, the deep probe and scout replays are gone.
- **No model grades your turns.** Every turn ends with a plain record built
  from worker checks and how the turn finished; a turn nothing checked is
  `unchecked`. Retries come only from a failing worker check.
- **Removed:** per-session gates, the canary suite, the Self-checks and
  Trust tabs, the eval-retry loop and the adaptive tables.
  Leftover folders and `DREAM-*.md` reports are deleted on first start.
- **Secrets are masked in memory.** API keys, bearer tokens, key blocks and
  similar text are masked on write and in a daily sweep; workspace files are
  only reported, never rewritten.
- **Agents can open their own workspace pages** with `http_get` and the
  browser tools.
- **Long-running work is easier to see.** One alert for a session busy for
  more than a day, and a busy parent holds its workers' transcripts for at
  most 7 extra days.
- **Fewer stuck waits.** Your message to a parent waiting on workers runs at
  once; model slots are shared fairly; timers start when a slot is granted;
  RLM runs and workers are capped correctly; turn records are exact.
- **Daily workspace hygiene** trims old kernel snapshots, scratch folders,
  stale venvs and caches, and the Storage tab shows the workspace size.
- **Long work is no longer cut by fixed limits.** The per-session time
  limit is gone. The tool-round limit is now a progress check every 500
  rounds that healthy work passes, with a hard stop at 5,000 rounds a turn.
  One shell command may run for up to 2 hours, background jobs have no
  default time limit, terminals stay open while they print, a parent waits
  up to 24 hours for its workers, and an RLM run gets one hour of model time
  (two with queueing). Stop and a new message always work.
- **Settings is shorter and stricter.** Limits sit in an "Advanced" fold,
  a "Changed from default" filter shows what you changed, and the
  OpenAI-compatible model list has an editor. 44 settings nobody tuned are
  now fixed values, listed in [internals/limits.md](internals/limits.md).
  An invalid value is refused with a message instead of being dropped, and
  three security keys (`mcp_stdio_enabled`, `trust_local_requests`,
  `cors_origins`) can only be changed in `data/settings.json`.
- **Your saved settings are kept.** On first start, only a value still equal
  to an old default moves to the new one (`max_tool_rounds`,
  `shell_timeout`, `rlm_timeout_seconds`). The check-retry settings are
  renamed `check_max_retries` and `check_max_retries_worker`; saved values
  carry over. See [upgrade.md](upgrade.md#limits-and-timeouts).
- **Changes that apply at once.** The command, MCP call and RLM run limits
  take effect on the next call without a restart; deleting a session stops
  its background jobs.
- **Deleting a session cleans up its background jobs.** Each running job
  is stopped and recorded as `killed`, and its log folder is removed. The
  automatic clean-ups of old worker, scheduled and journal sessions do the
  same. Job records and log folders left by sessions deleted earlier are
  removed on the next start.
- **The push keys cannot be changed through the API.** Both Web Push keys
  are set once at first start; a request that tries to change either is
  refused.
- **The timeline shows what was checked.** The Verify card lists the files
  a worker's check found or missed, and says when checks do not apply to a
  turn. A worker wait that timed out has a badge, a refused worker steer
  shows a line in the chat, and end reasons read in plain words. The old
  eval card is gone; old timeline rows from it read as "retry".

## v3.5.1 — 2026-12-05

Version 3.5.1 is a patch release on `main`, tagged as `v3.5.1`. No
migrations; one dependency cap (`av<19`) and new settings. See
[upgrade.md](upgrade.md#upgrading-to-351).

- **Qwen4 and other thinking models on vLLM work end to end.** Thinking
  replies are no longer cut off, and unsupported effort levels are handled.
- **Paid models only when needed.** The local model is the default. A paid
  model is used when the local one is stuck, lacks a capability, or you ask
  for one, and then the cheapest that fits. Prices show in the model list,
  every call is counted with its cost, and a notice shows when a paid model
  is in use.
- **Workers report sooner.** Waiting returns when the first worker
  finishes or a worker sends a message, and you see each worker's progress
  and the files it wrote.
- **Corrections take effect at once.** A message you send while the model
  is writing stops that reply.
- **Long chats stay fast.** Fewer prompt-cache misses, and compaction works
  in long turns with corrections.

## v3.5.0 — 2026-12-04

Version 3.5.0 is a minor release on `main`, tagged as `v3.5.0`. Three
migrations (v46–v48), new settings, and two new dependencies (`Pillow`,
`pyte`). See [upgrade.md](upgrade.md) before updating.

- **Incognito sessions.** Start one with the eye-off button beside
  "+ new" or `/incognito`. The agent can read memory but not write it,
  files stay in the chat's own folder, and background learning never reads
  it. Delete removes the transcript, the files and every record of it. A
  notice shows when text leaves this machine. See
  [the limits](security.md#incognito-sessions).
- **Reasoning models on a self-hosted server.** The model's thinking shows
  as a folded "Thinking" block above the answer. Set the effort for agent
  turns and background work in Settings, or for one session in the model
  menu.
- **Pictures in the chat.** A workspace picture in an answer is a
  thumbnail; several form a grid. Click one for a full-size viewer with
  arrow keys, open and download.
- **Players and previews in the chat.** Workspace video and audio play
  inline. An HTML or SVG page gets a "Preview here" button.
- **Explorer thumbnails, grid and multi-select.** Rows show pictures, a
  toggle switches to a grid, and you can select several files to download
  as a .zip, move, archive or delete.
- **Open and save without leaving the app.** Files open in an in-app
  viewer. On a phone or in the installed app, saving opens the share sheet.
  A phone video your browser cannot play gets a playable copy.
- **Generated pages run their scripts.** A game or chart the agent writes
  now works, still walled off from the app. Its view link lasts 1 hour.
- **Reflect no longer re-runs turns.** It records lessons for next time.
  Gates are the automatic retry. Set `reflect_llm_retry` to `true` for the
  old behavior.
- **Safer web tools and local API.** The agent's web tools cannot reach
  private addresses or this server's API, and a web page cannot drive the
  API by pointing its name at this machine. Opening Pernix by a DNS name in
  localhost mode now needs that origin in `cors_origins`.
- **A message mid-turn is heard now.** It stops a bash command that has
  run 15 seconds or more, instead of waiting for it to finish.
- **Long batch jobs are no longer cut at 30 minutes.**
  `llm_session_timeout` defaults to `0` (no cap).
- **Scratch folder.** The agent's temporary files go to
  `data/workspace/tmp/`. Entries untouched for 3 days are deleted.
- **Tablet columns resize by finger.** On a docked tablet, drag the grip on
  the sidebar or Explorer edge.
- A worker that was stopped is no longer reported as having produced
  nothing. When a worker ends without a written result, its parent now
  hears how it ended (cancelled is named as a stop, not a failure), how
  many tool calls it made, its last progress notes, and the files it
  wrote, with `resume_worker` as the way forward. Before, a worker whose
  replies held only tool calls read as "NO OUTPUT" however much it had
  done.
- `terminal` and `browser` follow-ups: a repeated `open` returns the
  terminal or page that is already open; pressing the same key again in
  a terminal is no longer flagged as a stuck loop when the screen
  changed; `open` waits for the program's first output.
- Two new tools for work that needs a conversation. `terminal` runs a
  program on a real pseudo-terminal and keeps it open between calls: ssh
  sessions, REPLs, installers that ask questions, full-screen text UIs. It
  returns the screen as plain text. `browser` keeps a web page open: click,
  type, log in, take screenshots the model can see, run script. It also
  works on pages drawn on a canvas, which `browse_web` cannot read. Both
  take input as text with named keys (`ls -la<enter>`, `<ctrl-c>`), and a
  parent and its workers can share what either opened. New settings:
  `terminal_*`, `browser_max_sessions`, `browser_session_idle_s`. New
  dependency: `pyte`.
- The sidebar opens with Today open and every other group folded,
  spaces, Pinned and Archived included. A fold you make holds until the page
  reloads. Folds used to be saved forever.
- Opening the UI while a conversation is running now opens that
  conversation. A running worker opens its parent. Cron, snooze and canary
  runs never take the first view.
- Archiving a session now archives its workers and RLM runs too. Before, they
  stayed in the list with no parent and showed up loose below the last
  group, where folding could not hide them.

## v3.4.2 — 2026-11-04

Version 3.4.2 is a patch release on `main`, tagged as `v3.4.2`. No migration
and no new setting.

- The turn grader now sees each tool result whole, unless the turn is too
  long to fit. It used to see only the first 5,000 characters, which hid the
  web results behind search_web's memory notes and led to a false "retry".
- A grade that disputes text the grader was never shown is now turned into
  a pass with lessons.
- search_web's memory notes are shorter (1,800 characters), so the live
  results come near the top.
- A grade that ran after the turn says "graded after the turn, observe
  only" and that nothing was retried.

## v3.4.1 — 2026-11-04

Version 3.4.1 is a documentation release on `main`, tagged as `v3.4.1`.

- The installation guide now lists the `--server` startup flag and says the
  uvicorn fallback is deprecated.
- The network-mode guide now explains HTTP/2 and which TLS key formats work.

## v3.4.0 — 2026-11-04

Version 3.4.0 is a minor release on `main`, tagged as `v3.4.0`. No migration,
no new setting. It adds one dependency, `granian`.

- **HTTP/2 for every network install.** Pernix now serves with Granian, so the
  browser talks to it over one HTTP/2 connection instead of up to six HTTP/1.1
  ones. With several tabs or the app plus a tab open, requests no longer
  queue behind the live streams, which is what made reloads and buttons hang.
- **Faster restarts.** A stop or restart finishes in under a second instead
  of waiting 15 seconds for open streams.
- **Uvicorn is deprecated.** A local install on plain HTTP still runs on
  uvicorn and logs a warning saying so. It will be removed in a future
  release, when Pernix serves every mode with Granian.

## v3.3.4 — 2026-11-04

Version 3.3.4 is a patch release on `main`, tagged as `v3.3.4`. No migration,
no new setting.

- **Opening a long session is faster.** The transcript no longer re-measures
  itself after every message while it loads, and the sidebar no longer
  rebuilds itself inside the click.
- **Less data every ten seconds.** The session list no longer carries each
  session's system prompt, which the sidebar never showed. Scripts that read
  `system_prompt` from `GET /api/sessions` should read it from
  `GET /api/sessions/{id}` instead.

## v3.3.3 — 2026-11-04

Version 3.3.3 is a patch release on `main`, tagged as `v3.3.3`. It changes
only the web client: no migration, no new setting.

- **Deleted sessions stay deleted.** Deleting several sessions in a row could
  bring one back in the sidebar for a few seconds, and clicking it showed
  errors. A deleted session now stays out of the list and cannot be opened.
- **A delete that fails now says so**, and the session stays in the list.

## v3.3.2 — 2026-11-04

Version 3.3.2 is a patch release on `main`, tagged as `v3.3.2`. It changes
only the web client: no migration, no new setting.

- **No more typing lag with a big archive.** With "Show archived" on, the
  sidebar redrew every archived session each time the list refreshed, which
  froze the page for a fifth of a second every ten seconds while an agent
  worked. The Archived group now shows its first 50 sessions, with a
  "Show all" button for the rest, and draws nothing while folded.

## v3.3.1 — 2026-11-04

Version 3.3.1 is a patch release on `main`, tagged as `v3.3.1`. It changes
only the web client: no migration, no new setting.

- **No more minute-long reloads.** With two Pernix windows open, the
  browser's connections to the server could all be held by live streams, and
  a reload waited 60 s for one. The app now opens from its cached copy after
  3 s and updates that copy in the background.
- **Background tabs let go of their connections.** A tab you are not looking
  at closes its live session stream after 30 s, unless the agent is still
  working, and catches up when you come back.
- **Session-list reload guard.** The sidebar list reloads at most four times
  a second, however many things ask for it at once.

---

## v3.3.0 — 2026-11-03

Version 3.3.0 is a minor release on `main`, tagged as `v3.3.0`. One migration
(v45) and one new setting. See [upgrade.md](upgrade.md) before updating.

- **Faster follow-up turns.** The scout plans once per session, on the first
  real message. Later turns get a quick memory search with no model call. The
  tool list stays the same for the whole session, so a local model reuses the
  cached prompt: on a 67k-token chat a new turn went from about 12 s of prompt
  processing to about 3 s. The agent finds any other tool, skill or memory with
  `lookup` and runs a tool outside its list with `use_tool`. Set
  `scout_first_turn_only = false` to plan every turn as before.
- **Skills load whole.** The scout names the skill for the task and the agent
  loads it with `load_skill`, so the full text stays in the conversation
  instead of a copy cut at 5,000 characters.
- **Workers.** `retry_worker` is removed: it cancelled a worker with no check
  and lost its task. Use `resume_worker` or `spawn_worker`. Asking for a
  result too soon now says the worker is still running and points at
  `await_workers`, instead of calling it failed.
- **No memory lost to archived files.** A maintenance pass could move live
  entries into an archived file, where the next index rebuild dropped them.
  Moves now reopen the file and keep its old entries archived, and startup
  repairs any file already affected. The memory store also starts at boot, so
  the first turn after a restart no longer waits for an index rebuild.
- **Better self-improvement data.** Each grade is filed under the model that
  ran the turn, even after a mid-session switch. Skill proposals may only
  contain code the session actually ran successfully, and refine now reads tool
  calls correctly. A "thanks" turn no longer triggers memory or skill passes.
  A skill too full for its proposals to apply raises one notification.
- **Smoother under load.** Files search, uploads, embedding work and memory
  distillation run off the event loop, so one slow job no longer freezes other
  sessions. The sidebar list is gzipped, and long days fold at 50 rows.
- **Clean shutdowns.** Docker now gives Pernix 45 s to stop, so deploys stop
  cutting off its shutdown.
- **Answers you can check.** A reply that claims work with no tool call, or
  cites a source nothing in the turn showed, is challenged once. Repeat loops
  end with a forced answer. Self-hosted Qwen stops at a stray `</think>`.
- **Failover alerts that mean it.** Choosing your backup model is no longer
  reported as a failover, and one incident is tracked across midnight.

---

## v3.2.1 — 2026-10-14

Version 3.2.1 is a patch release on `main`, tagged as `v3.2.1`. No migrations.

- **Repeated shell commands are caught.** If the agent runs the same shell
  command again and gets the same output, the stuck detector now counts it as a
  loop, warns the agent and stops the turn if the loop goes on. Re-running a
  command after editing a file, or checking a log that is still changing, is
  not affected.

---

## v3.2.0 — 2026-10-04

Version 3.2.0 is released on `main` and tagged as `v3.2.0`.
See [upgrade.md](upgrade.md) before updating an existing installation.

- **A smaller supported surface.** Telos, Candor, adaptive policies/trials,
  heartbeats, toolmaker, skillmaker and the feature-evaluation loop are retired.
  Skills remain editable Markdown files; goals, gates, workers and cron remain.
- **Checks and feedback you can inspect.** The four-task canary suite runs on
  deploy, model change or demand. Trust separates accuracy on graded fixtures
  from whole-suite success and completion. Factual grading corrections must
  cite paired tool results; unsupported corrections are withheld from retry
  guidance and notifications, and count as ungradable in hold-outs.
- **Safer skill changes.** Self-healing remains on by default, subject to size,
  confidence, duplicate-content and per-skill rate checks. Migration v44 journals
  exact backups and revisions. Rollback protects newer edits and supports
  interrupted applications; old unjournaled applications need manual recovery.
- **Responsive maintenance.** Consolidation and rerouting save their scan
  position and work in bounded batches. Cancellation stays cancelled across
  cycles, slow memory activities cannot starve the rest of the ladder, and
  failed splits back off while other files progress. Health exposes activity
  failures, durations and the last successful cycle.
- **Reliable long work.** Session cancellation, queued turns, worker delivery,
  SSE recovery, cron outcome records and shutdown handling are hardened.
  Detached jobs reconcile automatically and new jobs record their actual finish
  time; legacy unknown timestamps stay unknown.
- **Clearer everyday controls.** A full-width composer with an expand editor,
  answer feedback and the Trust tab, plus Needs you / Activity notification
  tabs and configurable notification tiers. Scout uses one planning round by
  default; additional rounds remain configurable.
- **Operational fixes.** Atomic settings and schedule writes, cached skill
  validation, bounded RLM previews and backup-completion tracking. Application
  and access logs are separate, with 35 compressed daily archives per stream.

Migrations **v36–v44** run on startup when upgrading from 3.1. Removed settings
are ignored; historical adaptive tables are retained. The [upgrade guide](upgrade.md#upgrading-to-32)
explains backups, removed integrations and legacy skill recovery.

## v3.1.0 — 2026-09-03

Everything since v3.0.0 (2026-08-26) in one tagged release: a week of field campaigns on the reference box, one commit per finding. The quick tour of what's new, then what's gone. Most of it ships **off by default**; a couple of exceptions are on by default and called out below.

**Spaces.** Named, colored groups of long-lived sessions that share directives, memory, workspace, and kernel — a space's chats never roll off the sidebar, and cron jobs, RLM runs, and memory writes all route through it. See [guides/spaces.md](guides/spaces.md).

**Space suggestions** (off by default, `space_suggest_enabled`). At idle, Pernix looks at the ordinary chats you keep coming back to and offers — never creates — a space for the habit: a sparkle row in the sidebar, a review sheet with a drafted directive, and a decline that's remembered so the same grouping isn't re-proposed.

**A native MCP client.** External Model Context Protocol tool servers — local (stdio) or remote (Streamable HTTP) — register as first-class Pernix tools with scout curation, the safety gate, and health metrics. On by default (`mcp_enabled`) but fully inert with zero servers configured; paste a Claude Code / Cursor config straight into Explorer → Capabilities → Servers (MCP). See [mcp.md](mcp.md).

**The front end, rebuilt for someone who did not write it.** A light theme (System/Dark/Light under Settings → Providers & models → Appearance), accessibility as a floor (keyboard operability, focus rings, live announcements), a real phone-and-tablet tier (`compact.css` + `touch.css`, replacing `mobile.css`), the Explorer and Settings regrouped into five and six purpose-based groups, a resizable sidebar, and a State timeline that opens on a **Lane** of turns, tells the **Story** of the one you pick, and draws the state machine as a **Map** (Mermaid is gone).

**Archive, not delete.** A chat can be archived — kept, searchable, read-only — instead of deleted. A daily sweep archives plain chats idle past `session_archive_idle_days` (default 30 days); a separate setting controls hard-deletion of old archives (default: never). The new Storage tab owns both knobs, plus database size and backup rotation.

**The self-improvement stack gets sharper.** Skill self-healing that actually fires (a workaround a session finds now folds back into the skill), a change-driven canary suite (golden tasks re-test only what a change touched, instead of everything every night), outcome-driven adaptive retention (a hint that's cited but wrong now retires), a scout audit, and a reflect calibration pass.

**The September stability audit.** 122 findings across 11 passes on the reference deployment; every Critical and High one fixed at its mechanism with a dated regression test under `tests/regressions/`.

**Gone:** the never-used `get_tool_schema`, `delete_skill`, and `list_skills` agent tools (the Explorer's own delete action and `discover_tools`/`discover_skills` already covered what they did), Mermaid (3.3 MB) from the timeline, and `mobile.css`.

Migrations **v30–v35** run automatically on first start. Action items, if any apply to you, are in [upgrade.md](upgrade.md#2026-09-03--v310).

*Credits: built by Calvin ([@calvincs](https://github.com/calvincs)) with Claude (Anthropic) pair-programming the whole arc — and Pernix itself, which ran the field campaigns on the reference box, surfaced its own failures, and validated the fixes.*

## v3.0.0 — 2026-08-26

The first tagged release since v2.9.0, and the biggest. The quick tour of what's new, then what's gone. Everything new that changes agent behavior ships **off by default** unless noted.

**Long-running autonomy.** Deterministic **gates** (shell checks the Reflect quality gate cannot overrule), persistent **goals** with token/time/continuation budgets, and **heartbeats** — recurring instructions steered into running work. Composes into unattended multi-hour tasks. See [internals/autonomy.md](internals/autonomy.md).

**The session kernel.** An optional persistent per-session Python REPL (`repl` tool): variables survive rounds, turns, compaction, and — via snapshots — restarts. Huge tool results auto-bind as variables instead of flooding context. See [internals/autonomy.md](internals/autonomy.md).

**Background jobs** (on by default, `jobs_enabled`). `job_start` / `job_status` / `job_tail` / `job_kill` make detached long compute first-class: output captured to a log, completion durable across server restarts, wall-clock caps, whole-group kill.

**`view_image`.** The agent can look at images it renders or downloads: on a vision model, `view_image(path)` routes a workspace image into the next round's context as real pixels.

**Semantic memory retrieval.** Set `embedding_model` and memory search becomes hybrid BM25 + vector with `[[wiki-link]]` expansion at recall. A local CPU embedding fallback keeps recall alive when the remote embedding model goes down.

**The self-improvement stack.** The golden-task **canary suite** measures whether the agent is actually getting better or worse; the governed **adaptive layer** applies low-risk policy edits with a veto window, full history, and one-click rollback; **Telos** adds a non-convergent drive with correction machinery. See [internals/canary.md](internals/canary.md). (Telos and the adaptive layer were retired in 3.2.)

**RLM grows up.** Every `rlm_process` run now gets a live, read-only trace session nested in the sidebar; a run whose result was orphaned by a turn teardown is surfaced on the next turn instead of vanishing; cancels report as cancels, not failures.

**Voice input.** A mic button with four engines — local whisper, remote whisper, model-direct audio, browser dictation — each labeled with exactly where your audio goes. Plus: paste a screenshot straight into chat.

**Three model roles instead of six.** **Primary** (`llm_model`), **Background** (`background_model`), **Backup** (`fallback_model`). If you had a distinct `scout_model`, copy it to `background_model`; stale keys are ignored, not fatal. See [deployment/llm-providers.md](deployment/llm-providers.md).

**Native OpenAI-compatible provider.** Point `openai_base_url` at api.openai.com, vLLM, LM Studio, or llama.cpp; key via `OPENAI_API_KEY`.

**Defaults modernized.** `max_tool_rounds` 10 → 50, and a healthy turn that exhausts it now auto-continues once (`round_cap_auto_continue`); the context budget derives from the model's real window; prompt-cache breakpoints for Anthropic models via OpenRouter; Ollama reasoning mode is a per-role setting.

**Removed: the workflow engine.** Never used — literally zero invocations — and structurally at odds with how an agent works. Skills + workers + gates + goals + `schedule_job` cover everything it did; conversion table in [upgrade.md](upgrade.md#2026-08-12--the-workflow-engine-was-removed). Also removed: the `schedule_workflow` tool and the six-role model scheme.

The DB schema lands at **v29** (from v19); all ten migrations run automatically on first start. Action items, if any apply to you, are in [upgrade.md](upgrade.md#2026-08-26--v300).

*Credits: built by Calvin ([@calvincs](https://github.com/calvincs)) with Claude (Anthropic) pair-programming — and Pernix itself, whose reference deployment ran the field campaigns that surfaced and validated most of these changes.*

## 2026-08

**The workflow engine was removed.** `run_workflow` and its six sibling tools (seven in total), the `/api/workflows` routes, the Explorer's Workflows tab and `WORKFLOW.md` parsing are gone. It was never used — zero invocations across the reference deployment's entire history — and a step graph you have to declare before the work begins is the one assumption an agent lets you drop. Everything it did is still available from its parts: write the procedure as a **skill**, run steps with `spawn_worker` / `await_workers`, pass data through workspace files, enforce hard pass/fail with **gates**, schedule with `schedule_job`, bound long runs with **goals**. Your `data/workflows/` directory is left alone and no migration runs. If a cron job or skill of yours calls `run_workflow` by name, rewrite its prompt. Full rationale and a conversion table in [upgrade.md](upgrade.md#2026-08-12--the-workflow-engine-was-removed).

**Skill-improvement proposals moved to `/api/skills/proposals*`.** They were served from the workflows router by accident of history; they target `SKILL.md` files and are unrelated to workflows. The Explorer already points at the new paths — only external callers need updating.

## 2026-07

**Pernix can now dream: idle-time introspection that fact-checks its own memory.** A new Dream add-on — off by default, Settings → Dream (Introspection) — runs as the final snooze activity: it examines memory, Candor evidence, and post-mortems; raises typed hypotheses about itself (contradictions, stale memory, ineffective lessons, tool patterns); and tries to *falsify* them against recorded outcomes, including counterfactual scout replays of past failed turns. Nothing influences live behavior until validated — the observable output is a weekly report in `workspace/dreams/` and a read-only **Dream journal session** per day in the sidebar (purple dot, own legend filter). See [internals/dream.md](internals/dream.md). (migration v19)

**The agent now learns how reliable its own tools actually are.** A new Candor add-on — off by default, Settings → Candor (Operational Memory) — records tool outcomes and reflect verdicts into an auditable evidence ledger and gives scout an `[OPERATIONAL INTEL]` exception report before each turn: degraded tools are flagged, healthy ones are omitted, so silence means "no known problem." The agent can also answer reliability questions on demand (`predict_reliability`, `why_reliability`). (Candor was retired in 3.2.)

**Snooze cycles now run to completion instead of being cut off mid-ladder.** The old 60-second wall clock starved the tail of the maintenance ladder behind one slow model call. Cycles now run until every activity finishes; your activity (a prompt, a cron fire, shutdown) cancels them instantly — even mid-LLM-call — and interrupted work resumes next cycle. `snooze_max_cycle_seconds` (now 900) is demoted to a hang backstop. A localhost-only `POST /api/admin/snooze-cycle` triggers a cycle on demand for debugging.

**Memory consolidation no longer silently loses entries.** Fused entries keep their type, tags, and weight; entries the merge verdict omitted are rescued instead of stranded in archived files — previously unbounded silent data loss. The advertised `@tags:` recall filter now actually filters (it used to degrade to an ordinary search token), and recall output now shows each entry's age and origin (`@origin: external` marks web-derived content).

**Scout no longer hands the agent a blank report.** A scout that ran out of revision rounds could previously submit nothing — the turn proceeded planless. The final round now always retains `submit_report`, and a scout that still never submits degrades to a deterministic fallback report instead of an empty one.

**`SOUL.md` and `RULES.md` now reach the model whole.** The identity/rules/session files are injected verbatim by the context compiler instead of being excerpted by scout — so a rule you write is a rule the model sees, every turn. Long files are capped at 32K chars with a loud log warning instead of silent truncation.

**The agent can now fully analyze inputs far larger than any model's context window.** A new RLM (Recursive Language Models) add-on — off by default, enabled in Settings → General → RLM (Recursive Processing) — gives the agent an `rlm_process` tool: instead of paginating a huge file and losing the whole-picture view, the input is held as a variable in a sandboxed Python REPL and a root model writes code to slice it, delegating chunks to budgeted sub-model calls until it has one answer. Works on documents, corpora, transcripts, logs, and codebase dumps. You pick the root and sub-call models under Settings → Models → Model Roles *(superseded 2026-08: the dedicated RLM model roles are gone — the root now runs on the Primary model, sub-calls on Background)*; iteration/sub-call/time caps prevent runaway runs; model-written code runs in a separate locked-down process that never sees your API keys. Run traces land in `workspace/rlm/<run_id>/` and are auto-purged after 30 days.

## 2026-05

**Scout context now includes UTC and local time.** The scout's input and the main agent's `[TEMPORAL CONTEXT]` block both now show two timestamps: `Current time (UTC)` and `Current time (local)` (the machine's system timezone, e.g. CDT). Previously only UTC was shown, causing the agent to report the wrong calendar date for users in non-UTC timezones. The temporal context block also gained a `FINDING SESSION HISTORY` guidance note explaining when to use `list_recent_sessions` (chronological, timestamp-ordered) vs `search_sessions` (FTS5 keyword search over message content — not date-based). (commit `69bab50`)

**`search_web` and `browse_web` are now gated at registration time.** Previously both tools registered unconditionally at startup and only checked their settings flags (`web_search_enabled`, `browser_enabled`) when actually called — so the scout and tool registry always saw them as available even when disabled. They now skip registration entirely when the flag is off, so `discover_tools`, the scout's baseline search, and schema exports never surface a tool that will fail. Restart required for flag changes to take effect (the registry is built once per process). (commit `69bab50`)

**Memory entries can now be corrected or deleted in place.** Two new agent tools, `update_memory(file, epoch, content)` and `forget(file, epoch)`, let the agent fix a wrong stored fact rather than appending a contradictory entry next to it. Both are `safety_level=caution`. The store is still append-by-default for `remember`, `ingest`, distillation, and Snooze — only these explicit tools mutate. Epochs are preserved across updates so cross-references stay valid. `recall` / `search_memory` outputs now include `epoch=N` per result so the agent knows which entry to target. (commit `d9867dc`)

**Reflect retry budget gate no longer over-blocks at high `scout_timeout`.** The threshold formula `scout_timeout × 3 + 30` is now capped by the new `reflect_retry_budget_cap_s` setting (default 600 s). Previously, `scout_timeout=266 s` produced a 828 s threshold that blocked retries with 826 s of LLM budget remaining — 13+ minutes of usable time treated as "exhausted." Default `scout_timeout=90 s` behavior unchanged (300 s threshold). (commit `d9867dc`)

**Reflect now sees real tool result bodies, not just call counts.** The compact-evidence path (which only sent reflect a tool-summary with counts/failures and the agent's final response) is replaced with per-attempt-transcript visibility plus a structured **turn digest** that reflect emits alongside its verdict. The digest carries forward to the next scout on retry, so scout-N+1 plans against verbatim tool-result excerpts instead of a free-form summary. Verdict-first emission in the prompt prevents narrative drift. The legacy `reflect_full_transcript` setting is now a no-op (deprecated). New settings: `reflect_emit_digest_on_pass`, `reflect_digest_max_chars_per_excerpt`. Regression target: false-negative retries on factually-supported answers (e.g. agent crawls a URL, returns it, reflect dismisses it as hallucinated because it never saw the page body).

**search_web is now strictly Tavily-gated.** The DuckDuckGo fallback was removed. Without `TAVILY_API_KEY` in `.env`, `search_web` returns a setup hint rather than degrading silently. This avoids surprising "results aren't very good" behavior. (commit `2bd843d`)

**ask_user dialog now persists across page refresh and unblocks the agent on dismissal.** Closing or refreshing a tab while the agent was waiting for input no longer leaves the session stuck. (commit `13587fb`)

**Custom tools register into the active schema immediately after `create_tool`.** Previously needed a session restart to be visible. Now the agent can author a tool and call it in the same turn. (commit `82f9e50`)

**Custom tools are excluded from formatters and git** — the `core/tools/builtin/custom_*.py` files are gitignored and treated as user data, not source. Authoring a tool no longer pollutes the project's lint or git status. (commit `c198cff`)

**Memory search overhaul** — `prepare_fts_query()` no longer strips hyphens or short tokens (so `2026-04-27` queries work). Hybrid search adds a ripgrep fallback when FTS5 returns nothing. New `deep_recall()` tool runs LLM-backed multi-query search and returns a synthesized answer instead of raw search noise. Snooze now health-checks the index on startup so manual file edits are visible without a 6-hour delay. (commit `db95006`)

**Agent identity refactor.** The file in `data/agent/` previously called `AGENTS.md` is now **`SESSIONS.md`** and holds deployment-specific session context (timezone, recurring intents, naming conventions). Falls back to `INSTRUCTIONS.md` if absent. SOUL.md adds `Anticipatory` and `Calibrated` core traits. RULES.md gains a Proactive Behavior section. (commits `590f33b`, `49469e7`)

**Session-state state machine v2.** The 5-state legacy enum (`IDLE | SCOUTING | PROCESSING | ERROR | DELETED`) was replaced with a true 10-state machine: `IDLE_READY`, `SCOUTING`, `PROCESSING`, `COMPACTING`, `PAUSE_REQUESTED`, `PAUSED`, `CANCELLING`, `FINALIZING`, `AWAITING_USER`, `AWAITING_WORKERS`. Plus terminal markers (`COMPLETE`, `ROUND_CEILING`, `COMPACTION_FAILED`, `CANCELLED`, `ERROR`, `SCOUT_ERROR`, `BUDGET_EXHAUSTED`). All transitions go through `sessions.state_v2.transition()`, persist to `session_state_log`, and emit `session.state_changed` SSE events.

**Restart recovery for stuck sessions.** Sessions stuck in `PROCESSING` or `AWAITING_WORKERS` from a prior crash are reconciled to `IDLE_READY` immediately at startup, instead of waiting for the 5-minute reaper tick. (migration v16, commit `cf849fa`)

**`delete_skill` and `delete_workflow` tools.** Both are dangerous (require `ask_user` + `approve_dangerous_tool`); cron sessions auto-bypass the gate. (commit `9085876`) *(`delete_workflow` removed 2026-08; `delete_skill` removed 2026-09 — zero uses in 10 weeks, UI delete covers it.)*

**Workspace upload limit raised from 10 MB to 250 MB.** Per file. Useful for media-cast skills and bulk file analysis. (commit `9b883b3`)

**Session reliability fixes.** Several rare deadlock and stuck-state issues fixed across the agent loop, scout bypass logic, ask_user reentry, and reflect-as-compiler edge cases. (commits `0e83411`, `559db98`, `ae5969d`, `d81ac97`)

**Three-second rapid-fire merge.** If you send a follow-up message within 3 seconds of the previous one, Pernix folds it into the running turn instead of starting a new one. Prevents the "I sent two messages, the agent got confused" bug.

---

## 2026-04 (state machine + reliability wave)

**Reliability & observability wave** — bounded retries, scout retry-on-empty-approach, reflect failure classification, post-mortem records, snooze health checks.

**Concurrency and safety hardening** — `_spawn_lock` in worker spawner to guard TOCTOU, semaphore enforcement for both Ollama and OpenRouter, llm_session_timeout cap.

**Memory expansion + DB integrity** — FTS5 index isolation, BM25 score thresholds, dedup interval, consolidation threshold tuning.

**Auth and security hardening** — Bearer token rotation, localhost auth bypass, SSRF blocks for RFC-1918 ranges in `http_get` and `browse_web`.

**Network and mobile mode** — `network_enabled` flag, auto-generated self-signed cert, QR-code login flow, Web Push via VAPID.

**Earlier April** — many smaller changes around tool safety levels, the dangerous-tool approval gate, snooze tuning, and prompt-acceptance policy.

---

## Database migrations (chronological)

The DB schema is at v35. Each migration runs automatically on next start. Unless you've made manual changes to `data/sessions.db`, you don't need to do anything — Pernix migrates forward in place.

| Version | Description |
|---|---|
| 1 | Initial schema (sessions, messages, artifacts, token_usage, questions, notifications) |
| 2 | Snooze support (snooze_state table, snooze_reviewed_at column) |
| 3 | Messages FTS5 for cross-session search |
| 4 | Merge orchestrator session-type into normal |
| 5 | Add metadata column to messages, session_role index |
| 6 | Add subtitle column, reset broken thinking-process titles |
| 7 | Add project + workspace_path to artifacts (unified workspace) |
| 8 | Add latency_ms to messages (tool execution tracking) |
| 9 | Add push_subscriptions for Web Push VAPID |
| 10 | Add post_mortems for reflect-as-compiler artifacts |
| 11 | Add scout_signals for snooze-curated observations |
| 12 | Add post_mortems.synthesized_at watermark |
| 13 | Add session_state_log for state machine forensics |
| 14 | Add workflow_runs and skill_improvement_proposals tables |
| 15 | Session-origin proposals + trial-use tracking |
| 16 | Persist v2 state and watched_worker_ids on sessions for restart recovery |
| 17 | Add pinned flag on sessions for sidebar pinning |
| 18 | Add rlm_runs audit index for RLM (recursive processing) runs |
| 19 | Add dream_hypotheses and dream_reports for Dream (introspection) |
| 20 | RLM run view sessions (`rlm_runs.ui_session_id`) |
| 21 | `cron_runs.fire_time` — claim-before-deliver cron scheduling |
| 22 | `gates` table for deterministic gates |
| 23 | `session_goals` + `token_usage.goal_id` for persistent goals |
| 24 | `canary_runs` for the golden-task canary suite |
| 25 | `adaptive_*` tables for the adaptive layer |
| 26 | One-active-goal-per-session unique index (older duplicates retired) |
| 27 | `jobs` table for background jobs (`job_start`/`job_status`/`job_tail`/`job_kill`) |
| 28 | Questions become an audit trail (`answer`, `answered_at`; rows kept) |
| 29 | `rlm_runs.surfaced_at` — orphaned-run surfacing (history backfilled) |
| 30 | Canary run outcomes: separate timeout/error/noop from honest gate failures |
| 31 | Resumable workers: persist a worker's pinned model and typed kind so rehydration after a reap/restart restores its identity |
| 32 | Re-armable refine watermarks: convert `refined:{sid}` snooze state from ISO timestamps to the session's max message id |
| 33 | Spaces: named/colored long-lived session groups |
| 34 | Archive, not delete: a session can leave the sidebar with every message intact |
| 35 | Space suggestions: proposals the user accepts or declines, never applied on their own |

---

## Earlier history

For history before 2026-04, see `git log`.

---

## How this file is maintained

This changelog is a curated companion to:

- **`db/database.py:MIGRATIONS`** — every schema migration with a one-line description.
- **git log** — full commit history.

If you've just made a change with user-visible impact, please add an entry here in the same PR. Keep it short.
