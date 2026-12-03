# Incognito sessions — plan

Status: BUILT 2026-11-30 on `inkling-reasoning` (schema v48). User-facing
description and limits: `docs/security.md#incognito-sessions`.

Where the build differs from this plan:

- **Tools.** Only `remember`, `ingest`, `update_memory` and `forget` are
  refused. The tools that leave something behind (scheduled jobs, gates,
  tool servers, packages) run and raise a "kept" notice. See
  `core.incognito.TOOL_POLICY`; a test fails when a tool has no entry.
- **Search index.** Incognito messages are never put in `messages_fts`, so
  there is nothing to remove from it.
- **Freed space.** `secure_delete` is FAST on every connection and ON while
  an incognito session's work runs. The leak test found deleted text in
  free pages without it.
- **Tests.** `tests/test_incognito_2026_11_30.py` (the leak test fills every
  table and folder with a marker, deletes, and reads the raw bytes of every
  file), `tests/test_incognito_egress_2026_11_30.py`,
  `tests/test_incognito_web_client_2026_11_30.py`.

The text below is the plan as written before the build.

## 1. What the feature promises

An incognito session is a chat that leaves nothing behind on this machine
after you delete it.

1. It READS long-term memory. It never WRITES it.
2. Every file it makes lives in one folder. Delete removes the folder.
3. No background process (dream, snooze, distill, refine, grading synthesis,
   search, backups) reads it, during its life or after.
4. Delete removes every row and file that names it. A restart finishes a
   delete that a crash interrupted.
5. The UI says, in plain words, that the session is only as private as the
   place its model runs.
6. When data leaves this machine, the session shows an FYI notice. It does
   not block.
7. The model knows it is in an incognito session and warns before it does
   something that is not private.

What it does NOT promise (the UI must say this):

- Privacy from the model server. A remote provider sees the whole
  conversation. A local model server may keep its own logs or prompt cache.
- Privacy from web sites, search services, and remote tool servers the
  session calls.
- Protection from another process that runs as the same OS user. Another
  session's `bash` can read any file the server can read.
- Forensic erasure. Deleted bytes can stay on the disk until overwritten.

## 2. What the audit found

### 2.1 Sessions have no folder of their own

- Files, uploads, terminal logs, and job output go into one shared workspace
  (`core/tools/paths.py:55`). Only `data/kernels/<sid>/` is per session.
- A sandbox exists: `workspace_override` makes one folder the only file root
  and drops `/tmp` (`paths.py:298-311`). Canary runs use it.
- The override lives in memory only (`sessions/state.py:205-211`). After a
  restart or an idle unload, the next tool call writes to the shared
  workspace.
- Uploads (`api/routers/workspace.py:434`), the Explorer listing
  (`workspace.py:68`), and file serving (`workspace.py:185`) take no session
  id. They always use the shared workspace.
- Tool-output spill files go to the global `data/.tool_output`
  (`core/tools/truncation.py:39`).

### 2.2 Many things write long-term data from a turn

| Writer | Where | Stores |
|---|---|---|
| Memory tools `remember`, `ingest`, `update_memory`, `forget` | `core/tools/builtin/memory_tools.py` | memory files + index |
| Recall hit counters | `core/memory/store.py:1523` | `memory_hits` (a READ that writes) |
| Distill (after the turn) | `core/memory/distill.py:282` | memory entries |
| Grading: post-mortem, lessons, user facts | `core/reflect.py:1981`, `:200`, `:2178` | `post_mortems`, lessons file, profile |
| Lessons ledger (each tool call) | `core/lessons.py:164`, `:360` | `lesson_events`, `capability_facts` |
| Scout signals | `core/agent.py:845`, `core/synthesis.py:322` | `scout_signals` |
| Token usage | `core/llm/stream_ladder.py:309` | `token_usage` (survives delete 30 days) |
| Notifications | `core/notices.py:211` | `notifications` (always saved) |
| Webhook + web push | `core/notify.py:138`, `:164` | leaves the box, with session title |
| Scheduled jobs | `core/extensions/scheduling/__init__.py:179` | `data/cron_jobs.json` |
| Detached jobs | `core/tools/builtin/jobs_tool.py:554` | `jobs` rows + `.jobs/` dirs, never deleted |
| Retention digest | `core/retention.py:39` | session id + title as a memory entry |
| Server logs | `core/logging_setup.py:78` | session ids, titles, paths, commands |
| Backups (every 24 h) | `scripts/backup.py:200` | full copy of the sessions DB |

### 2.3 Background readers

- Shared selectors that most background code uses:
  `search_messages_fts` (`db/models.py:2270`), `get_unreviewed_sessions`
  (`:3916`), `get_unrefined_sessions` (`:3997`),
  `list_space_suggest_candidates` (`:822`), `list_sessions*` (`:61`, `:190`).
- Callers with their own SQL: `snooze._extract_user_insights`
  (`core/snooze.py:825`), `memory/audit._pick_session`
  (`core/memory/audit.py:161`), `session_tools` agent_state
  (`core/extensions/session_tools/__init__.py:126`), `core/metrics.py:89`,
  retention selectors, and `memory_tools._federated_sections`
  (`memory_tools.py:132`), which searches ALL transcripts with no filter.
- Dream reads post-mortems, then reads the transcript of each
  (`core/dream/validate.py:255`). No post-mortem means dream never arrives.
- Messages are indexed in `messages_fts` only. No embedding index holds
  transcripts.

### 2.4 Delete leaves data behind

`db.delete_session` (`db/models.py:992`) removes messages, the search index
rows, the state log, and feedback. It leaves: `token_usage`, `notifications`,
`jobs` rows and folders, `gates`, `session_goals`, `goal_continuations`,
`rlm_runs`, `worker_result_manifests`, `lesson_events`, `snooze_state` keys,
proposals and suggestions that name the session, and every file in the shared
workspace. Nothing cleans up after a crash.

### 2.5 Egress

- The code has no real "is this endpoint local" check. It treats the provider
  named `ollama` as local and all others as remote
  (`core/llm/router.py:173`, `:303`). A local server behind the OpenAI-style
  provider counts as remote. A remote Ollama counts as local.
- A session on a local model still sends its text to other models: scout,
  titles, compaction, and grading use the global background or primary model.
- Failover moves a turn to `fallback_model` with no locality check
  (`core/llm/stream_ladder.py:411`).
- Network tools: `search_web`, `http_get`, `browse_web`, `browser`, every
  remote tool-server call (one choke point: `core/extensions/mcp/manager.py:258`),
  and `bash` / `terminal` / `repl` / `install_package`, which have no network
  sandbox.
- Voice: `remote_whisper` and browser speech send audio off the box.
- Every tool call passes `core/tools/executor.py:499`. Tools carry no
  "network" flag today.

### 2.6 Workers lose the parent's settings

A worker inherits only the space and the goal
(`core/extensions/orchestration/__init__.py:173`). A worker spawned from an
incognito session would be a normal worker and would be distilled.

### 2.7 The browser keeps traces

- `pernix:prompt-history`: one list of 50 prompts shared by all sessions.
- `pernix:draft:<sid>`: never cleared on delete.
- `pernix:sidebar` and `pernix:file-panel`: per-session ids and paths.
- The service worker does not cache API data (`sw.js:115`).

## 3. Design

### 3.1 The marker: one column, not a session type

Add `sessions.incognito_root TEXT` (migration v48). The root session stores
its own id. Each worker and large-input child copies the value from its
parent. NULL means a normal session.

Why a column: workers and children must carry the mark, and they already use
`session_type` for their own kind. One column also gives each child the path
to the shared folder.

Rules:

- `POST /api/sessions` accepts `incognito: true`. It refuses `space_id` with
  it. A space shares a kernel, a folder, and memory routing.
- The mark is set at creation and can never change.
- `AgentSession.incognito_root` mirrors the column. `get_or_create` restores
  it and rebuilds the folder override.
- One context variable, `INCOGNITO`, is set for the whole turn and for every
  task the turn starts. Sinks read it.

### 3.2 Three layers, so one missed spot is not a leak

1. **Sources**: selectors skip marked sessions; hooks skip marked sessions.
2. **Sinks**: the memory store, the notification writer, and the ledgers
   refuse to write while `INCOGNITO` is set. This catches a caller that
   layer 1 missed.
3. **Tripwire test**: a scripted incognito session runs with a unique token
   in its prompt, files, and tool output. After delete, the test scans every
   table, `data/`, and the logs for the token and the session id. Any hit
   fails the build. This is the real guarantee.

### 3.3 Storage

- Root folder: `data/incognito/<root_id>/`, mode 0700, with `ws/` (the
  workspace), `spill/`, `jobs/`, `terminals/`, `rlm/`.
- `workspace_override = <root>/ws` for the root and all children. This reuses
  the canary sandbox, so `/tmp` is not an allowed root.
- Route into the folder: tool-output spill, job dirs, terminal logs,
  large-input run dirs, the worker summary file.
- Kernel state stays in `data/kernels/<sid>/`; delete already purges it.
- `GET /api/workspace`, `POST /api/upload`, and file serving take
  `session_id` and root on the session folder when the session is marked.
- For all OTHER sessions, the path tools refuse any path under
  `data/incognito/`.

### 3.4 Write gates

| Gate | Change |
|---|---|
| Tool policy | New `ToolDef.incognito` = `allow` / `deny` / `egress`. Every builtin tool must be classified; a test fails on an unclassified one. `deny`: `remember`, `ingest`, `update_memory`, `forget`, `schedule_job`, `mcp_add_server`, skill and directive edits, goal tools. Remote tool servers default to `egress`. Enforced in `executor.py:556`. |
| Memory store | `MemoryStore` write methods raise while `INCOGNITO` is set. `search` forces `_track_hits=False`. |
| Hooks | `_maybe_distill`, debrief lessons, user observations, `_write_post_mortem` return early. The in-turn check still runs; it saves nothing. |
| Ledgers | `lessons.record_outcome`, `_log_event`, `_record_followup_outcome` return early. |
| Notifications | `notices._notify` drops every notice for a marked session. `core/notify.py` sends no webhook and no push. |
| Token usage | Recorded (the UI shows context size), deleted with the session. |
| Logs | A log filter drops records below ERROR while `INCOGNITO` is set. ERROR keeps the logger name and exception type; the message is replaced. |
| Retention | `_digest_pruned` skips marked sessions. Auto-archive skips them. |

### 3.5 Reader exclusion

- One SQL fragment, `SQL_NOT_INCOGNITO`, added to: `search_messages_fts`,
  `get_unreviewed_sessions`, `get_unrefined_sessions`,
  `list_space_suggest_candidates`, and `list_sessions*` when the caller is
  not the sidebar.
- Patch the own-SQL callers in 2.3. Route `_federated_sections` through
  `search_messages_fts`.
- Agent tools `list_recent_sessions`, `read_session_summary`, and
  `internal_recall` never return a marked session to another session.
- Snooze does not count incognito activity (`SNOOZE_TRANSPARENT`).
- Backups: after `VACUUM INTO`, open the staged copy, delete marked sessions
  with the purge in 3.6, then `VACUUM` it before publish.

### 3.6 Delete

One function, `purge_incognito(root_id)`:

1. Set `sessions.purging_at` on the root (same migration).
2. Cancel turns; kill jobs, terminals, browser pages, kernels.
3. Remove `data/incognito/<root_id>/` and the kernel dirs.
4. In one transaction: for EVERY table that has a `session_id` column (found
   with `PRAGMA table_info`, so a new table is covered with no code change),
   delete the rows of the root and its children. Then the named extras:
   `snooze_state` keys, `session_messages`, `messages_fts`.
5. Checkpoint the write-ahead log.

Also:

- `PRAGMA secure_delete=ON`, so deleted rows are zeroed in the DB file.
- Startup sweep: finish any purge with `purging_at` set; remove any folder in
  `data/incognito/` that has no session row.
- No archive and no pin for a marked session. It lives until the user
  deletes it.

### 3.7 Egress notices

- New `core/egress.py`: `locality(url)` returns `this-machine`,
  `private-network`, or `internet`. It reuses the address checks in
  `core/extensions/web/__init__.py:708` and `:839`.
- `GET /api/sessions/{id}/privacy` returns the locality of each endpoint the
  session can reach: chat model, background model, fallback model,
  embeddings, voice engine, and each remote tool server.
- New session event `incognito.egress` `{kind, target, locality}`. It is also
  saved as a `notice` row in the session's own transcript (the compiler
  already keeps `notice` rows out of the model's context, and delete removes
  them). It never goes through the notification table.
- One notice per kind and host per session.
- Sources:
  - model call to an endpoint that is not `this-machine` (chat, background,
    fallback, `call_model`, worker model)
  - failover (always, with the new model's locality)
  - embeddings endpoint that is not local
  - `search_web`, `http_get`, `browse_web`, `browser`
  - a remote tool-server call (host locality); a local-process tool server
    reads "may reach the network"
  - `bash` / `terminal` / `repl`: a pattern check for network programs
    (`curl`, `wget`, `git`, `ssh`, `pip`, `npm`, and so on) and for absolute
    paths outside the session folder. This is a best guess, and the notice
    says so.
  - `install_package`
- The harness does not switch models. It reports.

### 3.8 The model knows

- `_build_incognito_block(session_id)` in the fixed prefix, after the space
  block (`core/context/compiler.py:1195`). It is constant for the session, so
  the prompt cache holds.
- The block says: this is an incognito session; memory is read-only; these
  tools refuse; all files go in `<folder>`; before a network action or a
  write outside the folder, tell the user it is not private; if the user asks
  you to remember something, say you cannot here.
- A denied tool returns one fixed line: "Not available in an incognito
  session — nothing from this session is kept."

### 3.9 UI

- **Start**: an icon button beside `+ new`, a palette verb "New incognito
  session", and `/incognito`.
- **First screen**: a card that lists what is private and what is not, with
  the live endpoint list from `/privacy`. Example line: "Chat model: on your
  network. Fallback model: internet."
- **Always visible**: a bar above the composer (the archived bar is the
  model, `app.js:822`), a header chip beside the space chip, and a sidebar
  dot and icon with a new `--incognito` colour in all three theme blocks.
- **Notices**: `incognito.egress` renders as a system line. The header chip
  counts them.
- **Browser storage**: skip prompt history and drafts; do not save the
  Explorer path or `lastVisited` for a marked session; clear leftovers on
  delete.
- **Explorer and uploads**: send `session_id`.
- **Voice**: the mic button shows the engine's locality before first use.
- **Delete dialog**: "Deletes the transcript and every file. This cannot be
  undone."
- Add `incognito.egress` to `EVENT_TYPES` in `static/js/sse.js` and one
  literal `"type": "incognito.egress"` in Python
  (`tests/test_sse_event_sync.py`).
- Re-record the UI gate baseline only if the sidebar header geometry moves.

## 4. Build order

Each phase ends with `check.sh` green.

1. **Marker**: migration v48, create API, session field, rehydrate,
   inheritance for workers and children, context variable, no-space rule.
2. **Tripwire test**, written to fail first. Every later phase turns part of
   it green.
3. **Storage**: folder, override on load, spill/jobs/terminals/runs routing,
   session-scoped Explorer, upload, and file serving, path refusal for other
   sessions.
4. **Write gates**: tool policy field and classification, memory store,
   hooks, ledgers, notifications, push, logs, retention.
5. **Reader exclusion**: selectors, own-SQL callers, agent tools, backups.
6. **Delete**: `purge_incognito`, `secure_delete`, startup sweep.
7. **Egress**: `core/egress.py`, `/privacy`, notices at each source.
8. **Prompt block** and refusal text.
9. **UI**, then the UI gate.
10. **Docs**: `docs/security.md`, a guide page, changelog.

## 5. Decisions for the owner

| # | Question | Recommendation |
|---|---|---|
| A | Folder inside the shared workspace, or beside it? | Beside it (`data/incognito/`). Inside, another session's search or the Explorer would list it. |
| B | Failover or a background model would send data to a less private endpoint. Warn or block? | Warn only, as asked. Add a strict switch later if wanted. |
| C | Logs for an incognito turn. | Drop below ERROR; keep ERROR with no message text. |
| D | Backups. | Scrub marked sessions from each snapshot. |
| E | `bash` can write and connect anywhere. | Warn by pattern now. A real sandbox is a separate project. |
| F | Lifetime. | Until the user deletes it. No archive, no auto-archive. |
| G | The in-turn quality check. | Keep it running; save none of its output. |

## 6. Known limits to document

- Same OS user: another session's shell can read the folder.
- The model server (local or remote) may log or cache prompts.
- SSD and filesystem journals can keep deleted bytes.
- The `bash` egress notice is a pattern match. It can miss.
- A backup taken before this feature ships is not scrubbed.
