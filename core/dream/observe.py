"""Pernix — Dream observe: assemble a small, labeled evidence pack.

Sources, each behind its own cursor so steps stay incremental:
  - post_mortems newer than snooze_state[dream_pm_cursor] (optional context)
  - memory SEEDS: entries added or changed (stamp = max(epoch, updated))
    since snooze_state[dream_seed_cursor], plus up to _BACKFILL_SEEDS older
    entries per step walked down by snooze_state[dream_backfill_cursor]
    until the whole corpus has been examined once (dream_backfill_done).
    Each seed brings its top recall neighbours from ANY file
    (store.search, hits not tracked), so contradictions across files are
    reachable. An unchanged corpus with a finished backfill yields no memory
    items and generation makes no LLM call.

Every item gets a short ref id ([P1], [M1]...). The hypothesizer may
cite only these ids — fabricated references die at the parse boundary.
Memory refs carry a content-hash prefix so later validation can detect that
consolidation/splitting moved or rewrote the entry (stale ref => expired,
never guessed). Dream-authored entries are excluded from the sample: the
dreamer must not dream about its own output (self-reinforcement guard).
The guard matches every source starting with "dream", not just the literal
"dream" — the memory-correction effector writes source="dream_fix", and
those entries land weight="high" with text instructing that they override
older conflicting entries, which made them the highest-salience material in
the file feeding the loop that authored them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field

from db import models as db

logger = logging.getLogger("pernix.dream.observe")

_PM_LIMIT = 6
_NEW_SEEDS = 3
_BACKFILL_SEEDS = 2
_NEIGHBOURS = 5
_RENDER_CHAR_CAP = 300


def is_dream_authored(entry) -> bool:
    """The self-reinforcement guard, as a prefix test.

    Dream writes memory under source="dream"; the memory-correction effector
    (`core/memory/ingest.py`) writes source="dream_fix". An equality check on
    "dream" lets the second family straight back into the evidence pack, so
    every source in the family is matched here instead.
    """
    return str(getattr(entry, "source", "") or "").startswith("dream")


def content_hash(text: str) -> str:
    """Stable short hash over whitespace-normalized content."""
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


@dataclass
class EvidenceItem:
    ref_id: str  # "P1" | "M1" ...
    kind: str  # "pm" | "memory"
    render: str  # the line shown to the LLM (already ref-id prefixed)
    ref: dict  # machine ref for later validation


@dataclass
class EvidencePack:
    items: list[EvidenceItem] = field(default_factory=list)
    pm_high_water: str | None = None  # max post-mortem created_at seen
    seed_cursor: str | None = None  # next dream_seed_cursor ("stamp|file|epoch")
    backfill_cursor: str | None = None  # next dream_backfill_cursor
    backfill_done: bool = False

    def has_memory(self) -> bool:
        return any(i.kind == "memory" for i in self.items)

    def advance_cursors(self) -> None:
        """Persist the cursors once the step that used this pack finished."""
        if self.pm_high_water:
            db.set_snooze_state("dream_pm_cursor", self.pm_high_water)
        if self.seed_cursor:
            db.set_snooze_state("dream_seed_cursor", self.seed_cursor)
        if self.backfill_cursor:
            db.set_snooze_state("dream_backfill_cursor", self.backfill_cursor)
        if self.backfill_done:
            db.set_snooze_state("dream_backfill_done", "1")

    def refs_by_id(self) -> dict[str, EvidenceItem]:
        return {i.ref_id: i for i in self.items}

    def render(self) -> str:
        return "\n".join(i.render for i in self.items)


async def build_pack(store) -> EvidencePack:
    """Gather the evidence pack. Never raises; missing sources are skipped."""
    pack = EvidencePack()

    # --- Post-mortems since cursor ---------------------------------------
    try:
        cursor = db.get_snooze_state("dream_pm_cursor") or ""
        pms = db.list_post_mortems_since(cursor, limit=_PM_LIMIT)
        if pms:
            pack.pm_high_water = pms[-1]["created_at"]
        for i, pm in enumerate(pms, 1):
            try:
                payload = json.loads(pm.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            # Canary isolation (plan §5): synthetic-task post-mortems must not
            # feed dream promotion evidence. Cursor already advanced above.
            if payload.get("session_type") == "canary":
                continue
            detail = str(payload.get("what_failed") or payload.get("diagnostic") or "").strip()
            render = (
                f"[P{i}] post-mortem {str(pm.get('created_at', ''))[:10]}: "
                f"verdict={pm.get('verdict')} cause={pm.get('failure_cause')} "
                f"confidence={float(pm.get('confidence') or 0.0):.2f}"
            )
            if detail:
                render += f" — {detail[:220]}"
            # Reflect's experience read: interaction intangibles (sentiment,
            # friction, why it felt that way) — evidence a pass verdict alone
            # never carries, so pass turns become dreamable too.
            exp = payload.get("experience") or {}
            exp_bits = []
            if exp.get("user_sentiment") and exp["user_sentiment"] != "unknown":
                exp_bits.append(f"user {exp['user_sentiment']}")
            if exp.get("friction"):
                exp_bits.append("friction: " + ", ".join(str(f) for f in exp["friction"][:3]))
            if exp.get("note"):
                exp_bits.append(str(exp["note"])[:160])
            if exp_bits:
                render += " — experience: " + "; ".join(exp_bits)
            pack.items.append(
                EvidenceItem(
                    ref_id=f"P{i}",
                    kind="pm",
                    render=render,
                    ref={"id": pm.get("id"), "session_id": pm.get("session_id")},
                )
            )
    except Exception as e:
        logger.debug("dream observe: post-mortem gather failed: %s", e)

    # --- Memory seeds + recall neighbours --------------------------------
    try:
        await asyncio.to_thread(_gather_memory, store, pack)
    except Exception as e:
        logger.debug("dream observe: memory gather failed: %s", e)

    return pack


def _cursor_key(stamp: int, file_name: str, epoch: int) -> str:
    return f"{stamp:012d}|{file_name}|{epoch}"


def _seed_rows(store) -> tuple[list[dict], list[dict], str | None, str | None, bool]:
    """Pick this step's seeds from the index.

    Returns (new_seeds, backfill_seeds, next_seed_cursor, next_backfill_cursor,
    backfill_done). Cursors are "stamp|file|epoch" strings (zero-padded
    stamp), compared as tuples so entries sharing a stamp are not skipped.
    """
    conn = store._connect()
    try:
        rows = conn.execute("SELECT file_name, epoch, updated, source FROM memory_fts").fetchall()
    finally:
        conn.close()
    keyed = []
    for r in rows:
        if str(r["source"] or "").startswith("dream"):
            continue
        try:
            epoch = int(r["epoch"])
            stamp = max(epoch, int(r["updated"] or 0))
        except (TypeError, ValueError):
            continue
        keyed.append((_cursor_key(stamp, r["file_name"], epoch), {"file": r["file_name"], "epoch": epoch}))
    keyed.sort(key=lambda kv: kv[0])

    seed_cursor = db.get_snooze_state("dream_seed_cursor")
    backfill_cursor = db.get_snooze_state("dream_backfill_cursor")
    done = bool(db.get_snooze_state("dream_backfill_done"))
    if seed_cursor is None:
        # First run: nothing counts as new; the whole corpus is backfill,
        # walked from the newest end down.
        top = keyed[-1][0] if keyed else _cursor_key(0, "", 0)
        seed_cursor = top
        backfill_cursor = backfill_cursor or (top + "~")  # "~" sorts after every key char

    new = [(k, v) for k, v in keyed if k > seed_cursor][:_NEW_SEEDS]
    next_seed = new[-1][0] if new else seed_cursor

    back: list = []
    next_back = backfill_cursor
    if not done and backfill_cursor is not None:
        older = [(k, v) for k, v in keyed if k < backfill_cursor]
        back = older[-_BACKFILL_SEEDS:][::-1] if older else []
        if back:
            next_back = back[-1][0]
        done = len(older) <= _BACKFILL_SEEDS
    return [v for _, v in new], [v for _, v in back], next_seed, next_back, done


def _gather_memory(store, pack: EvidencePack) -> None:
    """Seeds plus their recall neighbours, as M# items (sync; to_thread)."""
    from core.memory.format import parse_entries_from_markdown

    new, back, next_seed, next_back, done = _seed_rows(store)
    pack.seed_cursor, pack.backfill_cursor, pack.backfill_done = next_seed, next_back, done
    seeds = new + back
    if not seeds:
        return

    live_cache: dict[str, dict[int, object]] = {}

    def _live(file_name: str, epoch: int):
        if file_name not in live_cache:
            md = store.read_file(file_name) or ""
            live_cache[file_name] = {e.epoch: e for e in parse_entries_from_markdown(file_name, md)}
        return live_cache[file_name].get(epoch)

    seen: set[tuple[str, int]] = set()
    now = time.time()

    def _add(entry) -> None:
        key = (entry.file_name, entry.epoch)
        if key in seen or is_dream_authored(entry):
            return
        seen.add(key)
        i = sum(1 for it in pack.items if it.kind == "memory") + 1
        age_days = max(0, int((now - entry.epoch) // 86400))
        origin_tag = ", web-derived" if getattr(entry, "origin", "") == "external" else ""
        pack.items.append(
            EvidenceItem(
                ref_id=f"M{i}",
                kind="memory",
                render=(
                    f"[M{i}] (memory {entry.file_name}@{entry.epoch}, {entry.entry_type}, "
                    f"{age_days}d old{origin_tag}) {entry.content[:_RENDER_CHAR_CAP]}"
                ),
                ref={"file": entry.file_name, "epoch": entry.epoch, "hash": content_hash(entry.content)},
            )
        )

    for seed in seeds:
        entry = _live(seed["file"], seed["epoch"])
        if entry is None:
            continue
        _add(entry)
        try:
            results = store.search(entry.content[:400], limit=_NEIGHBOURS + 1, _track_hits=False)
        except Exception as e:
            logger.debug("dream observe: neighbour search failed: %s", e)
            continue
        n = 0
        for r in results:
            if n >= _NEIGHBOURS:
                break
            if (r.entry.file_name, r.entry.epoch) == (entry.file_name, entry.epoch) or is_dream_authored(r.entry):
                continue
            # Re-read from the file so the hash and origin match what the
            # validator will resolve.
            live = _live(r.entry.file_name, r.entry.epoch)
            if live is not None:
                _add(live)
                n += 1
