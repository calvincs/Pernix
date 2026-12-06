"""Pernix — Retention sweeps: age out the transient records the system emits.

Cron runs, post-mortems, canary runs and RLM run
directories all accumulate as a side effect of normal operation. Nothing here
decides *when* to sweep — snooze's activity ladder (Activities 7, 11, 12, 12a,
12c) and maintenance's 24h fallback own the cadence and the watermarks. These
are plain functions with explicit budgets so both callers share one
implementation.

Every function swallows its own errors and reports what it managed to delete;
a retention sweep must never take down the cycle that called it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import settings
from core.pools import run_background
from db import models as db

logger = logging.getLogger("pernix.retention")


# ---------------------------------------------------------------------------
# Distill-before-delete (agent-ergonomics plan, Tier 2.3)
# ---------------------------------------------------------------------------

_DIGEST_FILE = "retention.digested"
_DIGEST_MAX_LINES = 15


def _digest_pruned(label: str, lines: list[str]) -> None:
    """One memory entry recording what a retention sweep erased.

    The rationale "the worker's result already lives in the parent's
    transcript" holds only when the parent actually collected it; when it
    didn't, the transcript retention deletes is the last copy of the work.
    This is the one-line-per-session floor under that: no LLM, one
    skip-dedup entry per sweep, recallable by session id or title. Never
    fatal — a digest failure must not block the prune.
    """
    if not lines:
        return
    try:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if store is None:
            return
        shown = lines[:_DIGEST_MAX_LINES]
        more = f"; +{len(lines) - len(shown)} more" if len(lines) > len(shown) else ""
        content = (
            f"Retention pruned {len(lines)} {label} session(s) on "
            f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}: " + "; ".join(shown) + more
        )
        store.add_entry(
            content=content,
            file_name=_DIGEST_FILE,
            entry_type="note",
            tags="retention",
            source="retention",
            skip_dedup=True,
        )
    except Exception as e:
        logger.warning("Retention digest write failed (prune continues): %s", e)


def _session_digest_line(row: dict) -> str:
    title = " ".join(str(row.get("title") or "untitled").split())[:70]
    last = str(row.get("updated_at") or "")[:10]
    return f"{row.get('id', '?')} \"{title}\" (last active {last})"


# ---------------------------------------------------------------------------
# Cron runs, cron-created sessions, state log
# ---------------------------------------------------------------------------


def prune_cron(
    *,
    max_age_days: int = 30,
    keep_per_job: int = 100,
    session_max_age_days: int = 7,
    state_log_max_age_days: int = 30,
    state_log_keep_per_session: int = 500,
) -> dict[str, int]:
    """Prune cron run rows, cron-created sessions, and the state log.

    State-log retention keeps the N most recent rows per session regardless of
    age (so the last turn of every session stays inspectable) and drops
    anything older than the age cutoff beyond that floor.

    Returns {"runs", "sessions", "state_log"} counts.
    """
    # Digest before delete: cron sessions die at 7 days with no summary
    # backfill — a failed overnight job's transcript was simply gone.
    try:
        doomed = db.list_cron_sessions_before(session_max_age_days)
        _digest_pruned("cron", [_session_digest_line(r) for r in doomed])
    except Exception as e:
        logger.warning("Cron prune digest failed (prune continues): %s", e)
    return {
        "runs": db.prune_cron_runs(max_age_days=max_age_days, keep_per_job=keep_per_job),
        "sessions": db.prune_cron_sessions(max_age_days=session_max_age_days),
        "state_log": db.prune_state_log(
            max_age_days=state_log_max_age_days, keep_per_session=state_log_keep_per_session
        ),
    }


# ---------------------------------------------------------------------------
# Post-mortems
# ---------------------------------------------------------------------------


def prune_post_mortems(retention_days: int | None = None) -> int:
    """Delete synthesized post-mortems older than the retention window.

    Only sweeps rows already processed by synthesis — never touches the
    unsynthesized backlog, so a backlogged run won't lose data. Cheap no-op
    once caught up.
    """
    days = max(int((retention_days if retention_days is not None else settings.post_mortem_retention_days) or 0), 1)
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        deleted = db.delete_old_post_mortems(cutoff_iso)
    except Exception as e:
        logger.warning("Snooze post-mortem cleanup failed: %s", e)
        return 0
    if deleted:
        logger.info("Snooze post-mortem cleanup: deleted %d rows older than %d days", deleted, days)
    return deleted


def prune_notifications(retention_days: int | None = None) -> int:
    """Delete notification rows past the retention window (0 = keep forever).

    The bell is a recent-events surface, not an archive: until v3.1 the
    table had no pruner at all, and idle-loop producers refill it on a
    fixed cadence while it only ever shrank by manual dismiss clicks.
    """
    days = int((retention_days if retention_days is not None else settings.notification_retention_days) or 0)
    if days <= 0:
        return 0
    try:
        deleted = db.prune_notifications(days)
    except Exception as e:
        logger.warning("Notification cleanup failed: %s", e)
        return 0
    if deleted:
        logger.info("Notification cleanup: deleted %d rows older than %d days", deleted, days)
    return deleted


# ---------------------------------------------------------------------------
# Canary runs
# ---------------------------------------------------------------------------


async def prune_canary_runs(retention_days: int | None = None) -> tuple[int, int]:
    """Prune canary_runs rows and stale canary sessions past retention.

    Session prune mirrors the dream-journal pattern (core/dream/journal.py):
    list, filter by type + age, delete. Scoring rows outlive their session only
    inside the retention window — the Canary tab reads canary_runs, never
    the sessions.

    Returns (rows_deleted, sessions_deleted).
    """
    days = max(int((retention_days if retention_days is not None else settings.canary_retention_days) or 0), 1)
    try:
        deleted = await asyncio.to_thread(db.prune_canary_runs, days)
        pruned_sessions = await prune_sessions_of_type("canary", days)
    except Exception as e:
        logger.warning("Snooze canary cleanup failed: %s", e)
        return 0, 0
    if deleted or pruned_sessions:
        logger.info(
            "Snooze canary cleanup: %d run row(s), %d session(s) older than %dd",
            deleted,
            pruned_sessions,
            days,
        )
    return deleted, pruned_sessions


async def prune_sessions_of_type(
    session_type: str,
    retention_days: int,
    *,
    keep: set[str] | None = None,
    digest_label: str | None = None,
) -> int:
    """Delete sessions of one type not updated within the retention window.

    A direct query by type and age — never a window over the newest rows.
    The old loop over list_sessions(500) could not see the oldest sessions
    once the table passed 500 rows (161 outside the window on the live box,
    one journal already past its retention with no way to be pruned).

    With digest_label set, a one-line-per-session summary lands in memory
    before deletion (distill-before-delete). Canary/journal callers pass
    none — synthetic residue earns no memory entry.
    """
    days = max(int(retention_days or 0), 1)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    ids = await asyncio.to_thread(db.list_session_ids_by_type_before, session_type, cutoff)
    pruned = 0
    digest_lines: list[str] = []
    for sid in ids:
        if keep and sid in keep:
            continue
        if digest_label:
            try:
                row = await asyncio.to_thread(db.get_session, sid)
                if row:
                    digest_lines.append(_session_digest_line(row))
            except Exception:
                pass
        try:
            await asyncio.to_thread(db.delete_session, sid)
            pruned += 1
        except Exception as e:
            logger.warning("Retention: could not delete %s session %s: %s", session_type, sid, e)
    if digest_label and pruned:
        await asyncio.to_thread(_digest_pruned, digest_label, digest_lines)
    return pruned


_MANIFEST_RESULT_CHARS = 20_000


def _worker_result_manifest(worker_id: str, workspace: Path) -> dict:
    """Everything worth keeping about one worker, gathered before deletion.

    The old digest kept `id "title" (last active <date>)`. That is enough to
    know a worker existed and nothing at all about what it found — and for a
    worker whose report the parent never collected, the transcript this sweep
    deletes is the only copy there was.

    The result is taken from the same places get_worker_result reads, in the
    same order, so the manifest holds what the parent would have been served.
    The workspace summary file survives a DB delete on its own; the last
    assistant message does not, and that is the case this exists for.
    """
    row = db.get_session(worker_id) or {}
    result, source = "", "none"
    summary = workspace / f".worker_{worker_id[:12]}_summary.md"
    try:
        if summary.exists():
            result, source = summary.read_text(), f"workspace summary ({summary.name})"
    except OSError as e:
        logger.warning("Worker manifest: could not read %s: %s", summary, e)
    if not result:
        try:
            for m in reversed(db.get_messages(worker_id)):
                if m.get("role") == "assistant" and m.get("content"):
                    result, source = m["content"], "final assistant message"
                    break
        except Exception as e:
            logger.warning("Worker manifest: could not read messages for %s: %s", worker_id, e)
    try:
        recent = db.recent_termination_reasons(worker_id, 1)
        term = recent[0] if recent else None
    except Exception:
        term = None
    if len(result) > _MANIFEST_RESULT_CHARS:
        result = (
            result[:_MANIFEST_RESULT_CHARS]
            + f"\n[manifest truncated at {_MANIFEST_RESULT_CHARS:,} of {len(result):,} chars]"
        )
    return {
        "worker_id": worker_id,
        "parent_session_id": row.get("parent_session_id"),
        "title": row.get("title") or "",
        "worker_kind": row.get("worker_kind"),
        "created_at": row.get("created_at"),
        "last_active_at": row.get("updated_at"),
        "termination_reason": term,
        "result": result,
        "result_source": source,
        "archived_at": datetime.now(timezone.utc).isoformat(),
    }


async def prune_worker_sessions(retention_days: int | None = None) -> int:
    """Delete worker TRANSCRIPTS whose work has come to rest.

    The rationale this sweep used to carry — "the worker's result already
    lives in the parent's transcript" — holds exactly when the parent
    collected it, and the sweep had no way of knowing whether it had. So it
    deleted on age: a paused long-research worker, one waiting on an answer,
    and a finished report nobody had read all went at 30 days, and afterwards
    the parent was told the worker "produced no output".

    Age is now a precondition rather than the test.
    ``list_prunable_worker_ids`` answers whether the work reached a resting
    place; this function makes the result durable before the transcript goes,
    and a failed archive cancels that deletion instead of being logged past.
    """
    days = max(int((retention_days if retention_days is not None else settings.worker_session_retention_days) or 0), 1)
    horizon = max(int(getattr(settings, "worker_abandoned_after_days", 180) or 0), days)
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat()
    horizon_cutoff = (now - timedelta(days=horizon)).isoformat()
    workspace = Path(settings.workspace_dir)

    try:
        ids = await asyncio.to_thread(db.list_prunable_worker_ids, cutoff, horizon_cutoff)
    except Exception as e:
        logger.warning("Snooze worker-session cleanup failed: %s", e)
        return 0

    prunable = set(ids)
    pruned = 0
    for sid in ids:
        # delete_session cascades into child sessions, so pruning a lead
        # worker would take a still-paused sub-worker with it — protection
        # that only holds at the top of a tree is not protection.
        try:
            children = await asyncio.to_thread(db.get_worker_sessions, sid)
        except Exception as e:
            logger.warning("Retention: could not list children of worker %s: %s", sid, e)
            continue
        held = [c["id"] for c in children if c["id"] not in prunable]
        if held:
            logger.info("Retention: keeping worker %s — %d child session(s) still held", sid, len(held))
            continue

        try:
            manifest = await asyncio.to_thread(_worker_result_manifest, sid, workspace)
            await asyncio.to_thread(db.upsert_worker_manifest, manifest)
        except Exception as e:
            # Archive failure PREVENTS the prune. The transcript survives to
            # the next sweep; a day of disk costs less than the work does.
            logger.warning("Retention: archiving worker %s failed, keeping its transcript: %s", sid, e)
            continue

        try:
            await asyncio.to_thread(db.delete_session, sid)
            pruned += 1
        except Exception as e:
            logger.warning("Retention: could not delete worker session %s: %s", sid, e)

    if pruned:
        logger.info(
            "Snooze worker cleanup: %d worker transcript(s) archived and deleted (window %dd, horizon %dd)",
            pruned,
            days,
            horizon,
        )
    return pruned


def prune_worker_manifests(retention_days: int | None = None) -> int:
    """Expire result manifests on their own, much longer, window.

    Transcript retention and result retention are different questions: the
    transcript is a debugging artifact measured in megabytes, the manifest is
    the last record of what the work produced. Tying them to one number is
    what made "prune the transcript" mean "lose the finding".
    """
    days = max(int(retention_days if retention_days is not None else settings.worker_result_manifest_retention_days), 1)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        deleted = db.delete_worker_manifests_before(cutoff)
    except Exception as e:
        logger.warning("Worker manifest cleanup failed: %s", e)
        return 0
    if deleted:
        logger.info("Worker manifest cleanup: %d manifest(s) older than %dd", deleted, days)
    return deleted


_TERMINAL_HYPOTHESIS_STATUSES = ("refuted", "expired", "archived", "promoted")


def prune_dream_hypotheses(retention_days: int | None = None) -> int:
    """Dream hypotheses in a terminal status older than
    dream_hypothesis_retention_days. Pending and validated rows are never
    touched — they are work, not residue."""
    days = max(int(retention_days if retention_days is not None else settings.dream_hypothesis_retention_days), 1)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        deleted = db.delete_old_dream_hypotheses(cutoff, _TERMINAL_HYPOTHESIS_STATUSES)
    except Exception as e:
        logger.warning("Snooze dream-hypothesis cleanup failed: %s", e)
        return 0
    if deleted:
        logger.info("Snooze dream cleanup: %d terminal hypothesis row(s) older than %dd", deleted, days)
    return deleted


# ---------------------------------------------------------------------------
# Archive — the sweep that hides a session instead of ending it
# ---------------------------------------------------------------------------


def _archive_sample(rows: list[dict]) -> list[dict]:
    """The first ten rows, trimmed to what a confirmation dialog can show."""
    return [{k: r.get(k) for k in ("id", "title", "updated_at", "space_id")} for r in rows[:10]]


def archive_idle_sessions(
    days: int | None = None,
    *,
    dry_run: bool = False,
    space_id: str | None = None,
) -> dict:
    """Archive ordinary chats idle for longer than ``days``.

    Archiving is not deletion, and this sweep does not inherit the delete
    side's exemptions: every message stays, the session stays searchable,
    and one PATCH puts it back. What it does is take a chat that stopped
    being a live thread a month ago out of a sidebar the user reads daily.

    Pinned sessions are exempt — pinning is the user saying keep this in
    front of me. Space sessions are NOT exempt: the v33 "long-lived by
    contract" rule spares them from every DELETE sweep because losing a
    transcript is irreversible, and nothing here is.

    ``days`` defaults to ``session_archive_idle_days``; 0 or less turns the
    sweep off and returns an empty result. ``space_id`` narrows it to one
    space, which is what a space header's "Archive idle sessions..." runs.
    ``dry_run`` computes exactly the same set and writes nothing, so the
    number in the confirmation is a promise the real run keeps.

    Returns ``{"count", "ids", "sample", "days", "dry_run"}``.
    """
    days = int((days if days is not None else settings.session_archive_idle_days) or 0)
    empty = {"count": 0, "ids": [], "sample": [], "days": days, "dry_run": dry_run}
    if days <= 0:
        return empty
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        rows = db.list_idle_sessions_to_archive(cutoff, space_id)
    except Exception as e:
        logger.warning("Idle-session archive: could not list candidates: %s", e)
        return empty
    if not rows:
        return empty

    ids = [r["id"] for r in rows]
    if not dry_run:
        archived = 0
        for sid in ids:
            try:
                db.set_session_meta(sid, archived=True)
                archived += 1
            except Exception as e:
                logger.warning("Idle-session archive: could not archive %s: %s", sid, e)
        logger.info("Archived %d session(s) idle for more than %dd", archived, days)
    return {"count": len(ids), "ids": ids, "sample": _archive_sample(rows), "days": days, "dry_run": dry_run}


def prune_archived_sessions(days: int | None = None, *, dry_run: bool = False) -> dict:
    """Delete sessions that have been archived for longer than ``days``.

    The one sweep in this file that can end a conversation the user started,
    so it is off by default (``session_delete_archived_days`` = 0) and it
    only ever looks at rows the archive already holds: a session reaches it
    by being archived and then left alone, never by age alone.

    Deletion goes through the manager rather than ``db.delete_session`` so a
    session's workspace summary, RLM artifacts and kernel state go with it —
    the same path the bulk purge takes.

    Returns ``{"count", "ids", "sample", "days", "dry_run"}``.
    """
    days = int((days if days is not None else settings.session_delete_archived_days) or 0)
    empty = {"count": 0, "ids": [], "sample": [], "days": days, "dry_run": dry_run}
    if days <= 0:
        return empty
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        rows = db.list_archived_sessions_before(cutoff)
    except Exception as e:
        logger.warning("Archived-session prune: could not list candidates: %s", e)
        return empty
    if not rows:
        return empty

    ids = [r["id"] for r in rows]
    result = {"count": len(ids), "ids": ids, "sample": _archive_sample(rows), "days": days, "dry_run": dry_run}
    if dry_run:
        return result

    # Distill before delete: past this point the transcript is gone.
    try:
        _digest_pruned("archived", [_session_digest_line(r) for r in rows])
    except Exception as e:
        logger.warning("Archived-session prune digest failed (prune continues): %s", e)

    from sessions.manager import get_manager

    manager = get_manager()
    deleted = 0
    for sid in ids:
        try:
            manager.delete_session(sid)
            deleted += 1
        except Exception as e:
            logger.warning("Archived-session prune: could not delete %s: %s", sid, e)
    if deleted:
        logger.info("Deleted %d session(s) archived for more than %dd", deleted, days)
    result["count"] = deleted
    return result


# ---------------------------------------------------------------------------
# RLM run directories
# ---------------------------------------------------------------------------


async def prune_rlm_runs(retention_days: int | None = None) -> int:
    """Delete RLM run directories + rows older than the retention window.

    The durable output of a run is the tool result already in the session
    transcript; the run dir (staged context copies, trace.jsonl, child.log) is
    debugging residue. Root runs only — nested runs live inside their parent's
    dir and their rows cascade via delete_rlm_run. Running runs are never
    touched (list_rlm_runs_before excludes them).
    """
    days = max(int(retention_days if retention_days is not None else settings.rlm_run_retention_days), 1)
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        stale = db.list_rlm_runs_before(cutoff_iso)
    except Exception as e:
        logger.warning("Snooze RLM cleanup: could not list runs: %s", e)
        return 0
    if not stale:
        return 0

    # Digest before delete: the run row carries the task and the answer
    # preview — enough to re-find or re-derive the work after the trace is
    # gone (the continuation artifacts die with the run dir).
    try:
        lines = []
        for run in stale:
            task = " ".join(str(run.get("task") or "").split())[:80]
            preview = " ".join(str(run.get("answer_preview") or "").split())[:100]
            lines.append(
                f"{run['run_id']} ({run.get('status', '?')}) task \"{task}\"" + (f' → "{preview}"' if preview else "")
            )
        _digest_pruned("RLM run", lines)
    except Exception as e:
        logger.warning("RLM prune digest failed (prune continues): %s", e)

    workspace_dir = Path(settings.workspace_dir)
    deleted = 0
    for run in stale:
        run_id = run["run_id"]
        run_dir = workspace_dir / run["run_dir"]
        try:
            # rmtree is blocking filesystem recursion; keep the loop responsive.
            if run_dir.exists():
                await run_background(shutil.rmtree, run_dir)
            db.delete_rlm_run(run_id)
            # The run's sidebar view session goes with it — it is pure
            # navigation chrome over the (now deleted) trace. Mirror of
            # manager._purge_rlm_artifacts, which handles the other direction
            # (session deleted first).
            if run.get("ui_session_id"):
                db.delete_session(run["ui_session_id"])
            deleted += 1
        except Exception as e:
            logger.warning("Snooze RLM cleanup: error deleting run %s: %s", run_id, e)

    if deleted:
        logger.info("Snooze RLM cleanup: deleted %d old run(s)", deleted)
    return deleted


# ---------------------------------------------------------------------------
# Workspace scratch folder (<workspace>/tmp, the agent's TMPDIR)
# ---------------------------------------------------------------------------


def _newest_mtime(entry: Path, cutoff: float) -> float:
    """Newest lstat mtime of `entry` and, for a real directory, of everything
    under it. Never follows a symlink. Stops early once anything is newer
    than `cutoff` — the answer ("keep it") is already known."""
    newest = entry.lstat().st_mtime
    if newest > cutoff or entry.is_symlink() or not entry.is_dir():
        return newest
    stack = [str(entry)]
    while stack:
        path = stack.pop()
        try:
            with os.scandir(path) as it:
                for child in it:
                    try:
                        st = child.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_mtime > newest:
                        newest = st.st_mtime
                        if newest > cutoff:
                            return newest
                    if child.is_dir(follow_symlinks=False):
                        stack.append(child.path)
        except OSError:
            continue  # vanished or unreadable mid-walk: judge on what was seen
    return newest


def prune_workspace_tmp(retention_days: int | None = None, root: Path | None = None) -> int:
    """Delete top-level entries of the GLOBAL workspace scratch folder whose
    newest mtime (the entry and everything inside it) is older than the
    retention window. 0 days disables it. Returns the number removed.

    Blocking filesystem work: callers run it off the event loop.

    The folder lives in the bind-mounted data dir, so scratch survives every
    rebuild unless something ages it out. Safety: the scratch folder itself
    is never removed; a symlink is unlinked, never followed or descended
    into; each target is re-checked to sit directly inside the folder before
    it is deleted; races and permission errors skip the entry quietly.
    """
    days = int((retention_days if retention_days is not None else settings.workspace_tmp_retention_days) or 0)
    if days <= 0:
        return 0
    if root is None:
        from core.tools.paths import WORKSPACE_TMP_DIRNAME

        root = Path(settings.workspace_dir) / WORKSPACE_TMP_DIRNAME
    root = Path(root)
    try:
        # A symlinked scratch folder points somewhere else entirely: not ours.
        if root.is_symlink() or not root.is_dir():
            return 0
        root = root.resolve()
        names = os.listdir(root)
    except OSError:
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for name in names:
        entry = root / name
        try:
            if _newest_mtime(entry, cutoff) > cutoff:
                continue
            # Containment, checked at delete time: the entry's real parent
            # must be the scratch folder itself.
            if entry.parent.resolve() != root or entry.name in ("", ".", ".."):
                continue
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink()  # a link goes as a link; its target is never touched
            elif entry.resolve().parent == root:
                shutil.rmtree(entry)
            else:
                continue
            removed += 1
        except FileNotFoundError:
            continue  # someone else removed it first
        except OSError as e:
            logger.debug("Scratch sweep skipped %s: %s", entry, e)
            continue
    if removed:
        logger.info(
            "Scratch sweep: removed %d entr%s older than %dd from %s",
            removed,
            "y" if removed == 1 else "ies",
            days,
            root,
        )
    return removed


# ---------------------------------------------------------------------------
# Workspace hygiene (maintenance's daily tier)
# ---------------------------------------------------------------------------
#
# The workspace is the agent's whole disk, and on a long-running box it is
# most of data/: build trees, nested venvs, download caches and session
# kernel snapshots that nothing aged out. These sweeps cover the parts that
# are reproducible by definition. Work products (summaries, spaces, repos)
# are never touched: the size alert is how an owner learns about those.


def _tree_bytes(path: Path) -> int:
    """Apparent size of a tree, lstat-only, never following a link."""
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for child in it:
                    try:
                        st = child.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
                    if child.is_dir(follow_symlinks=False):
                        stack.append(child.path)
        except OSError:
            continue
    return total


def _remove_if_inside(entry: Path, root: Path) -> bool:
    """Delete `entry` only if it really sits inside `root`. A symlink is
    unlinked as a link. Races and permission errors return False."""
    try:
        if entry.is_symlink():
            if entry.parent.resolve().is_relative_to(root):
                entry.unlink()
                return True
            return False
        real = entry.resolve()
        if real == root or not real.is_relative_to(root):
            return False
        if real.is_dir():
            shutil.rmtree(real)
        else:
            real.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.debug("Workspace hygiene skipped %s: %s", entry, e)
        return False


def prune_kernel_snapshots(retention_days: int | None = None, root: Path | None = None) -> int:
    """Delete data/kernels/<session_id>/ dirs nothing has touched for N days.

    A live kernel rewrites its snapshot, so a directory this stale belongs
    to a session that has not run code in a month; the cost of deleting it
    is that the session's next kernel starts empty. 0 disables."""
    days = int((retention_days if retention_days is not None else settings.kernel_snapshot_retention_days) or 0)
    if days <= 0:
        return 0
    if root is None:
        from core.kernel import KERNEL_STATE_ROOT

        root = KERNEL_STATE_ROOT
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        return 0
    root = root.resolve()
    cutoff = time.time() - days * 86400
    removed = 0
    for entry in sorted(root.iterdir()):
        try:
            if _newest_mtime(entry, cutoff) > cutoff:
                continue
        except OSError:
            continue
        if _remove_if_inside(entry, root):
            removed += 1
    if removed:
        logger.info("Kernel snapshot sweep: removed %d older than %dd", removed, days)
    return removed


def _scratch_dir_names() -> list[str]:
    raw = str(getattr(settings, "workspace_scratch_dirs", "") or "")
    names = []
    for part in raw.split(","):
        name = part.strip().strip("/")
        # Top-level names only: a path here could point anywhere.
        if name and "/" not in name and name not in (".", "..") and not name.startswith(".venv"):
            names.append(name)
    return names


def prune_workspace_scratch_dirs(retention_days: int | None = None, workspace: Path | None = None) -> int:
    """The same age-out as the tmp sweep, for the other scratch folders tools
    leave in the workspace (named in workspace_scratch_dirs). 0 disables."""
    days = int((retention_days if retention_days is not None else settings.workspace_scratch_retention_days) or 0)
    if days <= 0:
        return 0
    workspace = Path(workspace if workspace is not None else settings.workspace_dir)
    return sum(prune_workspace_tmp(days, root=workspace / name) for name in _scratch_dir_names())


_VENV_SEARCH_DEPTH = 3


def prune_stale_venvs(retention_days: int | None = None, workspace: Path | None = None) -> int:
    """Delete virtualenvs nested inside workspace projects (``.venv*`` dirs at
    depth 2..3, e.g. summaries/<id>/.venv-diar) unchanged for N days.

    A venv is reproducible from its requirements, and a one-off job's venv
    is routinely gigabytes. The workspace's own ``.venv`` at the top level is
    the agent's interpreter and is never a candidate. 0 disables."""
    days = int((retention_days if retention_days is not None else settings.workspace_stale_venv_days) or 0)
    if days <= 0:
        return 0
    workspace = Path(workspace if workspace is not None else settings.workspace_dir)
    if workspace.is_symlink() or not workspace.is_dir():
        return 0
    workspace = workspace.resolve()
    cutoff = time.time() - days * 86400
    removed = 0
    level = [workspace]
    for depth in range(1, _VENV_SEARCH_DEPTH + 1):
        nxt = []
        for parent in level:
            try:
                children = list(os.scandir(parent))
            except OSError:
                continue
            for child in children:
                if not child.is_dir(follow_symlinks=False):
                    continue
                path = Path(child.path)
                is_venv = child.name.startswith(".venv") and (path / "pyvenv.cfg").exists()
                if is_venv and depth >= 2:
                    try:
                        if _newest_mtime(path, cutoff) <= cutoff and _remove_if_inside(path, workspace):
                            removed += 1
                    except OSError:
                        pass
                elif not is_venv and not child.name.startswith("."):
                    nxt.append(path)
        level = nxt
    if removed:
        logger.info("Stale venv sweep: removed %d nested venv(s) older than %dd", removed, days)
    return removed


# Download caches that refill on demand. Paths are relative to the workspace.
_CAPPED_CACHES = (".cache/pip", ".cache/uv")


def cap_workspace_caches(max_mb: int | None = None, workspace: Path | None = None) -> int:
    """Empty any download cache that has grown past max_mb. Returns bytes
    freed. A cache is all-or-nothing on purpose: pip and uv rebuild a
    missing cache cleanly, and a half-pruned one is theirs to get wrong.
    0 disables."""
    limit = int((max_mb if max_mb is not None else settings.workspace_cache_max_mb) or 0)
    if limit <= 0:
        return 0
    workspace = Path(workspace if workspace is not None else settings.workspace_dir)
    if not workspace.is_dir():
        return 0
    workspace = workspace.resolve()
    freed = 0
    for rel in _CAPPED_CACHES:
        cache = workspace / rel
        if cache.is_symlink() or not cache.is_dir():
            continue
        size = _tree_bytes(cache)
        if size > limit * 1024 * 1024 and _remove_if_inside(cache, workspace):
            freed += size
            logger.info("Cache cap: emptied %s (%d MB > %d MB)", cache, size // (1024 * 1024), limit)
    return freed


def measure_workspace(workspace: Path | None = None) -> int:
    """Total bytes on disk under the workspace (what `du` reports)."""
    workspace = Path(workspace if workspace is not None else settings.workspace_dir)
    return _tree_bytes(workspace) if workspace.is_dir() else 0


WORKSPACE_SIZE_STATE_KEY = "workspace_size"


def workspace_hygiene() -> dict:
    """All of the above, then measure the workspace and raise a notice when it
    passes workspace_alert_gb. The measurement is stored for the Storage tab,
    which must not walk a 40 GB tree on every page load."""
    import json

    result = {
        "kernels": prune_kernel_snapshots(),
        "scratch": prune_workspace_scratch_dirs(),
        "venvs": prune_stale_venvs(),
        "cache_bytes": cap_workspace_caches(),
    }
    size = measure_workspace()
    result["workspace_bytes"] = size
    try:
        db.set_snooze_state(
            WORKSPACE_SIZE_STATE_KEY,
            json.dumps({"bytes": size, "measured_at": time.time(), "last_sweep": dict(result)}),
        )
    except Exception as e:
        logger.debug("Could not store workspace size: %s", e)
    alert_gb = int(getattr(settings, "workspace_alert_gb", 0) or 0)
    if alert_gb > 0 and size > alert_gb * 1024**3:
        from core.notices import notify

        notify(
            "system.workspace_large",
            f"Workspace is {size / 1024**3:.0f} GB",
            f"data/workspace has passed the {alert_gb} GB alert level. "
            "Settings → Storage shows what the automatic sweeps already removed; "
            "the rest is work products to review by hand.",
            dedup_key=f"workspace_large:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        )
        result["alert"] = True
    return result
