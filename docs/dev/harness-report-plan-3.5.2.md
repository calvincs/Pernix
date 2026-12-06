# Harness report fixes — plan for 3.5.2

Source: an outside report on three long multimedia sessions
(2def13e245bd, f6c29d2a71b4, 2ca260466bdb; qwen4-35b-a3b, self-hosted
openai-compatible server), checked against the code and the stored rows,
then re-checked by an independent reviewer. Branch: `next-3.5.2` (base
4b91de0).

## Confirmed problems

| Id | Problem | Evidence |
|---|---|---|
| P1 | Reasoning echo covers the whole turn. A long tool-driven run is one turn (view_image rows are `injected`, so they do not move the floor), so every round re-sends all earlier reasoning. | Run 1 of 2def13e245bd: 244,644 chars reasoning vs 117,497 content + 58,631 tool_calls; one row 71,471 chars; prompt tokens 33,466 → 56,049 after that row. ≈60k of the 135,370 peak. |
| P2 | View pruning starts late (0.5 × budget × 4 chars ≈ 354k chars) and stubs only `role == "tool"` rows. Old `file_write` / `file_edit` bodies in assistant tool_calls and big skill resource reads stay whole. | Pruning fired 3 times, after the peak. |
| P3 | A follow-up turn starts with every step of the finished run. The run boundary already drops the old reasoning, so the cache is cold there anyway (14,784 of 71,514 cached). | Follow-ups started at 71,514 / 74,260 tokens. |
| P4 | `job_start` exists, but nothing tells the agent when a job ends, and the tool text frames it as "heavy compute" only. Agents block in `bash` for 3–5 min media jobs. | Model time 12–26 % of wall time; no job_* calls in the three sessions. |
| P5 | `reasoning_effort` "high" on every round, including routine "read result, call next tool" rounds. High effort also makes P1 worse (the 71k block). | 137 s round at 33k tokens. |
| P6 | The browser cannot open the harness's own `/workspace/` pages: the proxy allows only plain-http there, and the server listens only on TLS. | `ERR_INVALID_HTTP_RESPONSE`, then the own-server refusal; every session fell back to Playwright in bash. |
| P7 | Forced follow-up fires after `goal_complete`, and `_COURTESY_CLOSER_RE` misses "just tell me which part…". | 2def13e245bd rows 119720–119724; log "forced follow-up 1/1 … outcome=re_idled". |
| P8 | `view_image` takes one path; two pictures per prompt; each new picture batch turns the previous pictures back into text mid-prompt and breaks the prefix cache. | Five rounds to check five clip strips; round 29 cached 120,384 → 107,712. |
| P9 | `read_skill_resource` rejects `path`. The error already names `resource_path`; an alias saves the round. | Three failures via `use_tool` with `path`. |
| P10 | Scout recommended no skill for a media-heavy brief classed as `coding`. | Brief 1. |
| P11 | Stray detached processes (e.g. a `http.server` started with `setsid`) outlive the run with no notice. | Session 2. |

## Work units (parallel; separate worktrees; one owner per file)

Revised after plan review (2026-12-05). Settings anchors in `config.py`:
W1 after `view_prune_pressure` (line ~269), W2 after
`reasoning_effort_background` (~220), W3 after `jobs_enabled` (~363).

### W1 — context
Owns `core/context/compiler.py`, `core/context/compaction.py`,
`core/tools/builtin/core_tools.py` (file_write guard only),
`core/tools/builtin/file_edit.py` (guard only), and the echo tests
`tests/test_thinking_echo_cache_stability_2026_12_06.py`,
`tests/test_reasoning_echo_2026_11_21.py`.
1. **P1 — echo window.** Setting `thinking_echo_keep_rows` (default 12;
   0 = no limit). Inside the echo scope, echo reasoning only on the newest
   rows that carry it, with the cut moving in steps of N (so 12–24 rows
   echo; one deep cache miss per 12 rounds). Also a char cap
   `thinking_echo_max_chars` (default 120,000): when the windowed reasoning
   is over it, move the cut forward by further whole steps until under.
   Determinism: the cut must depend only on stored rows, never on the
   pressure/prune state. Existing echo tests set `thinking_echo_keep_rows=0`
   in their fixtures so they keep testing the old shape; add new tests.
2. **P2 — pruning that sees all the text.**
   - The pressure sum and `removed` count tool-call argument chars. The
     stub set and step target are computed from content + tool-call chars
     only, never from echoed reasoning (no saw-tooth un-stubbing).
   - Default `view_prune_pressure` 0.5 → 0.4.
   - Generic argument stubs: in assistant `tool_calls` older than
     `view_prune_keep_recent`, any string argument over
     `view_prune_min_chars` (any tool, incl. `bash` heredocs and calls
     wrapped in `use_tool`) becomes its first ~200 chars + an unmistakable
     marker `⟦pernix-pruned: N chars; the file on disk / the command's
     output is the record⟧`. Arguments stay valid JSON, same keys.
   - Write guard: `file_write` and `file_edit` refuse content containing
     the `⟦pernix-pruned` marker, with an error telling the agent to
     re-read the file.
3. **P3 — prior-turn prune.** Turn boundaries come from non-injected user
   rows only (same rule as `reasoning_echo_floor`). Rows before the live
   turn's root get stubbed regardless of pressure, EXCEPT the newest
   `view_prune_keep_recent` rows overall (so a goal continuation keeps its
   recent results), user rows, pinned and kept-id rows, and each finished
   turn's last assistant reply. Applied before the pressure sum. Setting
   `view_prune_prior_turns` (default true).
4. Tests: cache stability across consecutive compiles (same rows → same
   output; one new row → prefix unchanged except at step boundaries),
   pairing intact, guard. Run the full suite, not only touched files.

### W2 — agent loop
Owns `core/agent.py`, `core/llm/reasoning.py`, `tests/test_forced_followup.py`.
1. **P7.** Per-turn flag: set when a `goal_complete` call (direct or inside
   `use_tool`) returns a result starting "Goal #". While set, no forced
   follow-up. Widen `_COURTESY_CLOSER_RE` with "just tell me", "tell me
   (which|what)", "if (anything|something) (needs|should)". Note: the
   report's "two continuations" = one forced follow-up + the ordinary round
   after the tool result; no second source.
2. **P5 — one-way effort step-down.** Setting `reasoning_effort_tool_rounds`
   (default "" = off). When set, round 1 of a turn uses the normal effort;
   every later round of that turn uses the tool-round effort; never switch
   back within the turn (the template puts effort at the prompt start, so
   each switch re-reads the whole prompt). Implement as a context variable
   inside `effort_for` (`reasoning.py:124`) that ranks below an explicit
   per-session effort. The cap retry (`agent.py:2186-2217`) restores the
   round's effort, not the session's. Log effort in both `agent.round`
   lines (`agent.py:2532`, `2665`).
3. **P4 notice.** At each round start, call W3's
   `take_finished_unnotified(session_id)` (refreshes the session's running
   jobs, returns finished ones not yet notified and marks them) and, for
   any, add ONE non-ephemeral system row via `db.add_message` (pattern of
   `agent.py:2462`): `[job <id> <name> finished: exit <code> after
   <elapsed>; last lines: …; job_tail for more]`. W2 codes against the
   agreed signature; until W3 merges, guard the import.

### W3 — tools
Owns `core/tools/builtin/jobs_tool.py`, `view_image.py`, `skill_tools.py`,
`lookup_tools.py`.
1. **P4 tool half.**
   - Marker: a `notified` file in the job folder (beside `exit_code`); no
     migration. Helper `take_finished_unnotified(session_id) -> list[dict]`
     (refresh + select final-state jobs without the file + write the file).
     `job_status`/`job_tail` showing a final state also write the file.
   - `job_status(job_id, wait_s=0)`: 0–600 s, returns at job end; polls
     session cancel and pending user messages and returns early on either.
     Raise its registration timeout to cover `wait_s` (see `executor.py:192`).
   - Reword `job_start`: for anything that may take over about a minute
     (renders, media jobs, builds, downloads); keep working, you get a
     notice when it ends.
2. **P8.** `view_image(path=…, paths=[…])`, up to 6. Up to
   `image_max_per_prompt` as pictures; past that, one labelled contact
   sheet (Pillow) written under `data/.tool_output/` via the existing
   path helper (incognito-safe). Same shared injected note per round. Keep
   the single-path wording ("picture 1 of at most 2") — a regression test
   pins it. This reduces, not removes, cache breaks from pictures.
3. **P9.** `read_skill_resource` accepts `path` as an alias. `use_tool`
   (`lookup_tools.py:84`) unwraps a nested JSON-string `arguments`.

### W4 — web
Owns `core/extensions/web/__init__.py`, `egress_proxy.py`,
`browser_session.py`, `tests/test_own_workspace_wording_2026_12_06.py`.
1. **P6.** Root cause has two parts: TLS-only listener, and
   `/workspace/x.html` redirects to `/wsview/<grant>/…`
   (`api/routers/workspace.py:329-334`), which the web extension refuses.
   Fix: `context.route` on the harness's own origins (any loopback name,
   http or https, its port) for `/workspace/…` and `/wsview/…`, fulfilled
   from disk: resolve against the session's workspace root with the
   `file_read` path checks; send the same headers the server sends
   (`WORKSPACE_SANDBOX_CSP`, COEP — `workspace.py:226, 308-309`) and a
   content type; cap body size (e.g. 64 MB; larger → 413-style refusal);
   support range requests only if cheap, else full body. All other
   own-server paths stay refused. Same in `browser_session.py`. Update the
   refusal text to name the URL form that works, and its pinned test.

### W5 — scout
Owns `core/scout/runner.py`, `core/scout/report.py`.
1. **P10.** After validation (`runner.py:~2290`, covering both parse paths
   749/2199): when `recommended_skills` is empty, query
   `SkillIndex.search` (`core/skills/registry.py:156`) with the brief; if
   the top enabled skill clears a score threshold and a margin over the
   next, add it as a POINTER only (named in the report, not auto-loaded),
   tagged source "keyword".

### P11 — stray processes
Deferred: detached `bash` processes cannot be attributed safely; the
reworded, tracked `job_start` is the mitigation. In release notes.

## Rules for every unit
- Base check first: worktree HEAD must equal the given base commit; stop if not.
- One commit per problem id, `fix(<area>): …`, with the three co-author
  trailers (Claude, Codex, Pernix). No personal details, hostnames,
  domains or live-session quotes in code, tests or messages; session ids
  are fine. Never `--no-verify`.
- Tests with every change. Run the full test suite for your worktree
  (`TMPDIR` on the home filesystem) before the last commit.
- Do not edit files another unit owns.

## Merge, deploy, validate
1. Merge W1–W5 into `next-3.5.2` (resolve `config.py` blocks). Remove worktrees. Run `./check.sh`.
2. Push `next-3.5.2`. Box: backup `data/`; confirm no session is processing; `git fetch && git checkout next-3.5.2 && git pull --ff-only`; `docker compose up -d --build pernix`; check health, `--dangerous` args, tracebacks, grep new lines in the container.
3. Box settings: set `reasoning_effort_tool_rounds` to "medium" for the trial (P5 is off by default in code).
4. Lite live tests (short, cheap):
   - T1 echo window + pruning: a ~15-round tool task (write a page, rewrite it 3×, read a skill resource) — check logs for echo cut and pruning stubs, and that `agent.round` prompt tokens stay flat-ish; compare with the old curve.
   - T2 goal: a task that ends with `goal_complete` and a closing offer — no forced follow-up.
   - T3 jobs: `job_start` a 90 s sleep+echo, keep working — the finish notice arrives; `job_status wait_s` returns at exit.
   - T4 view_image with 4 paths → one contact sheet, one round.
   - T5 browse_web on a workspace page with a sub-resource → loads; `/api/health` via the browser → refused.
   - T6 `read_skill_resource` with `path` → works.
   - T7 scout on a short media-style brief → skill recommended.
   - T8 effort override visible in the round log.
