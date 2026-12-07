# Dream — Idle-Time Introspection

> **Notifications.** Every "notification" this page mentions goes through `core/notices.py` and lands in the tier its category is registered under — most self-maintenance receipts are *log* tier (the bell's Activity tab, never a badge); only things that need you interrupt. See [guides/notifications.md](../guides/notifications.md) for the full list.

The Dream subsystem (`core/dream/`) gives Pernix an idle-time faculty that
looks for memory entries that contradict each other or have gone stale, and
then **tries to falsify** each finding against the live entries. Nothing a
dream produces influences live behavior until a structured judge confirms it,
and the only live effect of a confirmed finding is that the losing entry is
**archived** (restorable) — see [Archiving the loser](#archiving-the-loser).

Off by default. Enable in Settings → Autonomy & idle work → Dream
(Introspection); all settings apply hot. Runs as the final activity of the
[Snooze ladder](reflect-and-snooze.md), so it only ever spends idle time.

## Hypothesis kinds

- **contradiction** — two memory entries make incompatible claims. Must cite
  at least two memory refs (`M#`); anything else is dropped at parse.
- **memory_stale** — a memory entry is overtaken by newer operational
  evidence (a skill change). Must cite a memory ref.

Retired kinds stay valid for historical rows only and are dropped at parse:
`tool_pattern` (rested on Candor), `lesson_ineffective` (validated by scout
replay, removed), `open_question` (never validated; piled up in `pending`).
A pending row of a retired kind expires on sight with no LLM call.

## What a dream step does

One step per snooze cycle, either a validation or a generation, then
promotion:

1. **Observe** — memory *seeds*: entries added or changed (stamp =
   max(epoch, updated)) since `snooze_state[dream_seed_cursor]`, plus a few
   older entries per step from a backfill cursor that walks the whole corpus
   once. Each seed brings its top 5 recall neighbours from **any** file
   (`store.search(..., _track_hits=False)`), so cross-file conflicts are
   reachable. Dream-authored entries (`source` starting with `dream`) are
   excluded. Evidence is memory only; post-mortems are not read. A pack with no
   memory items makes **no LLM call** — an unchanged corpus with a finished
   backfill costs nothing.
2. **Hypothesize** — one background-model call for at most
   `dream_hypotheses_per_cycle` hypotheses, each citing pack refs. Refs are
   pinned by content hash. A candidate whose **evidence key** (the sorted set
   of cited `file@epoch#hash`) is already recorded under any status,
   refuted included, is dropped (column `dream_hypotheses.evidence_key`,
   migration v49), so the same evidence is never judged twice and a refuted
   idea stays dead until one of its entries changes.

   A second mint path: when a skill's content hash changes, Snooze queues
   `memory_stale` rows for memory entries that mention the skill
   (`origin=skill_change_sweep`).
3. **Validate** (oldest pending first) — the cited entries are re-resolved
   and hash-checked (moved or rewritten evidence expires the row), then one
   **structured judge** call returns
   `{relation, quote_a, quote_b, loser, winner, basis}` with `relation` one
   of `incompatible | same_claim | conditional_vs_fact | different_scope |
   snapshot`. Mechanical checks follow: both quotes must be verbatim
   (whitespace-normalized) substrings of the loser and winner, loser and
   winner must be distinct cited items, the loser must be a memory entry,
   and `basis` must be `newer | tool_verified | user_stated`. Only
   `incompatible` passing every check validates; everything else refutes.
   Restatements and "fallback rule vs working feature" pairs refute by
   construction.

Memory entries distilled from web content carry `@origin: external`
provenance, and dreaming discounts them as evidence.

## The journal

Each day of dreaming narrates itself into a **Dream journal session** — a
day-keyed session that appears in the sidebar under its own "Dream" category
(purple dot, titles like "Dream Jul 31"). It records signal — hypotheses
verdicts and applied archives — not every hypothesis or heartbeat step. Journal sessions
are read-only in chat ("Pernix writes it while dreaming"), excluded from
search and distillation, and pruned after `dream_journal_retention_days`.

## Archiving the loser

Promotion (`core/dream/promote.py` → `apply_memory_correction()` in
`core/memory/ingest.py`) archives the judge's loser with
`core/memory/sweeps.archive_entries` — the `<!-- @archived: true -->` tag in
the markdown plus removal from the search index and vectors. It is skipped
if the loser's content no longer matches the hash the judge saw
(`reported:evidence-moved`). No note is written when the winner is a memory
entry; when the winner is a skill change (or, on older rows, a post-mortem), a short
`source="dream_fix"` note names the archived `file@epoch`.

**`user.*` files are never archived** (`reported:user-file`): the finding is
listed in the daily notice for a person to review.

Every archive is narrated in the journal and recorded in a day ledger. The
next day's first dream step sends one `dream.corrections_applied` notice
listing every archived `file@epoch`, the user-file findings, one metrics
line (validated / refuted / archived), and the restore command:

    python scripts/memory_restore.py <file>@<epoch>

## Secret sweep

Credential-shaped text (keyword assignments with machine-made values,
`user:pass@` URLs, bearer tokens, private-key blocks, common API-key
prefixes — `core/memory/secrets.py`) is masked at the memory write
chokepoint (`sanitize_entry_content`). Once a day the dream also masks
existing memory files in place and rebuilds their index rows; workspace
files and the sessions database are scanned incrementally and **reported
only** (paths / session ids, never values) in a `dream.secrets_found` notice.

## What it deliberately doesn't do

- **No prompt or scout influence**, no self-modification of skills,
  prompts or code.
- **Write-permission rule.** The dream writes its own tables, `dream_*`
  snooze keys and `dream`/`dream_fix` memory entries. Entries it did not
  author it may **archive** (restorable), never rewrite or delete, and never
  in `user.*` files. The secret sweep's masking of memory files is the one
  in-place rewrite, and it touches only detected secret values.
- **Kill switch is total.** `dream_enabled = false` removes the activity from
  the cycle entirely.

The weekly report (`workspace/dreams/`) and the RLM deep probe were removed
in the overhaul; the cross-file reach they offered now comes from recall
neighbours.

## Cleanup after the overhaul (owner-run)

`scripts/dream_fix_audit.py --overhaul` (dry run by default; `--apply --yes`
to act) archives leftover `open_question` rows, deletes the corrective notes
of known-wrong hypotheses, and re-queues the other note-writing hypotheses
for the structured judge.

## Settings

See [configuration.md](../configuration.md#dream-introspection-add-on).
