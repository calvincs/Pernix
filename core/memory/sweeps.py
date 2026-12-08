"""Pernix — Memory-store maintenance sweeps.

The memory-store surgery that used to live inside ``core/snooze.py``: dedup,
cross-file consolidation, entry re-routing, tag enrichment, FTS5 index
reconciliation, file splitting, and staleness pruning. Snooze owns *when*
these run (the idle gate and the activity ladder); this module owns *what*
they do.

Every entry point is a plain async function taking the collaborators it needs
explicitly — the store, the ``db`` module, a ``is_cancelled()`` poll, and its
budgets — so each sweep is callable and testable without a SnoozeRunner.
Returns are stat deltas the caller folds into its own counters.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Callable

from config import settings
from core.memory.routing import space_bucket
from core.pools import run_background

logger = logging.getLogger("pernix.memory.sweeps")


# ---------------------------------------------------------------------------
# Archive / index helpers
# ---------------------------------------------------------------------------


def archive_entries(store, file_name: str, epochs: set[int]) -> None:
    """Archive entries in markdown AND drop them from the FTS index.

    These two halves were always invoked back-to-back but as separate
    synchronous calls from async code. That ran them on the event loop
    (blocking every session's SSE) and left a window between them: a cancel or
    crash landing in the middle archived the markdown while the index still
    served the entry, so recall returned rows whose bodies were tagged
    archived. Snooze is the only writer that splits an entry across both
    stores, so it is the only place that drift originates.

    Callers dispatch this via asyncio.to_thread. to_thread cannot be
    cancelled, so once started both halves run to completion — the pairing is
    atomic with respect to cancellation, which is what closes the window
    rather than merely narrowing it.
    """
    _archive_entries_in_file(store, file_name, epochs)
    _remove_from_index(store, file_name, epochs)


def unarchive_entries(store, file_name: str, epochs: set[int]) -> list[int]:
    """Undo archive_entries for these epochs: drop the per-entry archived tag
    and rebuild the file's index rows. Returns the epochs restored.

    The restore path for entries dream archived as the losing side of a
    validated contradiction (scripts/memory_restore.py). Embeddings for the
    restored entries are rebuilt by the regular embedding sweep.
    """
    restored: list[int] = []

    def _untag(content: str) -> str:
        for epoch in epochs:
            pattern = f"<!-- @epoch: {epoch} -->"
            new = re.sub(re.escape(pattern) + r"(?:\n<!-- @archived: true -->)+", lambda _m: pattern, content)
            if new != content:
                restored.append(epoch)
                content = new
        return content

    if store.rewrite_file(file_name, _untag):
        store._reindex_commit(file_name, store.read_file(file_name) or "")
    return restored


def _archive_entries_in_file(store, file_name: str, epochs: set[int]) -> None:
    """Add <!-- @archived: true --> tag to entries in markdown file.

    Prefer archive_entries() — calling this without the index removal leaves
    markdown and FTS disagreeing.

    Goes through store.rewrite_file rather than reaching into store._dir /
    store._lock: the sweeps' private-state copy of read-modify-write is what
    duplicated the flock-after-truncate race into this module.
    """

    def _tag_archived(content: str) -> str:
        for epoch in epochs:
            # Find the epoch comment and add archived tag after it — once. The
            # unconditional replace stacked a fresh tag on every pass over an
            # already-archived entry: user.profile.md reached 777,100 archived
            # tags over 67,898 entries (45 MB) on the box by 2026-11-05.
            pattern = f"<!-- @epoch: {epoch} -->"
            tagged = f"{pattern}\n<!-- @archived: true -->"
            if pattern in content:
                content = re.sub(re.escape(pattern) + r"(?:\n<!-- @archived: true -->)*", lambda _m: tagged, content)
        return content

    store.rewrite_file(file_name, _tag_archived)


def _remove_from_index(store, file_name: str, epochs: set[int]) -> None:
    """Remove archived entries from FTS5 index and clean up associated hit records."""
    conn = store._connect()
    try:
        for epoch in epochs:
            conn.execute(
                "DELETE FROM memory_fts WHERE file_name = ? AND epoch = ?",
                (file_name, str(epoch)),
            )
            # Also remove any hit-count records for this entry so memory_hits
            # doesn't accumulate orphan rows for epochs no longer in FTS5.
            conn.execute(
                "DELETE FROM memory_hits WHERE file_name = ? AND epoch = ?",
                (file_name, str(epoch)),
            )
            # And its embedding: orphan vectors were 12k of 25.5k rows (105 MB
            # of a 166 MB index) on the box by 2026-11-06 — every archive and
            # move left one, and only a full reindex pruned them.
            conn.execute(
                "DELETE FROM vectors WHERE file_name = ? AND epoch = ?",
                (file_name, str(epoch)),
            )
        # Recount from FTS5 as the authoritative source
        remaining = conn.execute(
            "SELECT COUNT(*) as cnt FROM memory_fts WHERE file_name = ?",
            (file_name,),
        ).fetchone()
        if remaining:
            conn.execute(
                "UPDATE memory_files SET entry_count = ?, updated_at = ? WHERE name = ?",
                (remaining["cnt"], int(time.time()), file_name),
            )
        conn.commit()
    finally:
        conn.close()


def _move_history(store, entries) -> dict:
    """Move-ledger history for these entries' bodies (empty on any failure)."""
    from core.memory import moves

    if not entries:
        return {}
    try:
        conn = store._connect()
        try:
            return moves.load_history(conn, [moves.body_key(e.content) for e in entries])
        finally:
            conn.close()
    except Exception as e:  # a missing table on an old index must not stop a sweep
        logger.debug("move ledger unavailable: %s", e)
        return {}


def _ledger_refuses(history: dict, entry, src: str, dst: str) -> str:
    """The ledger's refusal for moving `entry` src → dst ("" = allowed)."""
    from core.memory import moves

    return moves.refusal(history.get(moves.body_key(entry.content)), src, dst, entry_type=entry.entry_type)


def _ledger_frozen(history: dict, entry) -> bool:
    """True when the ledger refuses every sweep move of this body right now
    (cooldown or breaker) — whatever the destination."""
    from core.memory import moves

    h = history.get(moves.body_key(entry.content))
    if h is None:
        return False
    return moves.refusal(h, "\x00src", "\x00dst") in ("cooldown", "breaker")


def _cluster_frozen(store, cluster: list[str]) -> str:
    """Why the move ledger rules out merging this cluster ("" = it may merge).

    Checked before planning, so a merge never gets half-way and then meets
    refusals: a cluster is skipped when any live entry in it moved within the
    cooldown, hit the breaker, or last moved between two of its own files
    (merging would reverse that move — the split<->consolidate loop that
    moved one body 144 times in a month).
    """
    from core.memory import moves
    from core.memory.format import parse_entries_from_markdown

    names = set(cluster)
    entries = []
    for name in cluster:
        md = store.read_file(name)
        if md:
            entries.extend(parse_entries_from_markdown(name, md))
    history = _move_history(store, entries)
    for e in entries:
        h = history.get(moves.body_key(e.content))
        if h is None:
            continue
        if _ledger_frozen(history, e):
            return "recent move"
        if h.last_src in names and h.last_dst in names:
            return "would reverse a move"
    return ""


async def _relocate(store, src: str, dst: str, epochs: list[int], reason: str) -> dict:
    """store.relocate_entries on a worker thread (uncancellable once started)."""
    return await asyncio.to_thread(store.relocate_entries, src, dst, epochs, reason=reason)


def _strip_fence(text: str) -> str:
    """Drop a leading ``` fence line (and a trailing one) from an LLM reply."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:])
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
    return text


# ---------------------------------------------------------------------------
# Activity 3: deduplication sweep (no LLM)
# ---------------------------------------------------------------------------


async def dedup_sweep(store, db, is_cancelled: Callable[[], bool], *, interval_days: int) -> int:
    """Scan one memory file for near-duplicate entries. Returns entries archived."""
    from core.memory.format import parse_entries_from_markdown

    if not store:
        return 0

    # Find a file due for dedup
    interval_seconds = interval_days * 86400
    files = await asyncio.to_thread(store.list_files)

    target_file = None
    for f in files:
        if f.entry_count < 5:
            continue
        key = f"dedup_{f.name}"
        last_sweep = db.get_snooze_state(key)
        if last_sweep:
            try:
                last_dt = datetime.fromisoformat(last_sweep)
                if (datetime.now(timezone.utc) - last_dt).total_seconds() < interval_seconds:
                    continue
            except ValueError:
                pass
        target_file = f
        break

    if not target_file:
        return 0

    if is_cancelled():
        return 0

    logger.info("Snooze: dedup sweep on %s (%d entries)", target_file.name, target_file.entry_count)

    # Parse entries from markdown
    md_content = await asyncio.to_thread(store.read_file, target_file.name)
    if not md_content:
        return 0

    entries = parse_entries_from_markdown(target_file.name, md_content)
    if len(entries) < 2:
        db.set_snooze_state(f"dedup_{target_file.name}", datetime.now(timezone.utc).isoformat())
        return 0

    archived_epochs = await run_background(_pairwise_dedup, entries, is_cancelled)

    deduped = 0
    if archived_epochs:
        # Markdown archive-tag + FTS removal as one uncancellable unit.
        await asyncio.to_thread(archive_entries, store, target_file.name, archived_epochs)
        deduped = len(archived_epochs)
        logger.info("Snooze: archived %d duplicates in %s", deduped, target_file.name)

    db.set_snooze_state(f"dedup_{target_file.name}", datetime.now(timezone.utc).isoformat())
    return deduped


def _pairwise_dedup(entries: list, is_cancelled: Callable[[], bool]) -> set[int]:
    """Pairwise similarity check; returns the epochs to archive.

    Runs off-loop (asyncio.to_thread) so the event loop stays responsive even
    on large files, and uses SequenceMatcher's O(1) real_quick_ratio() and
    O(N+M) quick_ratio() as upper-bound prescreens — pairs that can't reach
    0.82 are skipped without ever computing the full O(N·M) ratio.
    """
    from core.memory.dedup import loses_no_unique_token

    archived: set[int] = set()
    for i in range(len(entries)):
        if is_cancelled():
            break
        if entries[i].epoch in archived:
            continue
        for j in range(i + 1, len(entries)):
            if is_cancelled():
                return archived
            if entries[j].epoch in archived:
                continue
            sm = SequenceMatcher(None, entries[i].content, entries[j].content)
            if sm.real_quick_ratio() < 0.82 or sm.quick_ratio() < 0.82:
                continue
            sim = sm.ratio()
            if sim > 0.82:
                to_archive = entries[j] if len(entries[j].content) <= len(entries[i].content) else entries[i]
                to_keep = entries[i] if to_archive is entries[j] else entries[j]
                # Ratio alone is not enough — see loses_no_unique_token, the
                # shared guard every entry-destroying operation must clear.
                if not loses_no_unique_token(to_archive.content, to_keep.content):
                    continue
                archived.add(to_archive.epoch)
                logger.debug("Snooze: archiving duplicate (epoch=%d, sim=%.2f)", to_archive.epoch, sim)
    return archived


# ---------------------------------------------------------------------------
# Activity 3b: cross-file consolidation
# ---------------------------------------------------------------------------

# A cluster the provider refused for length is quarantined this long. The
# prompt budget should make that unreachable; the marker is the backstop for
# the case it does not (a provider whose real window is below what the
# registry reports), because without it ONE bad cluster blocks every
# consolidation forever — the sweep always picks clusters[0].
CONSOLIDATION_SKIP_DAYS = 7
# Clusters tried in one cycle. Still one MERGE per cycle; this only lets the
# sweep step past a cluster the provider just refused instead of ending the
# cycle having done nothing.
_MAX_CLUSTER_ATTEMPTS = 3
# High-confidence reroutes (no LLM) per snooze cycle.
REROUTE_HIGH_CAP = 50
# Files the compaction rung handles per snooze cycle.
COMPACT_FILES_PER_CYCLE = 25
# Health notice when live user-profile entries pass this count.
PROFILE_ALERT_ENTRIES = 2500


def _cluster_key(cluster: list[str]) -> str:
    """Stable short key for a cluster, order-independent."""
    return hashlib.sha1("|".join(sorted(cluster)).encode("utf-8")).hexdigest()[:12]


def _consolidation_skipped(db, cluster: list[str]) -> bool:
    """True while this cluster's skip marker is live. Expired markers lapse
    on their own — snooze_state has no TTL, so the value IS the expiry."""
    raw = db.get_snooze_state(f"consolidation_skip:{_cluster_key(cluster)}")
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < expires


def _drop_skipped(db, clusters: list[list[str]]) -> list[list[str]]:
    return [c for c in clusters if not _consolidation_skipped(db, c)]


def _mark_consolidation_skip(db, cluster: list[str]) -> None:
    expiry = datetime.now(timezone.utc) + timedelta(days=CONSOLIDATION_SKIP_DAYS)
    db.set_snooze_state(f"consolidation_skip:{_cluster_key(cluster)}", expiry.isoformat())


def _is_context_overflow(err: Exception) -> bool:
    """A provider refusal that names the context length (vLLM/OpenAI 400)."""
    msg = str(err).lower()
    return "context length" in msg or "maximum context" in msg or "context_length_exceeded" in msg


async def consolidate_files(
    store,
    db,
    is_cancelled: Callable[[], bool],
    *,
    did_llm_already: bool,
    llm_ready: Callable[[], bool],
    interval_hours: int,
) -> tuple[bool, int]:
    """Consolidate overlapping memory files.

    Returns (used_llm, files_consolidated).
    """
    from core.memory.consolidate import (
        LLM_MERGE_MAX_TOKENS,
        build_budgeted_merge_prompt,
        build_signatures,
        execute_merge,
        find_clusters,
        largest_overlap_pair,
        parse_llm_merge_response,
        plan_trivial_merge,
        prioritize_clusters,
        scan_cluster_batch,
    )

    if not store:
        return False, 0

    # Rate limit: check interval
    interval_seconds = interval_hours * 3600
    last = db.get_snooze_state("last_consolidation_scan")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < interval_seconds:
                return False, 0
        except ValueError:
            pass

    if is_cancelled():
        return False, 0

    # Phase 1: Build signatures and find clusters (no LLM).
    # The pairwise SequenceMatcher in find_clusters is CPU-heavy on realistic
    # stores — push it onto a worker thread so the asyncio loop stays
    # responsive (HTTP, SSE heartbeats, snooze timeout).
    signatures = await run_background(build_signatures, store, is_cancelled)
    if is_cancelled():
        return False, 0
    if len(signatures) < 2:
        db.set_snooze_state("last_consolidation_scan", datetime.now(timezone.utc).isoformat())
        return False, 0

    sig_map = {s.name: s for s in signatures}
    scanning = False
    if len(signatures) > 64:
        try:
            cursor = json.loads(db.get_snooze_state("consolidation_cursor") or "{}")
        except (ValueError, TypeError):
            cursor = {}
        clusters, cursor, finished = await run_background(scan_cluster_batch, signatures, cursor, is_cancelled)
        db.set_snooze_state("consolidation_cursor", "{}" if finished else json.dumps(cursor))
        scanning = not finished
        logger.info("Snooze consolidation batch: %d candidate pairs, remaining=%s", len(clusters), scanning)
    else:
        clusters = await run_background(find_clusters, signatures, None, is_cancelled)

    if not clusters:
        if not scanning and not is_cancelled():
            db.set_snooze_state("last_consolidation_scan", datetime.now(timezone.utc).isoformat())
        return False, 0

    clusters = prioritize_clusters(clusters, sig_map)
    clusters = await asyncio.to_thread(_drop_skipped, db, clusters)
    if not clusters:
        if not scanning and not is_cancelled():
            db.set_snooze_state("last_consolidation_scan", datetime.now(timezone.utc).isoformat())
        return False, 0

    if is_cancelled():
        return False, 0

    used_llm = False
    consolidated = 0

    # Phase 2: ONE merge per cycle, from the first cluster that can produce
    # one. A cluster the provider refuses for length is marked and the next
    # one is tried, so a cluster that cannot be described inside the window
    # no longer costs every later cluster its turn.
    for cluster in clusters[:_MAX_CLUSTER_ATTEMPTS]:
        if is_cancelled():
            return used_llm, consolidated
        frozen_why = await asyncio.to_thread(_cluster_frozen, store, cluster)
        if frozen_why:
            logger.info("Snooze: consolidation skipped cluster %s (move ledger: %s)", cluster, frozen_why)
            continue
        logger.info("Snooze: consolidating cluster %s (%d files)", cluster, len(cluster))

        # Try trivial merge first (no LLM). Also CPU-heavy when a cluster has
        # many entries — same offload reasoning as Phase 1.
        decision = await run_background(plan_trivial_merge, cluster, store, is_cancelled)

        if is_cancelled():
            return used_llm, consolidated
        if decision is None and not did_llm_already and llm_ready():
            # Need LLM for ambiguous merge. The prompt is budgeted to the
            # model's real window; when even the floor does not fit, merge
            # the cluster's largest-overlap PAIR instead — a partial merge
            # is progress and the cluster shrinks for the next cycle.
            prompt, fits = await asyncio.to_thread(build_budgeted_merge_prompt, cluster, store)
            if not fits and len(cluster) > 2:
                pair = await asyncio.to_thread(largest_overlap_pair, cluster, sig_map)
                logger.info(
                    "Snooze: cluster %s exceeds the merge prompt budget at the floor — "
                    "consolidating its largest-overlap pair %s this cycle",
                    cluster,
                    pair,
                )
                cluster = pair
                prompt, fits = await asyncio.to_thread(build_budgeted_merge_prompt, cluster, store)
            try:
                from core.llm.client import get_llm_client

                client = get_llm_client()
                response = await client.chat(
                    messages=[
                        {"role": "system", "content": "You are a memory consolidation agent."},
                        {"role": "user", "content": prompt},
                    ],
                    model=settings.background_model or settings.llm_model,
                    max_tokens=LLM_MERGE_MAX_TOKENS,
                )
                decision = parse_llm_merge_response(response.content.strip(), cluster)
                used_llm = True
            except Exception as e:
                if _is_context_overflow(e):
                    await asyncio.to_thread(_mark_consolidation_skip, db, cluster)
                    logger.warning(
                        "Snooze: provider refused the merge prompt for cluster %s on context length (%s) — "
                        "skipping it for %d days and moving to the next cluster",
                        cluster,
                        e,
                        CONSOLIDATION_SKIP_DAYS,
                    )
                    continue
                logger.warning("Snooze: consolidation LLM call failed: %s", e)

        if decision:
            await asyncio.to_thread(execute_merge, store, decision)
            consolidated = len(decision.source_files)
            logger.info(
                "Snooze: consolidated %d files into %s (%s)",
                consolidated,
                decision.target_file,
                decision.strategy,
            )
        break

    if not scanning and not is_cancelled():
        db.set_snooze_state("last_consolidation_scan", datetime.now(timezone.utc).isoformat())
    return used_llm, consolidated


# ---------------------------------------------------------------------------
# Activity 3c: entry re-routing
# ---------------------------------------------------------------------------


REROUTE_PROMPT = """You are a memory file auditor. Review these memory entries that may be stored in the wrong file.

EXISTING MEMORY FILES:
{file_catalog}

ENTRIES TO REVIEW:
{entry_list}

For each entry, decide: keep in the current file, move to an existing file, or group with others into a new file.

ROUTING GUIDANCE:
- Personal info about the user (name, location, employer, hardware, preferences) → user identity/profile file
- System design, components, agent loop, workers, tool schemas, deployment → Pernix config/architecture file
- Operational lessons, mistakes, recovery patterns, critical gotchas → lessons or debugging file
- Tool usage patterns, code workflows, command recipes → tools or patterns file
- External findings, third-party analysis → research file
- Skill-specific content → matching skill file only; general patterns go to lessons/tools

FILE CREATION RULES:
- PREFER existing files whenever a reasonable match exists.
- You MAY suggest a new file name ONLY if 2 or more entries in this batch share a coherent
  topic that no existing file covers. A single orphan entry does not justify a new file —
  keep it or move it to the closest existing file instead.
- New file names must be dot-separated lowercase: e.g. "pernix.vision", "user.hardware", "pernix.auth".
- Keep new names short (2-3 segments). Do not create near-duplicates of existing files.

Output a JSON array — one entry per reviewed item:
[{{"epoch": <number>, "action": "keep|move", "target_file": "filename", "reason": "brief reason"}}]

For "keep", set target_file to the current file name.
Output valid JSON only. No markdown fences. /no_think"""


def build_file_keywords(files) -> dict[str, set[str]]:
    """Per-file keyword sets for affinity scoring.

    Combines file metadata keywords + file-name segments + NAMESPACE_KEYWORDS.
    """
    from core.memory.store import NAMESPACE_KEYWORDS

    file_keywords: dict[str, set[str]] = {}
    for f in files:
        kws: set[str] = set()
        kws.update(kw.lower().strip() for kw in f.keywords if len(kw.strip()) > 2)
        kws.update(part for part in re.split(r"[._-]", f.name.lower()) if len(part) > 2)
        for ns, ns_kws in NAMESPACE_KEYWORDS.items():
            # Match namespace to file if name is equal or shares the first segment
            if f.name == ns or ns.split(".")[0] == f.name.split(".")[0]:
                kws.update(ns_kws)
        file_keywords[f.name] = kws
    return file_keywords


def classify_entry(entry, src_file: str, file_keywords: dict[str, set[str]], is_cancelled=lambda: False) -> dict | None:
    """Judge one entry's placement. Returns a candidate dict, or None to keep.

    Two checks, in order: type-file consistency (high confidence), then
    tag/keyword affinity scoring (medium — the current file scores zero while
    some other file scores at least 1.0).
    """
    src_bucket = space_bucket(src_file)

    from core.memory.routing import home_for, home_ok

    _home = home_for(entry.entry_type, src_file)
    if _home and not home_ok(entry.entry_type, src_file):
        return {
            "entry": entry,
            "src_file": src_file,
            "target_file": _home,
            "confidence": "high",
            "reason": f"{entry.entry_type} type outside its home",
        }
    if _home:
        # In its home namespace (any user.* file for a profile entry): the
        # keyword-affinity rule must not move it out again.
        return None

    tag_str = " ".join(entry.tags).lower()
    content_lower = entry.content.lower()
    # A nonzero source score already proves this is not a routing candidate.
    # Avoid comparing a correctly placed entry against the entire catalogue.
    if any(kw in tag_str or kw in content_lower for kw in file_keywords.get(src_file, ())):
        return None

    # Space-bucket boundary (v33): reroute targets stay inside the entry's
    # own bucket — a space entry never moves to a global file or another
    # space, and global entries never get pulled into a space.
    scores: dict[str, float] = {}
    for fname, fkws in file_keywords.items():
        if is_cancelled():
            return None
        if space_bucket(fname) != src_bucket:
            continue
        tag_hits = sum(2.0 for kw in fkws if kw in tag_str)
        content_hits = sum(0.5 for kw in fkws if kw in content_lower)
        scores[fname] = tag_hits + content_hits

    current_score = scores.get(src_file, 0.0)
    other = {k: v for k, v in scores.items() if k != src_file}
    if not other:
        return None
    best_other = max(other, key=other.get)
    best_score = other[best_other]

    if best_score < 1.0 or current_score != 0.0:
        return None
    return {
        "entry": entry,
        "src_file": src_file,
        "target_file": best_other,
        "confidence": "medium",
        "reason": (f"no keyword affinity with {src_file}; score {best_score:.1f} for {best_other}"),
    }


def scan_for_reroute_candidates(
    store,
    files,
    file_keywords: dict[str, set[str]],
    max_epoch: int,
    is_cancelled: Callable[[], bool],
    progress: dict | None = None,
    *,
    entry_limit: int = 200,
    seconds: float = 10,
) -> tuple[list[dict], list[dict]]:
    """Score every settled entry against every file. Returns (high, medium).

    O(entries × files × keywords) and reads every markdown file from disk —
    callers push this onto a worker thread so the event loop stays responsive,
    and pass a cancel poll so snooze can bail early when work arrives.
    """
    from core.memory.format import parse_entries_from_markdown

    high: list[dict] = []
    medium: list[dict] = []
    deadline = time.monotonic() + seconds
    checked = 0
    resume_file = (progress or {}).get("file", "")
    resume_epoch = (progress or {}).get("epoch", -1)

    def stopped():
        return is_cancelled() or (progress is not None and time.monotonic() >= deadline)

    for mem_file in sorted(files, key=lambda f: f.name):
        if progress is not None and mem_file.name < resume_file:
            continue
        if stopped():
            return high, medium
        if mem_file.entry_count < 2:
            continue

        md_content = store.read_file(mem_file.name)
        if not md_content:
            continue

        file_entries = parse_entries_from_markdown(mem_file.name, md_content)
        history = _move_history(store, file_entries)
        for entry in sorted(file_entries, key=lambda e: e.epoch):
            if progress is not None and mem_file.name == resume_file and entry.epoch <= resume_epoch:
                continue
            if stopped() or (progress is not None and checked >= entry_limit):
                return high, medium
            if entry.epoch > max_epoch:
                continue
            candidate = classify_entry(entry, mem_file.name, file_keywords, stopped)
            if stopped():
                return high, medium
            if candidate is not None and _ledger_refuses(history, entry, mem_file.name, candidate["target_file"]):
                candidate = None
            if progress is not None:
                progress.update(file=mem_file.name, epoch=entry.epoch, finished=False)
            checked += 1
            if candidate is None:
                continue
            (high if candidate["confidence"] == "high" else medium).append(candidate)
    if progress is not None:
        progress["finished"] = True
    return high, medium


async def reroute_misplaced_entries(
    store,
    db,
    is_cancelled: Callable[[], bool],
    *,
    did_llm_already: bool,
    llm_ready: Callable[[], bool],
    interval_hours: int,
) -> tuple[bool, int]:
    """Move entries that belong in a different file.

    Two passes:
    1. No-LLM: type-consistency check + tag/keyword affinity scoring.
       Clear mismatches (current file score=0, best other score>=1) move immediately.
    2. LLM (if available and not used this cycle): medium-confidence candidates
       are reviewed against the full file catalog and routing rules.

    Returns (used_llm, entries_rerouted).
    """
    from core.memory.ingest import _build_file_catalog

    if not store:
        return False, 0

    # Rate limit: share the consolidation interval so the two never run together
    interval_seconds = interval_hours * 3600
    last = db.get_snooze_state("last_reroute_scan")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < interval_seconds:
                return False, 0
        except ValueError:
            pass

    if is_cancelled():
        return False, 0

    files = await asyncio.to_thread(store.list_files)
    if len(files) < 2:
        db.set_snooze_state("last_reroute_scan", datetime.now(timezone.utc).isoformat())
        return False, 0

    file_keywords = build_file_keywords(files)
    one_day_ago = int(time.time()) - 86400

    try:
        progress = json.loads(db.get_snooze_state("reroute_cursor") or "{}")
    except (ValueError, TypeError):
        progress = {}
    progress["finished"] = False
    high_conf, medium_conf = await run_background(
        scan_for_reroute_candidates, store, files, file_keywords, one_day_ago, is_cancelled, progress
    )
    if is_cancelled():
        return False, 0
    scanning = not progress["finished"]
    db.set_snooze_state("reroute_cursor", json.dumps(progress) if scanning else "{}")
    logger.info("Snooze reroute batch: %d candidates, remaining=%s", len(high_conf) + len(medium_conf), scanning)

    if not high_conf and not medium_conf:
        if not scanning:
            db.set_snooze_state("last_reroute_scan", datetime.now(timezone.utc).isoformat())
        return False, 0

    used_llm = False
    rerouted = 0

    # ── Pass 1: high-confidence reroutes (no LLM), capped per cycle ──
    for item in high_conf[: max(1, int(REROUTE_HIGH_CAP))]:
        if is_cancelled():
            break
        entry = item["entry"]
        src, dst = item["src_file"], item["target_file"]
        try:
            res = await _relocate(store, src, dst, [entry.epoch], "reroute")
            if res["retired"]:
                rerouted += 1
                logger.info(
                    "Snooze: rerouted entry (type=%s epoch=%d) %s → %s",
                    entry.entry_type,
                    entry.epoch,
                    src,
                    dst,
                )
                await asyncio.sleep(0.05)
        except Exception as e:
            logger.warning("Snooze: reroute failed (epoch=%d): %s", entry.epoch, e)

    # ── Pass 2: LLM review for medium-confidence candidates ──────────
    if medium_conf and not did_llm_already and not is_cancelled() and llm_ready():
        entry_lines = []
        for item in medium_conf[:10]:  # cap per cycle
            e = item["entry"]
            entry_lines.append(
                f"epoch={e.epoch} | current_file={item['src_file']} | "
                f"suggested_target={item['target_file']} | "
                f"type={e.entry_type} | tags={','.join(e.tags[:6])} | "
                f"content: {e.content[:250]}"
            )

        prompt = REROUTE_PROMPT.format(
            file_catalog=await asyncio.to_thread(_build_file_catalog, store),
            entry_list="\n\n".join(entry_lines),
        )

        try:
            from core.llm.client import get_llm_client

            response = await get_llm_client().chat(
                messages=[
                    {"role": "system", "content": "You are a memory file auditor."},
                    {"role": "user", "content": prompt},
                ],
                model=settings.background_model or settings.llm_model,
                max_tokens=1500,
            )
            used_llm = True

            decisions = json.loads(_strip_fence(response.content.strip()))
            if isinstance(decisions, dict):
                decisions = [decisions]

            # Build lookups from candidate list
            epoch_to_src: dict[int, str] = {item["entry"].epoch: item["src_file"] for item in medium_conf}
            _known = await asyncio.to_thread(store.list_files)
            # Archived files list with entry_count 0; they are not live targets.
            known_files: set[str] = {f.name for f in _known if f.entry_count > 0}

            # Count how many entries the LLM wants to send to each proposed new
            # file. A new file is only justified if >=2 entries share it
            # (cluster threshold). Single-entry targets that aren't known files
            # get downgraded to "keep".
            new_file_counts: dict[str, int] = {}
            for dec in decisions:
                if not isinstance(dec, dict) or dec.get("action", "keep").lower() != "move":
                    continue
                target = dec.get("target_file", "")
                if target and target not in known_files:
                    new_file_counts[target] = new_file_counts.get(target, 0) + 1

            for dec in decisions:
                if not isinstance(dec, dict) or dec.get("action", "keep").lower() != "move":
                    continue
                try:
                    epoch = int(dec["epoch"])
                except (KeyError, ValueError, TypeError):
                    continue
                target = dec.get("target_file", "")
                src = epoch_to_src.get(epoch)
                if not src or not target or src == target:
                    continue
                # Hard boundary. The LLM picks this name freely, and the
                # guards added with spaces covered score_pair/classify_entry
                # but not the reroute decision itself — so a space entry
                # could be moved into a global file (and out of the reach of
                # its space's own cascade) or vice versa.
                if space_bucket(target) != space_bucket(src):
                    logger.debug(
                        "Snooze: reroute rejected %s → %s (crosses the space boundary)",
                        src,
                        target,
                    )
                    continue
                # New file: only allow if it's a genuine cluster (>=2 entries)
                if target not in known_files:
                    if new_file_counts.get(target, 0) < 2:
                        logger.debug(
                            "Snooze: reroute rejected single-entry new file %r (epoch=%d) — no cluster justification",
                            target,
                            epoch,
                        )
                        continue
                    logger.info(
                        "Snooze: reroute creating new file %r (%d entries justify it)",
                        target,
                        new_file_counts[target],
                    )

                if is_cancelled():
                    break
                try:
                    res = await _relocate(store, src, target, [epoch], "reroute_llm")
                    if res["retired"]:
                        rerouted += 1
                        logger.info(
                            "Snooze: LLM rerouted epoch=%d %s → %s (%s)",
                            epoch,
                            src,
                            target,
                            dec.get("reason", ""),
                        )
                        await asyncio.sleep(0.05)
                except Exception as e:
                    logger.warning("Snooze: LLM reroute failed epoch=%d: %s", epoch, e)

        except Exception as e:
            logger.warning("Snooze: reroute LLM call failed: %s", e)

    if rerouted:
        logger.info("Snooze: rerouted %d misplaced entries", rerouted)

    if not scanning and not is_cancelled():
        db.set_snooze_state("last_reroute_scan", datetime.now(timezone.utc).isoformat())
    return used_llm, rerouted


# ---------------------------------------------------------------------------
# Activity 4: tag enrichment (no LLM)
# ---------------------------------------------------------------------------

# Capitalized words that are never useful as tags.
_COMMON_WORDS = frozenset(
    {
        "the", "this", "that", "when", "where", "what", "how", "which", "there",
        "here", "with", "from", "into", "upon", "about", "after", "before",
        "during", "between", "through", "error", "note", "found",
    }
)  # fmt: skip


def extract_tags(content: str, existing_tags: list[str]) -> list[str]:
    """Heuristic tag extraction from content. Max 5 new tags per entry."""
    existing_set = {t.lower() for t in existing_tags}
    new_tags = []

    # Technical terms: words with underscores, dots, or camelCase
    for term in re.findall(r"\b([a-z]+_[a-z_]+|[a-z]+\.[a-z.]+|[a-z]+[A-Z][a-zA-Z]+)\b", content):
        t = term.lower()
        if t not in existing_set and len(t) > 3:
            new_tags.append(t)
            existing_set.add(t)

    # Capitalized proper nouns (2+ chars, not at sentence start). Simple
    # heuristic: capitalized words that aren't common English.
    for noun in re.findall(r"(?<=\s)[A-Z][a-z]{2,}", content):
        t = noun.lower()
        if t not in existing_set and t not in _COMMON_WORDS and len(t) > 2:
            new_tags.append(t)
            existing_set.add(t)

    return new_tags[:5]


def update_tags_in_markdown(store, file_name: str, epoch: int, tags: list[str]) -> None:
    """Update or add the @tags comment in markdown for one entry."""

    def _set_tags(content: str) -> str | None:
        epoch_marker = f"<!-- @epoch: {epoch} -->"
        if epoch_marker not in content:
            return None

        new_tags_line = f"<!-- @tags: {','.join(tags)} -->"

        # Find the section for this epoch, then replace its tags line or insert
        # one. maxsplit=1 so a legacy file with a repeated epoch marker keeps
        # everything after the second occurrence instead of losing it.
        parts = content.split(epoch_marker, 1)
        if len(parts) < 2:
            return None

        after = parts[1]
        existing_tags = re.search(r"<!-- @tags:.*?-->", after[:200])
        if existing_tags:
            after = after[: existing_tags.start()] + new_tags_line + after[existing_tags.end() :]
        else:
            after = "\n" + new_tags_line + after

        return parts[0] + epoch_marker + after

    store.rewrite_file(file_name, _set_tags)


async def enrich_tags(store, is_cancelled: Callable[[], bool], *, max_entries: int = 10) -> int:
    """Add heuristic tags to sparsely-tagged entries. Returns entries enriched."""
    from core.memory.format import parse_entries_from_markdown

    if not store:
        return 0

    enriched = 0
    one_hour_ago = int(time.time()) - 3600

    for mem_file in await asyncio.to_thread(store.list_files):
        if is_cancelled() or enriched >= max_entries:
            break

        md_content = await asyncio.to_thread(store.read_file, mem_file.name)
        if not md_content:
            continue

        for entry in parse_entries_from_markdown(mem_file.name, md_content):
            if is_cancelled() or enriched >= max_entries:
                break
            if len(entry.tags) >= 3 or entry.epoch > one_hour_ago:
                continue

            new_tags = extract_tags(entry.content, entry.tags)
            if not new_tags:
                continue

            # Update FTS5 index with enriched tags
            all_tags = list(set(entry.tags + new_tags))[:10]
            conn = store._connect()
            try:
                # FTS5 doesn't support UPDATE — delete and reinsert
                conn.execute(
                    "DELETE FROM memory_fts WHERE file_name = ? AND epoch = ?",
                    (entry.file_name, str(entry.epoch)),
                )
                conn.execute(
                    "INSERT INTO memory_fts "
                    "(file_name, content, tags, entry_type, weight, epoch, source, updated) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry.file_name,
                        entry.content,
                        ",".join(all_tags),
                        entry.entry_type,
                        entry.weight,
                        str(entry.epoch),
                        entry.source,
                        str(entry.updated),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            update_tags_in_markdown(store, entry.file_name, entry.epoch, all_tags)
            enriched += 1

    if enriched:
        logger.info("Snooze: enriched tags on %d entries", enriched)
    return enriched


# ---------------------------------------------------------------------------
# Activity 5: index reconciliation (no LLM)
# ---------------------------------------------------------------------------


async def compact_memory_files(store, db, is_cancelled: Callable[[], bool]) -> int:
    """Drop tombstones whose body is live elsewhere (core.memory.compact).

    Bounded: up to `COMPACT_FILES_PER_CYCLE` files whose mtime changed
    since their last compaction, largest first. Also seeds the move ledger
    once from the @merged_from/@merged_at hops already in the files.
    Returns sections dropped.
    """
    from core.memory import compact, moves

    if not store:
        return 0
    if not db.get_snooze_state("move_ledger_seeded"):
        seeded = await asyncio.to_thread(moves.seed_from_store, store)
        db.set_snooze_state("move_ledger_seeded", str(seeded))
        logger.info("Snooze: seeded the move ledger with %d hops from memory files", seeded)
    if not db.get_snooze_state("lesson_sigs_backfilled"):
        from core import lessons

        n = await asyncio.to_thread(lessons.backfill_signatures, store)
        db.set_snooze_state("lesson_sigs_backfilled", str(n))
        logger.info("Snooze: indexed match tokens for %d existing lessons", n)
    try:
        seen = json.loads(db.get_snooze_state("compact_mtimes") or "{}")
    except (ValueError, TypeError):
        seen = {}

    def pick() -> list[str]:
        rows = []
        for md_path in store._dir.glob("*.md"):
            try:
                st = md_path.stat()
            except OSError:
                continue
            if seen.get(md_path.stem) != int(st.st_mtime):
                rows.append((st.st_size, md_path.stem))
        rows.sort(reverse=True)
        return [n for _, n in rows[: max(1, int(COMPACT_FILES_PER_CYCLE))]]

    # Lessons nobody needed for 90 days (no-op until 90 days after the
    # lessons ledger started on this box).
    from core import lessons as _lessons

    retired_lessons = await asyncio.to_thread(_lessons.retire_unused, store, db)
    if retired_lessons:
        logger.info("Snooze: retired %d unused lessons", retired_lessons)
    # Live twins first (bounded): the archived copies they leave are exactly
    # what the compaction below drops.
    twins = await asyncio.to_thread(compact.dedup_live_twins, store, max_groups=200, is_cancelled=is_cancelled)
    if twins["retired"]:
        logger.info("Snooze: retired %d live duplicate copies (%d bodies)", twins["retired"], twins["groups"])
    names = await asyncio.to_thread(pick)
    if not names or is_cancelled():
        return twins["retired"]
    totals = await asyncio.to_thread(compact.compact_files, store, names, is_cancelled=is_cancelled)
    for name in names:
        try:
            seen[name] = int((store._dir / f"{name}.md").stat().st_mtime)
        except OSError:
            seen.pop(name, None)
    db.set_snooze_state("compact_mtimes", json.dumps(seen))
    dropped = totals["dropped_live_twin"] + totals["dropped_extra_copy"] + twins["retired"]
    if dropped:
        logger.info(
            "Snooze: compacted %d file(s): dropped %d tombstones, %.1f MB -> %.1f MB",
            totals["files"],
            dropped,
            totals["bytes_before"] / 1e6,
            totals["bytes_after"] / 1e6,
        )
    return dropped


def _tidy_index(store, db) -> None:
    """Weekly: prune orphan vectors and merge the FTS5 segments.

    FTS5 keeps deleted rows inside its b-tree segments until a merge; on the
    box the keyword index was 45 MB over 10 MB of live text. 'optimize'
    rewrites it as one segment. Neither touches markdown or live rows.
    """
    last = db.get_snooze_state("last_index_tidy")
    if last:
        try:
            if (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() < 7 * 86400:
                return
        except ValueError:
            pass
    conn = store._connect()
    try:
        pruned = store._prune_orphan_vectors(conn)
        conn.execute("INSERT INTO memory_fts(memory_fts) VALUES('optimize')")
        conn.commit()
    except Exception as e:
        logger.warning("Snooze: index tidy failed: %s", e)
        return
    finally:
        conn.close()
    db.set_snooze_state("last_index_tidy", datetime.now(timezone.utc).isoformat())
    logger.info("Snooze: index tidied (%d orphan vectors pruned, FTS optimized)", pruned)


def _notify_churn(health: dict) -> None:
    """One notice a day when the store shows the churn signature again."""
    from core import notices

    reasons = []
    if health.get("bloated_files"):
        reasons.append("large or tombstone-heavy files: " + ", ".join(health["bloated_files"][:5]))
    if (health.get("moves_24h") or 0) > 1000:
        reasons.append(f"{health['moves_24h']} entry moves in 24 h")
    if (health.get("profile_entries") or 0) > int(PROFILE_ALERT_ENTRIES):
        reasons.append(f"{health['profile_entries']} user-profile entries")
    if (health.get("bodies_at_breaker") or 0) > 100:
        reasons.append(f"{health['bodies_at_breaker']} entries frozen by the move breaker")
    if not reasons:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    notices.notify(
        "system.memory_churn",
        title="Memory maintenance is churning",
        body="; ".join(reasons) + f". Store is {health.get('store_mb', '?')} MB.",
        subject="memory",
        dedup_key=f"memory-churn:{day}",
    )


async def reconcile_index(store, db, is_cancelled: Callable[[], bool]) -> None:
    """Check and fix FTS5 index drift, plus the every-cycle embedding sweep."""
    if not store:
        return

    # Embedding sweep (adaptation plan 1f) runs every cycle, OUTSIDE the
    # 6-hour reconcile throttle — new entries should gain vectors within a
    # cycle of being written, and it's a no-op when nothing is pending.
    if settings.embedding_model and not is_cancelled():
        try:
            from core.llm.embeddings import embed_pending

            await embed_pending(store)
        except Exception as e:
            logger.warning("Snooze: embedding sweep failed: %s", e)

    # Check if reconciliation is due (6 hours)
    last = db.get_snooze_state("last_index_reconcile")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < 21600:  # 6 hours
                return
        except ValueError:
            pass

    if is_cancelled():
        return

    health = await asyncio.to_thread(store.health_check, fix=True)
    db.set_snooze_state("last_index_reconcile", datetime.now(timezone.utc).isoformat())

    _notify_churn(health)
    await asyncio.to_thread(_tidy_index, store, db)

    if health.get("action") == "reindexed":
        logger.info("Snooze: index reconciliation triggered reindex (%s)", health)
    else:
        logger.debug("Snooze: index in sync (%s)", health)


# ---------------------------------------------------------------------------
# Activity 6: memory file splitting (LLM)
# ---------------------------------------------------------------------------


async def split_file(store, is_cancelled: Callable[[], bool]) -> tuple[bool, int]:
    """Split bloated memory files using LLM-assisted grouping.

    Entries are moved (not duplicated): source entries are archived after the
    corresponding target entries are written. Returns (used_llm, entries_moved)
    — used_llm is True whenever the call was attempted, so the caller can spend
    its maintenance budget even on a failed call.
    """
    from core.memory.format import parse_entries_from_markdown

    if not store:
        return False, 0

    from db import models as db

    target = None
    retry_state = {}
    _all_files = await asyncio.to_thread(store.list_files)
    for f in sorted(_all_files, key=lambda x: x.entry_count, reverse=True):
        if f.entry_count < 80:
            continue
        key = "split_retry:" + hashlib.sha256(f.name.encode()).hexdigest()[:20]
        revision = str((getattr(f, "updated_at", ""), f.entry_count))
        try:
            state = json.loads(db.get_snooze_state(key) or "{}")
        except (ValueError, TypeError):
            state = {}
        if state.get("revision") != revision:
            state = {}
        if state.get("until", 0) > time.time():
            continue
        target, retry_state = f, state
        break

    if not target or is_cancelled():
        return False, 0

    failures = min(int(retry_state.get("failures", 0)) + 1, 8)
    batch = max(12, 50 // (2 ** min(failures - 1, 2)))

    def record_failure(reason):
        db.set_snooze_state(
            key,
            json.dumps(
                {
                    "revision": revision,
                    "failures": failures,
                    "until": time.time() + min(86400, 1800 * 2 ** (failures - 1)),
                    "reason": reason,
                }
            ),
        )

    logger.info("Snooze: splitting bloated file %s (%d entries)", target.name, target.entry_count)

    md_content = await asyncio.to_thread(store.read_file, target.name)
    if not md_content:
        return False, 0

    entries = parse_entries_from_markdown(target.name, md_content)
    if len(entries) < 80:
        return False, 0

    # A type home (user.* for profile entries) is never split: the entries
    # belong exactly there, and the reroute rule would pull every one back —
    # the loop that left 68,427 tombstones in user.profile.md.
    from core.memory.routing import home_for, home_ok

    homed = sum(1 for e in entries if home_for(e.entry_type, target.name) and home_ok(e.entry_type, target.name))
    if homed * 2 > len(entries):
        record_failure("type_home")
        logger.info(
            "Snooze: split skipped %s (a type home: %d/%d entries belong here)", target.name, homed, len(entries)
        )
        return False, 0

    # Only entries the move ledger would let go anywhere, and not homed ones.
    history = await asyncio.to_thread(_move_history, store, entries)
    movable = [
        e
        for e in entries
        if not _ledger_frozen(history, e)
        and not (home_for(e.entry_type, target.name) and home_ok(e.entry_type, target.name))
    ]
    if len(movable) < 12:
        record_failure("frozen")
        logger.info("Snooze: split skipped %s (%d of %d entries movable)", target.name, len(movable), len(entries))
        return False, 0

    # Start small and shrink after failures; later cycles continue the work.
    sample = movable[:batch]

    _existing = await asyncio.to_thread(store.list_files)
    # Only files in the source's own bucket are candidates: listing global
    # files to a space split (or the reverse) invited the LLM to name one,
    # and the move below would have carried the entries across.
    _target_bucket = space_bucket(target.name)
    # Archived files are listed too (entry_count 0). Offering them is how a
    # split moved 21 live entries into two dead files on 2026-11-03.
    existing_files = [f.name for f in _existing if space_bucket(f.name) == _target_bucket and f.entry_count > 0]

    from core.llm.client import get_llm_client

    def make_prompt():
        entry_summaries = [f"{i}: [{e.entry_type}] {e.content[:150]}" for i, e in enumerate(sample)]
        return (
            f"These {len(sample)} memory entries are currently all stored in '{target.name}'. "
            f"Re-group them into 2-4 more specific files.\n\n"
            f"EXISTING FILES — prefer routing to these where they fit; "
            f"only propose a NEW name if multiple entries share a coherent topic not covered by any existing file:\n"
            f"{', '.join(existing_files)}\n\n"
            f"Entries:\n" + "\n".join(entry_summaries) + "\n\n"
            f"Rules:\n"
            f"- Every entry must appear in exactly one group.\n"
            f"- New file names must use dot-separated lowercase (e.g., pernix.workers, pernix.automation).\n"
            f"- A small residual group may remain in '{target.name}'.\n\n"
            f'Output JSON only: {{"groups": [{{"file": "name.here", "entries": [0, 1, 5]}}]}} /no_think'
        )

    from core.llm.jsonx import extract_json

    # One retry on an unparseable response: the background model's MTP tag
    # sometimes early-stops mid-JSON (empty or cut-off output), which no
    # parser can recover — a fresh sample usually lands. On the live box this
    # site failed repeatedly; record finish reason and batch size without
    # copying private memory content into the logs.
    data = None
    record_failure("interrupted")  # Cancellation/restart must also back off this file.
    for attempt in (1, 2):
        try:
            response = await get_llm_client().chat(
                messages=[{"role": "user", "content": make_prompt()}],
                model=settings.background_model or settings.llm_model,
                max_tokens=4000,
            )
        except Exception as e:
            record_failure(type(e).__name__)
            logger.warning("Snooze: file split LLM call failed: %s", e)
            return True, 0
        if is_cancelled():
            return True, 0
        data = extract_json(response.content)
        groups = data.get("groups") if isinstance(data, dict) else None
        valid = (
            isinstance(groups, list)
            and bool(groups)
            and all(
                isinstance(g, dict)
                and isinstance(g.get("file"), str)
                and isinstance(g.get("entries"), list)
                and all(type(i) is int and 0 <= i < len(sample) for i in g["entries"])
                for g in groups
            )
        )
        if valid:
            break
        reason = "empty" if not response.content else "invalid_groups"
        finish = str(getattr(response, "finish_reason", "unknown"))
        record_failure(f"{reason}:{finish}")
        logger.warning(
            "Snooze: split failed (%s, finish=%s, attempt=%d, batch=%d)", reason, finish, attempt, len(sample)
        )
        sample = sample[: max(12, len(sample) // 2)]
    else:
        return True, 0

    # Build per-target-file epoch lists; deduplicate so each epoch goes to at most one file.
    seen_epochs: set[int] = set()
    epochs_by_file: dict[str, list[int]] = {}
    for group in groups:
        file_name = group.get("file", "")
        indices = group.get("entries", [])
        # Sanitize LLM-generated filename (defense-in-depth)
        file_name = file_name.replace("/", ".").replace("\\", ".").replace("..", ".")
        if not file_name or not indices or file_name == target.name:
            continue
        # A NEW name the model invented can also cross the boundary — a
        # space file must split into space files, a global one into global.
        if space_bucket(file_name) != _target_bucket:
            logger.debug("Snooze: split rejected %r (crosses the space boundary)", file_name)
            continue
        unique_epochs = []
        for idx in indices:
            if 0 <= idx < len(sample):
                ep = sample[idx].epoch
                # A typed entry only moves somewhere that satisfies its home.
                if home_for(sample[idx].entry_type, file_name) and not home_ok(sample[idx].entry_type, file_name):
                    continue
                if ep not in seen_epochs:
                    seen_epochs.add(ep)
                    unique_epochs.append(ep)
        if unique_epochs:
            epochs_by_file[file_name] = unique_epochs

    if not epochs_by_file:
        record_failure("no_progress")
        return True, 0

    # Move entries through the one relocate path: copy, retire the source,
    # record the move — refusals (ledger) simply stay where they are.
    moved = 0
    for file_name, epoch_list in epochs_by_file.items():
        if is_cancelled():
            break
        res = await _relocate(store, target.name, file_name, epoch_list, "split")
        count = len(res["retired"])
        if count > 0:
            moved += count
            logger.debug("Snooze: split %d entries → %s", count, file_name)

    if moved:
        logger.info(
            "Snooze: split %d entries from %s into %d file(s)",
            moved,
            target.name,
            len(epochs_by_file),
        )

    if moved:
        db.set_snooze_state(key, "{}")
    else:
        record_failure("no_progress")
    return True, moved


# ---------------------------------------------------------------------------
# Activity 8: staleness pruning (LLM-gated)
# ---------------------------------------------------------------------------


STALE_PRUNE_PROMPT = """You are a memory curator. These memory entries have low recall rates relative to their age cohort — they are retrieved less often than similar-aged entries.

For each entry, decide:
- KEEP: Still valuable despite low usage (foundational fact, rare but irreplaceable knowledge, identity/preference info)
- PRUNE: Safe to archive (transient context that served its purpose, outdated project state, superseded information)

Err on the side of KEEP when uncertain. Only PRUNE entries that are clearly stale or redundant.

Output a JSON array: [{"epoch": <number>, "verdict": "keep|prune", "reason": "brief reason"}]
Output valid JSON only. No markdown fences. /no_think"""

# Age cohorts, youngest first. Entries younger than the smallest bucket are
# never pruned; bucket selection scans this reversed (an entry lands in the
# oldest bucket it qualifies for).
_COHORT_DAYS = (30, 60, 90, 180, 360)


def _fetch_entries_with_hits(store) -> list:
    """All indexed entries plus their hit counts, oldest first.

    No LIMIT — scans the full FTS table; callers push it off-loop to keep the
    event loop responsive as the store grows.
    """
    c = store._connect()
    try:
        return c.execute("""SELECT f.file_name, f.epoch, f.weight, f.content,
                      COALESCE(h.hit_count, 0) as hit_count
               FROM memory_fts f
               LEFT JOIN memory_hits h
                 ON f.file_name = h.file_name AND f.epoch = h.epoch
               ORDER BY CAST(f.epoch AS INTEGER) ASC""").fetchall()
    finally:
        c.close()


def _stale_candidates(rows, now: int, limit: int = 10) -> list[dict]:
    """Bucket entries by age cohort and return those below their cohort average.

    High-weight entries are exempt (explicitly marked important); zero-hit
    entries 60 days or older qualify regardless of the average.
    """
    cohorts: dict[int, list[dict]] = {d: [] for d in _COHORT_DAYS}
    for row in rows:
        try:
            age_days = (now - int(row["epoch"])) / 86400
        except (ValueError, TypeError):
            continue
        bucket = next((d for d in reversed(_COHORT_DAYS) if age_days >= d), None)
        if bucket is None:
            continue  # < 30 days: never prune
        cohorts[bucket].append(
            {
                "file_name": row["file_name"],
                "epoch": row["epoch"],
                "weight": row["weight"],
                "content": row["content"],
                "hit_count": row["hit_count"],
                "age_days": age_days,
            }
        )

    per_cohort: dict[int, list[dict]] = {}
    for cohort_days, entries in cohorts.items():
        if len(entries) < 3:
            continue  # need enough data for meaningful average
        avg_hits = sum(e["hit_count"] for e in entries) / len(entries)
        qualifying: list[dict] = []
        for entry in entries:
            if entry["weight"] == "high":
                continue
            if entry["hit_count"] < avg_hits or (entry["hit_count"] == 0 and entry["age_days"] >= 60):
                entry["cohort"] = f"{cohort_days}d"
                entry["cohort_avg"] = avg_hits
                qualifying.append(entry)
        if qualifying:
            per_cohort[cohort_days] = qualifying

    # Deal slots round-robin, oldest cohort first. Accumulating every cohort
    # into one list and truncating to `limit` handed every slot to the 30-day
    # cohort — by far the most populous — so the 180- and 360-day cohorts, the
    # entries most likely to actually be stale, were structurally unreachable
    # on any store with more than ~10 under-average young entries. Forgetting
    # was aimed at the wrong end of the age distribution. Round-robin gives
    # every cohort with candidates a slot before any cohort gets a second one;
    # oldest-first order breaks the tie on the final partial round.
    candidates: list[dict] = []
    buckets = [per_cohort[d] for d in reversed(_COHORT_DAYS) if d in per_cohort]
    depth = 0
    while len(candidates) < limit and any(len(b) > depth for b in buckets):
        for bucket in buckets:
            if depth < len(bucket):
                candidates.append(bucket[depth])
                if len(candidates) >= limit:
                    break
        depth += 1
    return candidates


async def prune_stale_entries(store, db, is_cancelled: Callable[[], bool], *, interval_days: int) -> int:
    """Archive low-recall entries using age-cohort analysis + LLM gatekeeper.

    Returns the number of entries archived.
    """
    if not store:
        return 0

    last = db.get_snooze_state("last_stale_prune")
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if (datetime.now(timezone.utc) - last_dt).total_seconds() < interval_days * 86400:
                return 0
        except ValueError:
            pass

    if is_cancelled():
        return 0

    rows = await asyncio.to_thread(_fetch_entries_with_hits, store)
    if not rows or len(rows) < 20:
        # Not enough data for meaningful cohort analysis
        db.set_snooze_state("last_stale_prune", datetime.now(timezone.utc).isoformat())
        return 0

    if is_cancelled():
        return 0

    candidates = _stale_candidates(rows, int(time.time()))
    if not candidates:
        db.set_snooze_state("last_stale_prune", datetime.now(timezone.utc).isoformat())
        return 0

    if is_cancelled():
        return 0

    # LLM gatekeeper
    entry_descriptions = [
        f"epoch={c['epoch']} | file={c['file_name']} | "
        f"hits={c['hit_count']} (cohort avg={c['cohort_avg']:.1f}, bucket={c['cohort']}) | "
        f"content: {c['content'][:200]}"
        for c in candidates
    ]

    from core.llm.client import get_llm_client

    try:
        response = await get_llm_client().chat(
            messages=[
                {"role": "system", "content": STALE_PRUNE_PROMPT},
                {"role": "user", "content": "\n\n".join(entry_descriptions)},
            ],
            model=settings.background_model or settings.llm_model,
            max_tokens=1500,
        )
    except Exception as e:
        logger.warning("Snooze: stale prune LLM call failed: %s", e)
        db.set_snooze_state("last_stale_prune", datetime.now(timezone.utc).isoformat())
        return 0

    if is_cancelled():
        return 0

    try:
        verdicts = json.loads(_strip_fence(response.content.strip()))
        if isinstance(verdicts, dict):
            verdicts = [verdicts]
    except json.JSONDecodeError:
        logger.warning("Snooze: could not parse stale prune response")
        db.set_snooze_state("last_stale_prune", datetime.now(timezone.utc).isoformat())
        return 0

    candidate_map = {str(c["epoch"]): c for c in candidates}

    pruned_by_file: dict[str, set[int]] = {}
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        epoch_str = str(v.get("epoch", ""))
        if v.get("verdict", "keep").lower() != "prune" or epoch_str not in candidate_map:
            continue
        file_name = candidate_map[epoch_str]["file_name"]
        pruned_by_file.setdefault(file_name, set()).add(int(epoch_str))
        logger.debug(
            "Snooze: pruning stale entry epoch=%s file=%s reason=%s", epoch_str, file_name, v.get("reason", "")
        )

    total_pruned = 0
    for file_name, epochs in pruned_by_file.items():
        if is_cancelled():
            break
        await asyncio.to_thread(archive_entries, store, file_name, epochs)
        total_pruned += len(epochs)

    if total_pruned:
        logger.info("Snooze: pruned %d stale entries across %d files", total_pruned, len(pruned_by_file))

    db.set_snooze_state("last_stale_prune", datetime.now(timezone.utc).isoformat())
    return total_pruned
