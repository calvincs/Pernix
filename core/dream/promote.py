"""Pernix — Dream promotion: what a validated hypothesis turns into.

contradiction / memory_stale → the judge's LOSER entry is archived
    (core.memory.ingest.apply_memory_correction): restorable, never rewritten
    or deleted, and only while its content still hashes to what the judge
    saw. No note is written when the winner is a memory entry; a short note
    naming the archived entry is written when the winner is a post-mortem.
    Losers in user.* files are never archived — the finding is reported in
    the daily notice instead.
    A memory entry is archived only when the winner is a memory entry or a
    tool-verified fact (a post-mortem). Any other winner (a skill-change
    notice) gets the naming note only and the entry stays live.
anything else → retired kinds (tool_pattern, lesson_ineffective,
    open_question): a historical validated row leaves the queue as
    "reported:report-only" and nothing is written.

Every promotion stamps status='promoted' + promoted_ref so a hypothesis is
promoted exactly once. What was archived is recorded in a day-keyed ledger
(snooze_state dream_applied:<date>); the daily notice (send_daily_notice,
called from the dream daily slot) lists every archived file@epoch with the
restore command.
"""

from __future__ import annotations

import json
import logging
import time

from core import notices
from db import models as db

logger = logging.getLogger("pernix.dream")

_PROMOTE_LIMIT_PER_STEP = 10
# promoted_ref markers for rows that leave the queue without archiving.
_NO_EFFECTOR_REF = "reported:no-effector"  # no loser named (pre-structured-judge rows)
_MOVED_REF = "reported:evidence-moved"  # loser rewritten, moved or already archived
_USER_FILE_REF = "reported:user-file"  # loser lives in a user.* file: notify only
_REPORT_ONLY_REF = "reported:report-only"  # historical row of a retired kind
_NOTED_REF = "noted:"  # winner cannot justify an archive: naming note only
# Non-memory winners that may justify archiving a memory entry: a post-mortem
# (gate- and tool-derived turn outcome). A skill-change notice only says that
# something changed, not what is now true, so it never archives.
_ARCHIVING_WINNER_TYPES = frozenset({"pm"})
_APPLIED_KEY = "dream_applied:"
RESTORE_HINT = "python scripts/memory_restore.py <file>@<epoch>"


async def promote_validated(limit: int = _PROMOTE_LIMIT_PER_STEP) -> int:
    """Promote up to `limit` validated hypotheses. Returns the archive count."""
    import asyncio

    rows = db.list_dream_hypotheses(status="validated", limit=50, oldest_first=True)
    archived = 0
    applied: list[dict] = []
    for row in rows:
        if archived >= limit:
            break
        try:
            if row.get("kind") in ("contradiction", "memory_stale"):
                ref = await asyncio.to_thread(_promote_memory_correction, row, applied)
            else:
                ref = _REPORT_ONLY_REF
            db.update_dream_hypothesis(row["id"], status="promoted", promoted_ref=ref)
            if ref.startswith("archived:"):
                archived += 1
        except Exception as e:
            logger.warning("dream promote failed for %s: %s", row["id"][:8], e)
    if applied:
        _record_applied(applied)
    return archived


def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _record_applied(applied: list[dict]) -> None:
    """Journal each outcome and add it to today's ledger for the daily notice."""
    try:
        from core.dream.journal import append_sync

        for a in applied:
            append_sync(f"memory correction: {a['action']} {a['target']} ({a['id'][:8]} {a['kind']})")
    except Exception as e:  # the journal is narration, never a reason to fail
        logger.debug("dream journal append failed: %s", e)
    key = _APPLIED_KEY + _today()
    try:
        ledger = json.loads(db.get_snooze_state(key) or "[]")
    except (TypeError, ValueError):
        ledger = []
    ledger.extend(applied)
    db.set_snooze_state(key, json.dumps(ledger[-500:]))


def send_daily_notice(day: str, metrics: dict | None = None) -> bool:
    """One dream.corrections_applied notice for `day`'s ledger (normally
    yesterday's, sent from the daily slot). Lists every archived file@epoch
    and how to restore it, plus user.* findings that were not archived.
    Returns True when a notice was sent."""
    try:
        ledger = json.loads(db.get_snooze_state(_APPLIED_KEY + day) or "[]")
    except (TypeError, ValueError):
        ledger = []
    archived = [a for a in ledger if a.get("action") == "archived"]
    user = [a for a in ledger if a.get("action") == "not archived (user file)"]
    if not archived and not user:
        return False
    lines = []
    if archived:
        lines.append(f"Archived {len(archived)} memory entr{'y' if len(archived) == 1 else 'ies'} (losing side):")
        lines += [f"• {a['target']} — {a['statement'][:140]}" for a in archived[:30]]
        if len(archived) > 30:
            lines.append(f"(+{len(archived) - 30} more in the Dream journal)")
        lines.append(f"Restore one with: {RESTORE_HINT}")
    if user:
        lines.append(f"Not archived — in user files, review by hand ({len(user)}):")
        lines += [f"• {a['target']} — {a['statement'][:140]}" for a in user[:15]]
    if metrics:
        lines.append(
            "Dream {day}: {validated} validated, {refuted} refuted, {archived} archived.".format(day=day, **metrics)
        )
    notices.notify(
        "dream.corrections_applied",
        f"Dream: {len(archived)} memory entr{'y' if len(archived) == 1 else 'ies'} archived ({day})",
        "\n".join(lines),
        link={"kind": "tab", "tab": "dream"},
        dedup_key=f"dream.corrections:{day}",
    )
    return True


def _promote_memory_correction(row: dict, applied: list[dict]) -> str:
    """contradiction/memory_stale → archive the judge's loser entry."""
    from core.memory.ingest import apply_memory_correction

    try:
        v = json.loads(row.get("validation_json") or "{}")
    except (TypeError, ValueError):
        v = {}
    loser, winner = v.get("loser"), v.get("winner")
    if not isinstance(loser, dict) or not loser.get("file"):
        logger.info("dream: %s validated without a named loser — reported, nothing archived", row["id"][:8])
        return _NO_EFFECTOR_REF
    statement = (row.get("statement") or "").strip()
    if not _winner_can_archive(winner):
        return _write_naming_note(row, loser, statement)
    result = apply_memory_correction(
        loser,
        winner if isinstance(winner, dict) else None,
        statement,
        source_ref=f"dream:{row['id'][:12]}",
        kind=str(row.get("kind") or "contradiction"),
        approved_by="dream",
    )
    target = f"{loser.get('file')}@{loser.get('epoch')}"
    base = {"id": row["id"], "kind": row.get("kind"), "target": target, "statement": statement}
    if result["status"] == "archived":
        applied.append({**base, "action": "archived", "note_file": result.get("note_file")})
        return f"archived:{target}"
    if result["status"] == "user_file":
        applied.append({**base, "action": "not archived (user file)"})
        return _USER_FILE_REF
    if result["status"] == "moved":
        return _MOVED_REF
    return _NO_EFFECTOR_REF


def _winner_can_archive(winner) -> bool:
    if not isinstance(winner, dict):
        return False
    if winner.get("memory"):
        return True
    return str(winner.get("type") or "") in _ARCHIVING_WINNER_TYPES


def _write_naming_note(row: dict, loser: dict, statement: str) -> str:
    """Write a note naming the possibly stale entry; never archive it."""
    from core.memory.ingest import correction_preamble, is_user_file
    from core.memory.store import get_memory_store

    file_name = str(loser.get("file") or "")
    target = f"{file_name}@{loser.get('epoch')}"
    if is_user_file(file_name):
        return _USER_FILE_REF
    store = get_memory_store()
    if store is None:
        return _NO_EFFECTOR_REF
    preamble = correction_preamble(str(row.get("kind") or "memory_stale"), "dream", f"dream:{row['id'][:12]}")
    result = store.add_entry(
        content=(
            f"{preamble}: {target} may be outdated; it was kept, not archived, because the "
            f"evidence only shows that something changed. {statement[:600]}"
        ),
        file_name=file_name,
        entry_type="note",
        tags=f"correction,{row.get('kind')}",
        source="dream_fix",
        skip_dedup=True,
    )
    if isinstance(result, str) and result.startswith("Error"):
        return _NO_EFFECTOR_REF
    return _NOTED_REF + target
