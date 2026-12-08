"""Pernix — Memory consolidation: cross-file dedup and merge.

Identifies clusters of overlapping memory files and merges them,
preserving all timestamps and hit counts. Runs as a Snooze activity.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher

from config import settings
from core.memory.dedup import loses_no_unique_token
from core.memory.format import MemoryEntry
from core.memory.routing import name_tokens, normalize_file_name

logger = logging.getLogger("pernix.memory.consolidate")


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class FileSignature:
    """Lightweight summary of a memory file for clustering."""

    name: str
    normalized: str
    name_tokens: set[str]
    keywords: set[str]
    entry_count: int
    oldest_epoch: int = 0
    newest_epoch: int = 0
    content_fingerprints: list[str] = field(default_factory=list)


@dataclass
class MergeDecision:
    """Plan for merging a cluster of files."""

    target_file: str
    source_files: list[str]
    strategy: str  # "trivial" | "llm"
    entries_to_keep: list[tuple[str, int]]  # (file, epoch) to copy to target
    entries_to_archive: list[tuple[str, int]]  # (file, epoch) dupes to archive
    fused_entries: list[dict] | None = None  # LLM-produced fused content
    target_description: str = ""
    target_keywords: list[str] = field(default_factory=list)
    reason: str = ""


# ---------------------------------------------------------------------------
# Filename normalization — canonical implementations in core.memory.routing,
# aliased here for existing callers/tests.
# ---------------------------------------------------------------------------

normalize_filename = normalize_file_name
_name_tokens = name_tokens


# ---------------------------------------------------------------------------
# Signature building
# ---------------------------------------------------------------------------


def build_signatures(store, cancel_check=None) -> list[FileSignature]:
    """Build lightweight signatures for all active memory files."""
    from core.memory.format import parse_entries_from_markdown

    files = store.list_files()
    signatures = []

    for f in files:
        if cancel_check and cancel_check():
            return []
        if f.entry_count == 0:
            continue

        md_content = store.read_file(f.name)
        if not md_content:
            continue

        entries = parse_entries_from_markdown(f.name, md_content)
        if not entries:
            continue

        epochs = sorted(e.epoch for e in entries)
        fingerprints = [e.content[:200].lower() for e in entries]

        signatures.append(
            FileSignature(
                name=f.name,
                normalized=normalize_filename(f.name),
                name_tokens=_name_tokens(f.name),
                keywords=set(kw.strip().lower() for kw in f.keywords if kw.strip()),
                entry_count=len(entries),
                oldest_epoch=epochs[0] if epochs else 0,
                newest_epoch=epochs[-1] if epochs else 0,
                content_fingerprints=fingerprints,
            )
        )

    return signatures


# ---------------------------------------------------------------------------
# Pairwise scoring
# ---------------------------------------------------------------------------


def score_pair(a: FileSignature, b: FileSignature, threshold: float | None = None, cancel_check=None) -> float:
    """Compute weighted similarity between two file signatures.

    Weights: normalized-name 0.35, token-Jaccard 0.25,
             keyword-Jaccard 0.15, content-fingerprint 0.25.

    When ``threshold`` is given, the expensive content-fingerprint pass is
    skipped or short-circuited as soon as the verdict (>= or < threshold) is
    decided. This is what keeps the snooze cycle off the event loop on
    realistic memory stores; without it ``find_clusters`` is O(F² × E_a × E_b)
    pairwise SequenceMatcher and runs for minutes.
    """
    # Space-bucket boundary (v33): files in different buckets never merge,
    # however similar they look — "pernix.space.alpha.research" vs
    # "pernix.space.beta.research" is exactly the name-similar pair the
    # 0.35 name weight would otherwise fuse across spaces.
    from core.memory.routing import space_bucket

    if space_bucket(a.name) != space_bucket(b.name):
        return 0.0

    # Normalized name similarity
    if a.normalized == b.normalized:
        name_sim = 1.0
    else:
        name_sim = SequenceMatcher(None, a.normalized, b.normalized).ratio()

    # Token Jaccard
    if a.name_tokens and b.name_tokens:
        token_jaccard = len(a.name_tokens & b.name_tokens) / len(a.name_tokens | b.name_tokens)
    else:
        token_jaccard = 0.0

    # Keyword Jaccard
    if a.keywords and b.keywords:
        kw_jaccard = len(a.keywords & b.keywords) / len(a.keywords | b.keywords)
    else:
        kw_jaccard = 0.0

    partial = (0.35 * name_sim) + (0.25 * token_jaccard) + (0.15 * kw_jaccard)

    # Even a perfect content match can only add 0.25. If partial + 0.25 is
    # still below threshold, content can't flip the verdict — skip the loop.
    if threshold is not None and partial + 0.25 < threshold:
        return partial

    # Content fingerprint: best pairwise match.
    # SequenceMatcher exposes O(1) real_quick_ratio() and O(N+M) quick_ratio()
    # as upper bounds on the true O(N·M) ratio(). Use them to prune pairs that
    # can't matter — a fingerprint pair below the current best is dropped
    # without ever computing the full ratio.
    content_sim = 0.0
    if a.content_fingerprints and b.content_fingerprints:
        best = 0.0
        # Required content_sim to cross threshold. Once best meets it, we're done.
        needed = (threshold - partial) / 0.25 if threshold is not None else None
        for fp_a in a.content_fingerprints:
            for fp_b in b.content_fingerprints:
                if cancel_check and cancel_check():
                    return 0.0
                sm = SequenceMatcher(None, fp_a, fp_b)
                if sm.real_quick_ratio() < best or sm.quick_ratio() < best:
                    continue
                sim = sm.ratio()
                if sim > best:
                    best = sim
                    if needed is not None and best >= needed:
                        # Above threshold — exact value beyond this doesn't change clustering
                        return partial + 0.25 * best
        content_sim = best

    return partial + (0.25 * content_sim)


# ---------------------------------------------------------------------------
# Clustering
# ---------------------------------------------------------------------------

# Minimum pair-similarity score for two memory files to cluster.
CLUSTER_THRESHOLD = 0.55


def find_clusters(
    signatures: list[FileSignature],
    threshold: float | None = None,
    cancel_check=None,
) -> list[list[str]]:
    """Single-linkage clustering of files by pairwise similarity.

    Returns clusters of 2+ file names, sorted largest first.

    ``cancel_check`` is an optional zero-arg callable; when it returns True,
    clustering exits early. Used by snooze to bail out when work arrives.
    """
    threshold = threshold or CLUSTER_THRESHOLD

    sig_map = {s.name: s for s in signatures}
    names = list(sig_map.keys())

    # Build adjacency graph
    adj: dict[str, set[str]] = {n: set() for n in names}
    for i in range(len(names)):
        if cancel_check is not None and cancel_check():
            return []
        for j in range(i + 1, len(names)):
            sim = score_pair(sig_map[names[i]], sig_map[names[j]], threshold=threshold, cancel_check=cancel_check)
            if sim >= threshold:
                adj[names[i]].add(names[j])
                adj[names[j]].add(names[i])

    # Extract connected components (BFS)
    visited: set[str] = set()
    clusters: list[list[str]] = []

    for name in names:
        if name in visited:
            continue
        if not adj[name]:
            continue
        # BFS
        component = []
        queue = [name]
        while queue:
            n = queue.pop(0)
            if n in visited:
                continue
            visited.add(n)
            component.append(n)
            for neighbor in adj[n]:
                if neighbor not in visited:
                    queue.append(neighbor)
        if len(component) >= 2:
            clusters.append(component)

    # Sort: largest clusters first
    clusters.sort(key=len, reverse=True)
    return clusters


_SCAN_LOCK = threading.Lock()


def scan_cluster_batch(signatures, cursor, cancel_check, *, pair_limit=2000, seconds=10):
    """Bounded discovery with a durable pair cursor; output pairs never form giant merges.

    Similarity is a candidate heuristic, not permission to discard entries. Sample
    evenly across each file; merge validation still inspects original entries.
    """
    if not _SCAN_LOCK.acquire(blocking=False):
        return [], cursor, False
    try:
        signatures = sorted(signatures, key=lambda s: s.name)
        names = [s.name for s in signatures]
        i = bisect_left(names, cursor.get("left", ""))
        j = max(i + 1, bisect_left(names, cursor.get("right", "")))
        sampled = [
            replace(s, content_fingerprints=s.content_fingerprints[:: max(1, len(s.content_fingerprints) // 24)][:24])
            for s in signatures
        ]
        clusters, checked = [], 0
        deadline = time.monotonic() + seconds

        def stopped():
            return cancel_check() or time.monotonic() >= deadline

        while i < len(sampled) - 1 and checked < pair_limit and len(clusters) < 3:
            if stopped():
                break
            if j >= len(sampled):
                i, j = i + 1, i + 2
                continue
            score = score_pair(sampled[i], sampled[j], CLUSTER_THRESHOLD, stopped)
            if stopped():
                break
            if score >= CLUSTER_THRESHOLD:
                clusters.append([sampled[i].name, sampled[j].name])
            j += 1
            checked += 1
        finished = i >= len(sampled) - 1
        return (
            clusters,
            {
                "left": names[i] if i < len(names) else "",
                "right": names[j] if j < len(names) else "\uffff",
            },
            finished,
        )
    finally:
        _SCAN_LOCK.release()


def prioritize_clusters(
    clusters: list[list[str]],
    sig_map: dict[str, FileSignature],
) -> list[list[str]]:
    """Sort clusters by merge priority.

    Priority: 1) identical normalized names (trivial), 2) cluster size.
    """

    def sort_key(cluster: list[str]) -> tuple[int, int]:
        norms = {sig_map[n].normalized for n in cluster if n in sig_map}
        is_trivial = 1 if len(norms) == 1 else 0
        return (is_trivial, len(cluster))

    return sorted(clusters, key=sort_key, reverse=True)


# ---------------------------------------------------------------------------
# Merge planning
# ---------------------------------------------------------------------------


def plan_trivial_merge(
    cluster: list[str],
    store,
    cancel_check=None,
) -> MergeDecision | None:
    """Plan a merge for clusters with the same normalized name.

    Uses SequenceMatcher to identify duplicates, no LLM needed.
    Returns None if the cluster is too ambiguous for trivial merge.
    """
    from core.memory.format import parse_entries_from_markdown

    sig_map = {}
    for name in cluster:
        sig_map[name] = normalize_filename(name)

    # Only trivial if all normalize to the same string
    norms = set(sig_map.values())
    if len(norms) > 1:
        return None

    # Gather all entries across cluster files
    all_entries: list[tuple[str, MemoryEntry]] = []  # (file_name, entry)
    all_keywords: set[str] = set()

    for name in cluster:
        md = store.read_file(name)
        if not md:
            continue
        entries = parse_entries_from_markdown(name, md)
        for e in entries:
            all_entries.append((name, e))
        # Gather keywords from file metadata
        files = store.list_files()
        for f in files:
            if f.name == name:
                all_keywords.update(kw.strip().lower() for kw in f.keywords if kw.strip())

    if not all_entries:
        return None

    # Pick target: file with most entries, tiebreak by oldest epoch
    file_stats: dict[str, tuple[int, int]] = {}
    for name, entry in all_entries:
        count, oldest = file_stats.get(name, (0, entry.epoch))
        file_stats[name] = (count + 1, min(oldest, entry.epoch))

    target = max(file_stats, key=lambda n: (file_stats[n][0], -file_stats[n][1]))

    # Pairwise dedup: for each entry, check if a better version exists
    entries_to_keep: list[tuple[str, int]] = []
    entries_to_archive: list[tuple[str, int]] = []

    for i, (file_i, entry_i) in enumerate(all_entries):
        is_dup = False
        for j, (file_j, entry_j) in enumerate(all_entries):
            if cancel_check and cancel_check():
                return None
            if i == j:
                continue
            sim = SequenceMatcher(None, entry_i.content, entry_j.content).ratio()
            if sim > 0.82:
                # Archive the shorter one, or the later one if same length
                if (len(entry_i.content) < len(entry_j.content)) or (
                    len(entry_i.content) == len(entry_j.content) and entry_i.epoch > entry_j.epoch
                ):
                    # Same operation the dedup sweep performs, so it needs the
                    # same guard: 0.82 similarity alone marks structured facts
                    # differing in one key value as duplicates, and this merge
                    # would archive one of them for good.
                    if not loses_no_unique_token(entry_i.content, entry_j.content):
                        continue
                    entries_to_archive.append((file_i, entry_i.epoch))
                    is_dup = True
                    break
        if not is_dup:
            entries_to_keep.append((file_i, entry_i.epoch))

    source_files = [n for n in cluster if n != target]

    return MergeDecision(
        target_file=target,
        source_files=source_files,
        strategy="trivial",
        entries_to_keep=entries_to_keep,
        entries_to_archive=entries_to_archive,
        target_description=target.replace("_", " ").replace("-", " ").replace(".", " ").title(),
        target_keywords=list(all_keywords),
        reason=f"Trivial merge: {len(cluster)} files share normalized name '{norms.pop()}'",
    )


# ---------------------------------------------------------------------------
# LLM merge planning
# ---------------------------------------------------------------------------

_LLM_MERGE_PROMPT = """You are a memory curator. These memory files cover overlapping topics and need consolidation.

Files:
{file_entries}

For each entry, provide a verdict:
- KEEP: unique valuable info, preserve as-is
- ARCHIVE: fully redundant with another entry
- FUSE_WITH: merge with another entry. Produce combined content preserving ALL unique facts from both. Note any date-dependent differences (e.g., "As of YYYY-MM-DD: ...").

Rules:
- NEVER discard unique facts. If in doubt, KEEP.
- For FUSE: keep the OLDEST epoch as timestamp. Include all distinct details from both entries.
- PRESERVE wiki-links verbatim: any [[file-name]] or [[file@epoch]] token in an entry must appear unchanged in the fused content — they are live cross-references, not formatting.
- Pick one target file name (prefer the most general/canonical name).
- Output JSON only, no markdown fences.

Output format:
{{"target": "file_name", "entries": [
  {{"file": "source_file", "epoch": 12345, "verdict": "keep"}},
  {{"file": "source_file", "epoch": 12346, "verdict": "archive"}},
  {{"file": "source_file", "epoch": 12347, "verdict": "fuse_with", "fuse_target_epoch": 12345, "fused_content": "Combined content..."}}
], "description": "Brief description of the merged topic"}}
/no_think"""


# Output tokens the merge call asks for (sweeps passes the same number as
# max_tokens); the prompt budget has to leave room for them. A verdict with
# fused text runs 6-7k tokens; at 2000 most replies were cut off mid-JSON and
# thrown away, so almost nothing merged.
LLM_MERGE_MAX_TOKENS = 8000
# Preview ladder. The prompt used to splice 1024 chars of EVERY entry of
# EVERY file in the cluster with no total cap: the two largest clusters on
# the live box produced ~195K-token prompts against a 196 608-token window,
# so vLLM 400'd the same two clusters every cycle and neither ever merged.
_PREVIEW_STEPS = (1024, 512, 256)
# Floor for the drop pass: every file in the cluster keeps at least this many
# of its newest entries, so a merge decision still sees each file it is about
# to rewrite rather than silently consolidating a cluster it never read.
_MIN_ENTRIES_PER_FILE = 3
# Absurd-budget guard: a misconfigured tiny context must not produce a
# zero-length prompt, it should fall through to the pair fallback instead.
_MIN_PROMPT_TOKENS = 1000


def merge_model() -> str:
    """The model the consolidation call actually runs on (see sweeps)."""
    return settings.background_model or settings.llm_model


def merge_prompt_token_budget(model: str = "") -> int:
    """Tokens the merge prompt may occupy on `model`.

    window (registry-derived, already 10% under the real one) minus the
    output reservation. core/llm/budget.derive_model_budget is the single
    source of truth for "how much context does this model really have";
    settings.context_budget stands in for the window when the registry does
    not know the model (context_auto off, or a name it has never seen), with
    the same 10% margin applied by hand — the estimate below is ±15% on the
    char heuristic, and the margin is what absorbs it.
    """
    from core.llm.budget import derive_model_budget

    window = derive_model_budget(model or merge_model())
    if not window:
        window = int(settings.context_budget * 0.9)
    return max(_MIN_PROMPT_TOKENS, int(window) - LLM_MERGE_MAX_TOKENS)


def _estimate_tokens(text: str) -> int:
    """The codebase's own estimate (tiktoken when present, chars otherwise)."""
    try:
        from core.context.tokens import get_estimator

        return get_estimator().count(text)
    except Exception:
        return len(text) // 4


def _entry_part(idx: int, name: str, entry, preview_chars: int) -> str:
    return f'{idx}. "{name}" (epoch={entry.epoch})\n' f"   Content: {entry.content[:preview_chars]}"


def build_budgeted_merge_prompt(
    cluster: list[str],
    store,
    budget_tokens: int | None = None,
) -> tuple[str, bool]:
    """(prompt, fits) — the merge prompt, shrunk to fit `budget_tokens`.

    Shrinking happens in the order that costs the least information:

      1. every entry of every file at 1024-char previews (the old, uncapped
         behaviour) — used whenever it fits;
      2. the same entries at 512 then 256 chars, evenly across the cluster,
         so no file is favoured;
      3. at the 256-char floor, drop the OLDEST entries first, always from
         whichever file still has the most, keeping at least
         _MIN_ENTRIES_PER_FILE newest per file — every file in the cluster
         stays represented.

    `fits` is False when even step 3's floor is over budget. The caller's
    answer to that is a smaller cluster (sweeps consolidates the
    largest-overlap PAIR instead), not a prompt it knows will be rejected.
    """
    from core.memory.format import parse_entries_from_markdown

    if budget_tokens is None:
        budget_tokens = merge_prompt_token_budget()

    # {file: [entries oldest-first]}, in cluster order.
    per_file: dict[str, list] = {}
    numbering: dict[str, int] = {}
    for idx, name in enumerate(cluster, 1):
        md = store.read_file(name)
        if not md:
            continue
        entries = sorted(parse_entries_from_markdown(name, md), key=lambda e: e.epoch)
        if not entries:
            continue
        per_file[name] = entries
        numbering[name] = idx

    def render(parts_by_file: dict[str, list[tuple[str, int]]]) -> str:
        parts = [p for name in parts_by_file for p, _ in parts_by_file[name]]
        return _LLM_MERGE_PROMPT.format(file_entries="\n".join(parts))

    if not per_file:
        return _LLM_MERGE_PROMPT.format(file_entries=""), True

    # The template itself is part of the budget.
    room = budget_tokens - _estimate_tokens(_LLM_MERGE_PROMPT.format(file_entries=""))

    parts_by_file: dict[str, list[tuple[str, int]]] = {}
    for preview in _PREVIEW_STEPS:
        parts_by_file = {
            name: [
                (part, _estimate_tokens(part))
                for part in (_entry_part(numbering[name], name, e, preview) for e in entries)
            ]
            for name, entries in per_file.items()
        }
        total = sum(cost for parts in parts_by_file.values() for _, cost in parts)
        if total <= room:
            return render(parts_by_file), True

    # Floor reached and still over: drop oldest entries, biggest file first.
    while total > room:
        biggest = max(
            (n for n, parts in parts_by_file.items() if len(parts) > _MIN_ENTRIES_PER_FILE),
            key=lambda n: len(parts_by_file[n]),
            default=None,
        )
        if biggest is None:
            break
        total -= parts_by_file[biggest].pop(0)[1]

    return render(parts_by_file), total <= room


def largest_overlap_pair(cluster: list[str], sig_map: dict[str, FileSignature]) -> list[str]:
    """The two files in `cluster` that overlap most, by the clustering score.

    The partial-merge fallback for a cluster too large to describe inside the
    context window: merging its most-overlapping pair is real progress (the
    cluster shrinks by one file and the next cycle re-scores it), where
    re-sending the whole cluster is a 400 every cycle forever.
    """
    best: list[str] = []
    best_score = -1.0
    for i, a in enumerate(cluster):
        for b in cluster[i + 1 :]:
            if a not in sig_map or b not in sig_map:
                continue
            score = score_pair(sig_map[a], sig_map[b])
            if score > best_score:
                best_score, best = score, [a, b]
    return best or cluster[:2]


def parse_llm_merge_response(
    text: str,
    cluster: list[str],
) -> MergeDecision | None:
    """Parse LLM JSON response into a MergeDecision."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:])
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Failed to parse LLM merge response: %s", text[:200])
        return None

    target = data.get("target")
    if not target or target not in cluster:
        # Pick the first one mentioned or the first in cluster
        target = cluster[0]

    entries_to_keep = []
    entries_to_archive = []
    fused_entries = []

    for e in data.get("entries", []):
        file_name = e.get("file", "")
        epoch = e.get("epoch", 0)
        verdict = e.get("verdict", "keep").lower()

        if verdict == "keep":
            entries_to_keep.append((file_name, epoch))
        elif verdict == "archive":
            entries_to_archive.append((file_name, epoch))
        elif "fuse" in verdict:
            fuse_target = e.get("fuse_target_epoch", epoch)
            fused_content = e.get("fused_content", "")
            if fused_content:
                fused_entries.append(
                    {
                        "file": file_name,
                        "epoch": epoch,
                        "fuse_target_epoch": fuse_target,
                        "fused_content": fused_content,
                    }
                )
            else:
                entries_to_keep.append((file_name, epoch))

    source_files = [n for n in cluster if n != target]
    description = data.get("description", target.replace("_", " ").title())

    return MergeDecision(
        target_file=target,
        source_files=source_files,
        strategy="llm",
        entries_to_keep=entries_to_keep,
        entries_to_archive=entries_to_archive,
        fused_entries=fused_entries if fused_entries else None,
        target_description=description,
        reason=f"LLM merge: {len(cluster)} files consolidated by AI curator",
    )


# ---------------------------------------------------------------------------
# Merge execution
# ---------------------------------------------------------------------------


def execute_merge(store, decision: MergeDecision) -> dict:
    """Execute a merge decision. Returns stats dict.

    Moves kept entries to target, archives source files, logs to DB.
    """
    from core.memory.format import parse_entries_from_markdown
    from core.memory.sweeps import archive_entries
    from db.database import connect_memory

    stats = {
        "entries_kept": 0,
        "entries_archived": 0,
        "entries_fused": 0,
        "entries_rescued": 0,
        "fuse_failures": 0,
    }

    # 1. Move kept entries from source files to target, through the one
    # relocate path. A source holding an entry the move ledger refused is
    # NOT archived below — whole-file archival would take that live entry
    # out of search with no copy anywhere.
    refused_sources: set[str] = set()
    for file_name, epoch in decision.entries_to_keep:
        if file_name == decision.target_file:
            stats["entries_kept"] += 1
            continue  # Already in target
        res = store.relocate_entries(file_name, decision.target_file, [epoch], reason="consolidate")
        stats["entries_kept"] += len(res["retired"])
        if res["refused"]:
            refused_sources.add(file_name)

    # 2. Handle fused entries (LLM-produced merged content)
    # Fuse-verdict source refs whose fused write actually landed — only these
    # count as "addressed" when deciding what step 3 must rescue.
    fused_ok: set[tuple[str, int]] = set()
    if decision.fused_entries:
        # Metadata of the contributing entries must survive the fuse: look the
        # originals up before any of them is superseded.
        originals: dict[tuple[str, int], object] = {}
        lookup_files = {decision.target_file} | {f.get("file", "") for f in decision.fused_entries}
        for name in lookup_files:
            md = store.read_file(name)
            if not md:
                continue
            for e in parse_entries_from_markdown(name, md):
                originals[(name, e.epoch)] = e

        for fused in decision.fused_entries:
            fused_content = fused.get("fused_content", "")
            fuse_target_epoch = fused.get("fuse_target_epoch", fused.get("epoch", 0))
            source_epoch = fused.get("epoch", 0)
            source_file = fused.get("file", "")

            if not fused_content:
                continue

            # Use the oldest epoch from the fused entries
            oldest_epoch = min(fuse_target_epoch, source_epoch)

            src_orig = originals.get((source_file, source_epoch))
            tgt_orig = originals.get((decision.target_file, fuse_target_epoch))
            contributors = [e for e in (tgt_orig, src_orig) if e is not None]
            entry_type = next((e.entry_type for e in contributors if e.entry_type != "note"), "finding")
            tag_union = sorted({t for e in contributors for t in e.tags})
            weight = "high" if any(e.weight == "high" for e in contributors) else "normal"
            # external taints the fuse: mixed-origin content is web-derived.
            if any(e.origin == "external" for e in contributors):
                origin = "external"
            else:
                origin = next((e.origin for e in contributors if e.origin), "")

            # Gather hit counts from both contributing entries
            total_hits = 0
            max_last_hit = 0
            conn = connect_memory()
            try:
                for src_file, src_epoch in [(source_file, source_epoch), (decision.target_file, fuse_target_epoch)]:
                    hit_row = conn.execute(
                        "SELECT hit_count, last_hit_at FROM memory_hits " "WHERE file_name = ? AND epoch = ?",
                        (src_file, str(src_epoch)),
                    ).fetchone()
                    if hit_row:
                        total_hits += hit_row["hit_count"]
                        max_last_hit = max(max_last_hit, hit_row["last_hit_at"])
            finally:
                conn.close()

            # Add fused entry to target. skip_dedup: fused content is by
            # construction similar to the live target contributor it is about
            # to supersede — the duplicate gate would refuse the write.
            result = store.add_entry(
                content=fused_content,
                file_name=decision.target_file,
                entry_type=entry_type,
                tags=",".join(tag_union),
                weight=weight,
                epoch=oldest_epoch,
                source="consolidate",
                skip_dedup=True,
                origin=origin,
            )
            if not result.startswith("Saved to"):
                stats["fuse_failures"] += 1
                logger.warning(
                    "Fused entry write failed (%s@%d + %s@%d): %s — originals left in place",
                    source_file,
                    source_epoch,
                    decision.target_file,
                    fuse_target_epoch,
                    result[:200],
                )
                continue

            # add_entry bumps the epoch on collision (the target contributor
            # may hold oldest_epoch) — key follow-up writes to the real one.
            try:
                actual_epoch = int(result.rsplit("epoch=", 1)[1].rstrip(")"))
            except (IndexError, ValueError):
                actual_epoch = oldest_epoch

            # The fused entry carries all unique facts from both contributors
            # (per the merge prompt contract), but that text is model-written
            # and nothing fact-checks it. Archive the target-file contributor,
            # never delete it: it leaves search, and a bad fuse can be undone
            # from the file. The source-file contributor is retired by step
            # 3's whole-file archive. Equal epochs mean the real epoch could
            # not be read, and archiving would hit the fused entry too.
            if tgt_orig is not None and actual_epoch != fuse_target_epoch:
                archive_entries(store, decision.target_file, {fuse_target_epoch})

            # Write summed hit count for fused entry
            if total_hits > 0:
                conn = connect_memory()
                try:
                    conn.execute(
                        "INSERT INTO memory_hits (file_name, epoch, hit_count, last_hit_at) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(file_name, epoch) DO UPDATE SET "
                        "hit_count = ?, last_hit_at = ?",
                        (decision.target_file, str(actual_epoch), total_hits, max_last_hit, total_hits, max_last_hit),
                    )
                    conn.commit()
                finally:
                    conn.close()

            fused_ok.add((source_file, source_epoch))
            stats["entries_fused"] += 1

    # 3. Archive source files — after rescuing anything the merge verdict
    # never addressed. Whole-file archival is otherwise silent data loss:
    # an entry the planner omitted (LLM or trivial) would become invisible
    # to search and reindex with no record anywhere.
    kept_set = set(decision.entries_to_keep)
    archive_set = set(decision.entries_to_archive)
    archived_actual = 0
    for source in decision.source_files:
        md = store.read_file(source)
        if md:
            unaddressed = [
                e.epoch
                for e in parse_entries_from_markdown(source, md)
                if (source, e.epoch) not in kept_set
                and (source, e.epoch) not in archive_set
                and (source, e.epoch) not in fused_ok
            ]
            if unaddressed:
                res = store.relocate_entries(source, decision.target_file, unaddressed, reason="consolidate_rescue")
                rescued = len(res["retired"])
                if res["refused"]:
                    refused_sources.add(source)
                stats["entries_rescued"] += rescued
                logger.warning(
                    "Merge verdict omitted %d entries in '%s' (epochs %s) — moved to '%s' instead of archiving",
                    len(unaddressed),
                    source,
                    unaddressed[:20],
                    decision.target_file,
                )
        if source in refused_sources:
            stats.setdefault("sources_kept_live", 0)
            stats["sources_kept_live"] += 1
            logger.info(
                "Consolidation: '%s' keeps entries the move ledger refused — file left live, not archived",
                source,
            )
            continue
        archived_actual += sum(1 for f, _ in archive_set if f == source)
        store.archive_file(source)

    # Archive verdicts inside the target file are left live deliberately:
    # there is no per-entry archive on the store, and the snooze dedup sweep
    # (token-subset guarded) will retire true duplicates later. Count only
    # entries actually retired by source-file archival.
    target_archive_skipped = sum(1 for f, _ in archive_set if f == decision.target_file)
    if target_archive_skipped:
        logger.info(
            "%d archive verdicts target '%s' itself — left live for the dedup sweep",
            target_archive_skipped,
            decision.target_file,
        )
    stats["entries_archived"] = archived_actual

    # 4. Log to consolidation_log
    conn = connect_memory()
    try:
        conn.execute(
            "INSERT INTO consolidation_log "
            "(target_file, source_files, strategy, entries_kept, entries_archived, reason, executed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                decision.target_file,
                json.dumps(decision.source_files),
                decision.strategy,
                stats["entries_kept"] + stats["entries_fused"],
                stats["entries_archived"],
                decision.reason,
                int(time.time()),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    logger.info(
        "Consolidation complete: %s ← %s (%s) | kept=%d archived=%d fused=%d",
        decision.target_file,
        decision.source_files,
        decision.strategy,
        stats["entries_kept"],
        stats["entries_archived"],
        stats["entries_fused"],
    )
    return stats
