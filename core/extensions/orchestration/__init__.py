"""Pernix — Worker management: any chat session can spawn parallel workers.

Workers run in fresh context (Ralph pattern). Each worker gets its own scout.
Communication: parent↔worker only. Worker↔worker forbidden.
Workers cannot spawn sub-workers (enforced by executor via denied_session_types).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from db import models as db

logger = logging.getLogger("pernix.ext.orchestration")

# Lock to make the active-count check + create_session atomic, preventing
# concurrent spawn_worker calls from both passing the limit check before
# either has committed a new session to the DB.
_spawn_lock = threading.Lock()

# Statuses that mean a worker is no longer occupying a slot.
#
# "unknown" is load-bearing: SessionManager.get_status returns it for any
# session no longer resident in memory, and workers are reaped after
# ~1800s idle. Omitting it makes every completed-then-reaped worker count
# as active forever, so a long-lived parent eventually cannot spawn at all.
_WORKER_INACTIVE_STATUSES = frozenset({"idle", "error", "deleted", "unknown"})


_TASK_PREVIEW_CHARS = 1500

# Sibling findings (cross_pollinate). A finding is shared only between workers
# of one spawn batch: the workers a parent spawns in one turn before its next
# await_workers. A worker that finished in an older batch is working on a
# different subtask, and its result is noise to the new ones.
_SIBLING_MAX_PER_RUN = 2  # sibling messages a worker receives per run, at most
_SIBLING_MIN_STAMP_CHARS = 200  # a stamped last reply shorter than this is skipped
_SIBLING_PREVIEW_CHARS = 300

_batch_lock = threading.Lock()
# parent id -> (parent turn id, batch token). In memory on purpose: a restart
# starts new batches, so a worker from before it is never matched by accident.
_open_batches: dict[str, tuple[int, str]] = {}


def _current_batch(parent_id: str, parent=None) -> str:
    """The batch token new workers of this parent join.

    A batch ends when the parent calls await_workers or starts another turn.
    """
    import uuid

    turn = int(getattr(parent, "_turn_id", 0) or 0)
    with _batch_lock:
        _prune_batches_locked(keep=parent_id)
        cur = _open_batches.get(parent_id)
        if cur is None or cur[0] != turn:
            cur = (turn, uuid.uuid4().hex[:12])
            _open_batches[parent_id] = cur
        return cur[1]


def _prune_batches_locked(keep: str) -> None:
    """Drop open batches of parents that no longer exist (deleted sessions).
    Caller holds _batch_lock."""
    for pid in [p for p in _open_batches if p != keep]:
        try:
            gone = db.get_session(pid) is None
        except Exception:
            gone = False
        if gone:
            _open_batches.pop(pid, None)


def _close_batch(parent_id: str) -> None:
    """End the open batch: workers spawned after this start a new one."""
    with _batch_lock:
        _open_batches.pop(parent_id, None)


# parent id -> worker ids created but not yet started. Mutated only under
# _spawn_lock. A new worker sits in IDLE_READY ("idle") until its first
# prompt runs, and reaches parent.worker_ids only through a call queued on
# the event loop, so a burst of spawns in one round saw none of its own
# workers and let one past max_concurrent_workers.
_reserved: dict[str, set[str]] = {}


def _release_reservation(parent_id: str, worker_id: str) -> None:
    with _spawn_lock:
        held = _reserved.get(parent_id)
        if held is not None:
            held.discard(worker_id)
            if not held:
                _reserved.pop(parent_id, None)


def _prune_reservations_locked(keep: str) -> None:
    """Drop reservations of parents that no longer exist. Caller holds _spawn_lock."""
    for pid in [p for p in _reserved if p != keep]:
        try:
            gone = db.get_session(pid) is None
        except Exception:
            gone = False
        if gone:
            _reserved.pop(pid, None)


def _worker_occupies_slot(manager, wid: str) -> bool:
    """True when a resident worker holds a slot.

    Any state but IDLE_READY holds one: a worker parked on a user answer or
    on its own workers still has a run to finish. IDLE_READY holds one only
    before the first turn starts. A non-resident ("unknown") worker was
    reaped or never loaded and holds none; counting it would block a
    long-lived parent forever.
    """
    w = manager.get(wid)
    if w is None:
        return False
    try:
        from sessions import state_v2 as sv2

        state = sv2._current_state(w)
        if state is not sv2.SessionStateV2.IDLE_READY:
            return True
    except Exception:
        return manager.get_status(wid).get("status") not in _WORKER_INACTIVE_STATUSES
    return (
        int(getattr(w, "_turn_id", 0) or 0) == 0
        and not getattr(w, "error", None)
        and not getattr(w, "termination_reason", None)
    )


def _count_active_workers(manager, parent) -> int:
    """Workers of `parent` still occupying a slot.

    Single definition shared by both spawn gates below. They used to carry
    separate inline tuples that disagreed about "unknown", so the capacity
    warning and the max_concurrent_workers limit counted different things.
    Reserved workers (created, not yet started) always count.
    """
    reserved = set(_reserved.get(getattr(parent, "session_id", ""), set()))
    ids = set(parent.worker_ids) | reserved
    return sum(1 for wid in ids if wid in reserved or _worker_occupies_slot(manager, wid))


def spawn_worker(
    task_description: str,
    title: str = "",
    model: str = "",
    kind: str = "",
    auto_resume_parent: bool = False,
    model_reason: str = "",
    _context: dict | None = None,
) -> str:
    """Spawn a worker session for a subtask. Returns worker session ID.

    model_reason (capability | stuck | user_request) is required for a paid
    model when paid_worker_requires_reason is on; the routing policy checks
    it against facts the harness already has. Nothing waits on a person.

    If model is specified, the worker runs on that model instead of the default.
    Useful for delegating to specialized models (e.g. vision, code).

    kind selects a typed worker bundle (role instructions, exclusive tool
    allowlist, default model, verification criteria) — see kinds.py. An
    explicit `model` argument overrides the kind's default model.

    auto_resume_parent: if True, this worker is added to the parent's watch-set
    so the parent auto-resumes when all watched workers complete. Use together
    with await_workers(suspend=True) to suspend the parent until results arrive.
    """
    ctx = _context or {}
    parent_id = ctx.get("session_id", "")
    if not parent_id:
        return "Error: No parent session context"

    # Resolve the kind FIRST — an unknown kind must fail before any session
    # exists, with the valid names in the error so the model can self-correct
    # in the same round.
    from core.extensions.orchestration import kinds as _kinds

    worker_kind = None
    if kind:
        worker_kind = _kinds.resolve_kind(kind)
        if worker_kind is None:
            return f"Error: Unknown worker kind '{kind}'. Valid kinds: {', '.join(_kinds.list_kind_names())}."
        if not model:
            model = _kinds.resolve_kind_model(worker_kind)

    from sessions.manager import get_manager

    manager = get_manager()

    # State precondition: spawning is only legal during an active agent
    # turn (PROCESSING). Any other state (AWAITING_WORKERS, FINALIZING,
    # IDLE_READY) means the spawn is racing the parent's lifecycle and
    # the new worker would land in an inconsistent watch-set.
    parent = manager.get(parent_id)
    if parent:
        from sessions import state_v2 as sv2

        parent_state = sv2._current_state(parent)
        if parent_state is not sv2.SessionStateV2.PROCESSING:
            return (
                f"Error: Cannot spawn worker — parent is in state "
                f"{parent_state.value}, not processing. spawn_worker can "
                "only be called from inside an active agent turn."
            )

    # Warn if LLM slots are saturated (check before creating session)
    if parent:
        try:
            from core.llm.client import _get_semaphore_stats

            stats = _get_semaphore_stats()
            active_workers = _count_active_workers(manager, parent)
            if active_workers >= stats["capacity"]:
                return (
                    f"Warning: {active_workers} worker(s) already active but only "
                    f"{stats['capacity']} LLM slot(s) available. Additional workers will "
                    f"queue and likely timeout. Await current workers first, or spawn fewer."
                )
        except Exception:
            pass

    # Resolve and validate model before creating the session so we can return
    # early on error without creating an orphaned session.
    if model:
        try:
            from core.llm.client import get_llm_client

            client = get_llm_client()
            registry = client.router.registry
            resolved = registry.resolve_model_id(model)
            if resolved != model:
                logger.info("Worker model '%s' resolved to '%s'", model, resolved)
                model = resolved
            # Verify provider routing won't send to wrong backend
            provider = registry.resolve_provider(model)
            if provider == "ollama" and "/" not in model:
                # Bare name routed to Ollama — check if Ollama actually has it
                info = registry.get_model_info(model)
                if not info and not getattr(settings, "ollama_chat_enabled", True):
                    known = ", ".join(sorted(m.id for m in registry.all_models())[:30])
                    return (
                        f"Error: Model '{model}' is not available. Leave `model` empty to use the "
                        f"default model, or pick one of: {known}."
                    )
                if not info:
                    return (
                        f"Error: Model '{model}' not found in Ollama or OpenRouter. "
                        f"Use the fully-qualified name (e.g. 'x-ai/grok-2' for OpenRouter)."
                    )
        except Exception as e:
            logger.warning("Could not validate worker model '%s': %s", model, e)

    # A paid model needs a reason the harness can check — before any session
    # exists, so a refusal costs one round and leaves nothing behind.
    refusal = _paid_model_refusal(model, model_reason, parent_id, task_description)
    if refusal:
        return refusal

    # Enforce limit atomically — count-check + create_session under a lock so
    # two concurrent spawn_worker calls can't both pass before either commits.
    worker_title = title or task_description[:50]
    with _spawn_lock:
        parent = manager.get(parent_id)
        if parent:
            active_count = _count_active_workers(manager, parent)
            if active_count >= settings.max_concurrent_workers:
                return f"Error: Max active workers ({settings.max_concurrent_workers}) reached. Wait for running workers to complete. A worker you just cancelled counts until it has stopped, so try again in a moment."

        # Create session inside the lock to atomically reserve the slot.
        # Workers inherit the parent's space (v33): space_id is persisted so
        # rehydration keeps membership, and create_session derives the
        # workspace_home — the worker writes in the space folder, compiles
        # space directives, routes memory to the space, shares its kernel.
        worker_id = manager.create_session(
            title=worker_title,
            system_prompt="",
            session_type="worker",
            parent_session_id=parent_id,
            space_id=getattr(parent, "space_id", None) if parent else None,
        )
        _prune_reservations_locked(keep=parent_id)
        _reserved.setdefault(parent_id, set()).add(worker_id)

    # The reservation is held until the worker's first prompt() settles
    # (_start releases it). Anything that raises before _start is scheduled
    # would otherwise keep the slot for as long as the parent lives.
    handed_off = False
    try:
        # Open this worker's first run BEFORE the charter is written: the charter
        # has to name the exact path the record will later be read from, or the
        # worker writes its report where nobody looks (H08). workspace_home is the
        # space folder its own relative writes resolve into.
        from core.extensions.orchestration import report as _report

        _worker_home = getattr(manager.get(worker_id), "workspace_home", None)
        _run = _report.begin_run(
            worker_id,
            workspace_home=_worker_home,
            reason="spawn",
            batch=_current_batch(parent_id, parent),
        )
        summary_file = _run["report_name"]
        system_prompt = (
            f"You are a focused worker agent. Your task:\n{task_description}\n\n"
            "Complete the task using tools as needed.\n"
            f"When done, write your report to {_run['report_path']} — the bare name "
            f"{summary_file} resolves there from your own file tools. That file is "
            "what your parent reads back; nothing else you write is collected.\n"
        )
        if worker_kind is not None:
            system_prompt += _kinds.kind_charter_block(worker_kind)
        if model:
            system_prompt += f"\nYou are running on model: {model}\n"

        # ARC-3 sweep finding #1: across nine solver workers, repl use was ZERO —
        # parents' "run script X" handoffs read as bash work, and every worker
        # paid the cold-start tax the kernel exists to remove. The steering the
        # main session gets from scout now rides the worker charter too.
        if settings.session_kernel_enabled:
            system_prompt += (
                "\nIf your task drives a live or stateful environment, or builds "
                "up state across steps (game engines, simulations, incremental "
                "computation), hold the live objects in your persistent repl "
                "kernel — variables survive across rounds and turns — and use "
                "bash only for one-shot commands and heavy subprocess compute.\n"
            )

        # Attachment visibility: workers CAN read attachment bytes from the shared
        # workspace (file_read / bash), but images are only auto-inlined as vision
        # blocks when the worker runs on a vision-capable model. If the parent's
        # last user message has image attachments and no model_override was set,
        # tell the worker what's available and how to access it.
        try:
            import re as _re

            parent_msgs = db.get_messages(parent_id)
            last_user = next(
                (m for m in reversed(parent_msgs) if m.get("role") == "user"),
                None,
            )
            if last_user:
                attached = _re.findall(
                    r"\[attached:\s*([^\]\s]+(?:\s+[^\]]*)?)\]",
                    last_user.get("content", "") or "",
                )
                if attached:
                    names = ", ".join(n.split()[0].rstrip(",") for n in attached)
                    if model:
                        system_prompt += (
                            f"\nParent attachments available in workspace: {names}. "
                            "Images are inlined for you if your model supports vision; "
                            "otherwise use file_read or call_model(image_path=...).\n"
                        )
                    else:
                        system_prompt += (
                            f"\nParent attachments available in workspace: {names}. "
                            "You inherit the default model, which may not support vision. "
                            "To analyze images inline, re-spawn with model=<vision-capable>; "
                            "otherwise use file_read for bytes or call_model(image_path=...) for analysis.\n"
                        )
        except Exception as _e:
            logger.debug("worker attachment hint skipped: %s", _e)
        # Persist kind + model on the row (migration v31) so a rehydrated worker
        # (server restart, idle reap, resume_worker) keeps its identity — the
        # in-memory fields below die with the process.
        db.update_session(
            worker_id,
            system_prompt=system_prompt,
            worker_kind=(worker_kind.name if worker_kind is not None else None),
            model_override=(model or None),
        )

        # Set model override on worker session if specified. The "not yet done"
        # gate is now implicit in v2 — a freshly-created worker is in IDLE_READY
        # but has never run; check_workers/await_workers use the existence of
        # state_log rows (or its absence + last_activity_time) to distinguish
        # "never ran" from "ran and settled."
        worker_session = manager.get(worker_id)
        if worker_session and model:
            worker_session.model_override = model
        # Kind allowlist: EXCLUSIVE, enforced by the schema builder and the
        # executor — the same two-point enforcement as scheduled-job charters.
        if worker_session is not None and worker_kind is not None and worker_kind.tool_allowlist:
            worker_session.tool_allowlist = frozenset(worker_kind.tool_allowlist)
        # Workers inherit the parent's live goal for token_usage stamping
        # (plan 3b): a goal's budget must see fan-out spend, and workers bill
        # to their own session_id — the flat goal_id SUM is what unifies them.
        if worker_session is not None:
            parent_session = manager.get(parent_id)
            worker_session.active_goal_id = getattr(parent_session, "active_goal_id", None)

        # Resolve event loop before any threadsafe operations.
        ctx = _context or {}
        loop = ctx.get("_loop")
        if not loop:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                _release_reservation(parent_id, worker_id)
                return "Error: Cannot spawn worker — no event loop available. Ensure the tool executor passes _loop in context."

        if parent:
            # Dispatch append to event loop so worker_ids is only mutated on the
            # event loop thread — prevents RuntimeError from concurrent iteration.
            loop.call_soon_threadsafe(parent.worker_ids.append, worker_id)
            if auto_resume_parent:

                def _add_watched_and_persist():
                    parent._watched_worker_ids.add(worker_id)
                    manager._persist_watched(parent)

                loop.call_soon_threadsafe(_add_watched_and_persist)

            # Extend the orchestrator's LLM budget. The base llm_session_timeout
            # is a wall-clock guard; for a parent that spawns workers and waits
            # on them, the wall-clock is dominated by the children, not the
            # parent's own LLM work. Without this, orchestrators built from
            # spawn_worker + await_workers (cron jobs, agent-driven fan-out)
            # hit LLMSessionTimeoutError mid-flight and the
            # synthesis turn dies on the first scout/agent acquire — the
            # bc6e9824/cdbf08c5/8b6345bf cron failures.
            try:
                from core.llm.client import extend_session_budget as _extend

                base = float(settings.llm_session_timeout) if settings.llm_session_timeout > 0 else 0.0
                if base > 0:
                    # +1 for this spawn (worker_ids append is queued, not yet
                    # visible) + 1 for the synthesis/reconciliation turn after
                    # workers report back. Each unit = one base_timeout.
                    worker_count = len(parent.worker_ids) + 1
                    extension = min((worker_count + 1) * base, 24 * 3600.0)
                    _extend(parent_id, extension)
            except Exception as _ext_err:
                logger.debug("spawn_worker: failed to extend parent budget: %s", _ext_err)

        async def _start():
            try:
                await manager.prompt(worker_id, task_description)
            except Exception as e:
                # Spawn-time failure: manager.prompt raised before the worker
                # ever reached PROCESSING/IDLE_READY. The state-machine path
                # that calls _on_watched_worker_done will never fire, so a
                # parent waiting on this single worker would deadlock. Clean
                # up the watch-set and emit a failure event so resume can
                # happen via _on_watched_worker_done's stale-purge or directly.
                logger.error("Worker %s failed to start: %s", worker_id, e, exc_info=True)
                try:
                    w = manager.get(worker_id)
                    if w is not None:
                        w.error = str(e)
                        w.termination_reason = "error"
                    parent_obj = manager.get(parent_id) if parent_id else None
                    manager.emit(
                        parent_id,
                        {
                            "type": "worker.failed",
                            "worker_id": worker_id,
                            "error": str(e),
                        },
                    )
                    if parent_obj is not None and worker_id in parent_obj._watched_worker_ids:
                        parent_obj._watched_worker_ids.discard(worker_id)
                        manager._persist_watched(parent_obj)
                        if not parent_obj._watched_worker_ids:
                            await manager._resume_from_workers(parent_obj)
                except Exception as _cleanup:
                    logger.error("Worker spawn-fail cleanup error for %s: %s", worker_id, _cleanup)
            finally:
                _release_reservation(parent_id, worker_id)

        asyncio.run_coroutine_threadsafe(_start(), loop)
        handed_off = True
    finally:
        if not handed_off:
            _release_reservation(parent_id, worker_id)

    # Emit event to parent — include effective model + kind so the UI can display them
    _effective_model = model or settings.llm_model
    manager.emit(
        parent_id,
        {
            "type": "worker.started",
            "worker_id": worker_id,
            "title": worker_title,
            "model": _effective_model,
            "kind": worker_kind.name if worker_kind is not None else "",
        },
    )

    _kind_note = f" [{worker_kind.name}]" if worker_kind is not None else ""
    _model_note = f" on {model}{_price_note(model)}" if model else ""
    # Steered here because this is the moment a model polls too early. A result
    # asked for now can only say "not ready".
    return (
        f'Worker spawned: {worker_id} — "{worker_title}"{_kind_note}{_model_note}. It has no result yet. '
        "Spawn any other workers you need, then call await_workers."
    )


def _worker_model_is_paid(model: str) -> bool:
    """True when `model` is billed per token. The catalog's `paid` flag when
    it has one; otherwise anything not served by a self-hosted server. An
    error answers False: this check must never block a spawn on its own
    failure."""
    if not model:
        return False
    try:
        from core.llm.pricing import paid_status as _paid_status
    except ImportError:
        _paid_status = None
    try:
        if _paid_status is not None:
            # A model the catalog cannot resolve is "could not validate",
            # never "paid": spawn already proceeds on that path.
            return bool(_paid_status(model))
        from core.llm.client import get_llm_client

        client = get_llm_client()
        info = client.router.registry.get_model_info(model)
        paid = getattr(info, "paid", None)
        if paid is not None:
            return bool(paid)
        return not client.is_self_hosted(model)
    except Exception as e:  # noqa: BLE001
        logger.debug("paid-model lookup failed for %s: %s", model, e)
        return False


def _paid_model_refusal(model: str, model_reason: str, parent_id: str, task_description: str) -> str:
    """An "Error: ..." for a paid worker model the routing policy refuses,
    else "". No check when the setting is off, the model is local, or the
    policy module is not installed."""
    if not model or not getattr(settings, "paid_worker_requires_reason", True):
        return ""
    if not _worker_model_is_paid(model):
        return ""
    try:
        from core.llm import routing_policy as _policy
    except ImportError:
        return ""
    try:
        ok, text = _policy.check_worker_model(model, (model_reason or "").strip(), parent_id, task_description)
    except Exception as e:  # noqa: BLE001 — a broken policy must not stop work
        logger.warning("routing policy check failed for %s: %s", model, e)
        return ""
    if ok:
        return ""
    return f"Error: worker not spawned. {text or 'A paid model needs a model_reason the policy accepts.'}"


def _price_note(model: str) -> str:
    """' ($in / $out per 1M tokens)' when a price is known, else ''."""
    try:
        from core.llm.pricing import price_for
    except ImportError:
        return ""
    try:
        price = price_for(model)
    except Exception:  # noqa: BLE001
        return ""
    if not price:
        return ""
    p_in, p_out = price.get("in"), price.get("out")
    if p_in is None or p_out is None:
        return ""
    if not p_in and not p_out:
        return " (local, free)"
    return f" (${float(p_in):.2f} in / ${float(p_out):.2f} out per 1M tokens)"


def _worker_has_output(wid: str) -> bool:
    """Check if a worker produced assistant messages."""
    messages = db.get_messages(wid)
    return any(m["role"] == "assistant" and m.get("content") for m in messages)


# How a run that left no written result ended, in words a parent can act on.
_END_PHRASES = {
    "cancelled": "was CANCELLED (stopped by the user or by its parent) — it did not fail",
    "round_ceiling": "hit its round limit",
    "budget_exhausted": "ran out of its time or token budget",
    "reasoning_cap": "spent its whole output budget on reasoning, twice, and wrote no answer",
    "stuck_loop": "was stopped as stuck in a loop",
    "compaction_failed": "ended when its context could not be compacted",
    "scout_error": "ended on a planning error",
    "error": "ended on an error",
}
_FILE_WRITERS = ("file_write", "file_edit", "multiedit")
# Run endings after which get_worker_result lists the files a worker wrote.
_STOPPED_REASONS = ("cancelled", "reasoning_cap")


def _work_evidence(wid: str) -> dict:
    """What a worker DID, read from its tool calls: how many it made, the
    progress notes it sent its parent, the files it wrote.

    "Output" used to mean one thing — an assistant message with text in it. A
    worker on a model that puts nothing but tool calls in its replies made 58
    of them, cleared three stages of its task, sent two progress notes and
    wrote 35 files; then its turn was cancelled from the UI, and its parent
    was told it "produced NO OUTPUT" and "finished with no output". The parent
    took that for a failure, threw away the worker's working driver and
    rebuilt it four times (2026-11-18). No text is not no work.
    """
    calls = 0
    notes: list[str] = []
    files: list[str] = []
    try:
        messages = db.get_messages(wid)
    except Exception:
        messages = []
    for m in messages:
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        raw = m["tool_calls"]
        try:
            tcs = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        for tc in tcs if isinstance(tcs, list) else []:
            if not isinstance(tc, dict):
                continue
            calls += 1
            name = tc.get("name") or ""
            args = tc.get("arguments")
            try:
                args = json.loads(args) if isinstance(args, str) else args
            except (ValueError, TypeError):
                args = None
            if not isinstance(args, dict):
                continue
            if name == "use_tool" and isinstance(args.get("arguments"), dict):
                name, args = str(args.get("name") or ""), args["arguments"]
            if name == "notify_parent":
                note = str(args.get("message") or args.get("findings_summary") or "").strip()
                if note:
                    notes.append(note)
            elif name in _FILE_WRITERS:
                path = str(args.get("path") or args.get("file_path") or "").strip()
                if path and path not in files:
                    files.append(path)
    return {"calls": calls, "notes": notes, "files": files}


_WRITTEN_FILES_CAP = 20


def written_files(wid: str, *, since_msg_id: int | None = None) -> tuple[list[str], int]:
    """(paths, total) of files this worker wrote with a file tool that did not
    fail, in this run only (rows above the run boundary), first write first.

    Paths under the worker's workspace are shown relative to it. Capped at
    _WRITTEN_FILES_CAP; `total` says how many there were. A stamp or result
    that names the files lets the parent read the work instead of redoing it.
    """
    if since_msg_id is None:
        try:
            from core.extensions.orchestration import report as _report

            since_msg_id = _report.run_boundary(wid) or 0
        except Exception:
            since_msg_id = 0
    try:
        messages = db.get_messages(wid)
    except Exception:
        return [], 0
    results: dict[str, str] = {}
    for m in messages:
        if m.get("role") == "tool" and m.get("tool_call_id"):
            results[str(m["tool_call_id"])] = str(m.get("content") or "")
    roots: list[str] = []
    try:
        row = db.get_session(wid) or {}
        from core.extensions.orchestration import report as _report

        run = _report.load_run(wid) or {}
        if run.get("report_path"):
            roots.append(str(Path(run["report_path"]).parent))
        if row.get("workspace_home"):
            roots.append(str(row["workspace_home"]))
    except Exception:
        pass
    roots.append(str(settings.workspace_dir))
    roots = [r.rstrip("/") + "/" for r in roots if r]

    files: list[str] = []
    for m in messages:
        if m.get("role") != "assistant" or not m.get("tool_calls"):
            continue
        if int(m.get("id") or 0) <= since_msg_id:
            continue
        raw = m["tool_calls"]
        try:
            tcs = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        for tc in tcs if isinstance(tcs, list) else []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = fn.get("name") or tc.get("name") or ""
            args = fn.get("arguments") if fn else tc.get("arguments")
            try:
                args = json.loads(args) if isinstance(args, str) else args
            except (ValueError, TypeError):
                args = None
            if not isinstance(args, dict):
                continue
            if name == "use_tool" and isinstance(args.get("arguments"), dict):
                name, args = str(args.get("name") or ""), args["arguments"]
            if name not in _FILE_WRITERS:
                continue
            outcome = results.get(str(tc.get("id") or ""))
            if outcome is None or outcome.lstrip().startswith("Error"):
                continue  # never returned, or failed: nothing was written
            path = str(args.get("path") or args.get("file_path") or "").strip()
            for root in roots:
                if path.startswith(root):
                    path = path[len(root) :]
                    break
            if path and path not in files:
                files.append(path)
    return files[:_WRITTEN_FILES_CAP], len(files)


def written_files_block(wid: str) -> str:
    """'Files this worker wrote:' lines, or "" when it wrote none."""
    try:
        files, total = written_files(wid)
    except Exception as e:  # noqa: BLE001 — a listing must never break a report
        logger.debug("written files lookup failed for %s: %s", wid, e)
        return ""
    if not files:
        return ""
    lines = ["Files this worker wrote:"] + [f"- {f}" for f in files]
    if total > len(files):
        lines.append(f"(+{total - len(files)} more)")
    return "\n".join(lines) + "\n"


def _silent_end(wid: str, term_reason: str | None = None) -> tuple[str, dict]:
    """(kind, evidence) for a finished worker with no written result.

    kind is "cancelled" (someone stopped it), "worked" (it made tool calls but
    wrote no result) or "empty" (nothing at all).
    """
    evidence = _work_evidence(wid)
    if term_reason is None:
        term_reason, _ = worker_termination_reason(wid)
    evidence["reason"] = term_reason or ""
    if term_reason == "cancelled":
        return "cancelled", evidence
    return ("worked" if evidence["calls"] else "empty"), evidence


def _evidence_counts(evidence: dict) -> str:
    parts = [f"{evidence['calls']} tool call(s)"]
    if evidence["notes"]:
        parts.append(f"{len(evidence['notes'])} progress note(s)")
    if evidence["files"]:
        parts.append(f"{len(evidence['files'])} file(s) written")
    return ", ".join(parts)


def _silent_end_report(worker_id: str, kind: str, evidence: dict) -> str:
    """get_worker_result's answer for a worker that left no written result."""
    wid = worker_id[:8]
    phrase = _END_PHRASES.get(evidence.get("reason") or "", "")
    if kind == "cancelled":
        head = f"Worker {wid} {_END_PHRASES['cancelled']}. It wrote no final result because it was stopped mid-work."
    elif phrase:
        head = f"Worker {wid} {phrase} before it wrote a final result."
    else:
        head = f"Worker {wid} ended without writing a final result."
    lines = [head, f"What it did before that: {_evidence_counts(evidence)}."]
    if evidence["notes"]:
        lines.append("Its last progress notes to you (already in your history):")
        lines.extend(f"- {n[:400]}" for n in evidence["notes"][-3:])
    if evidence["files"]:
        shown = evidence["files"][-12:]
        lines.append("Files it wrote (read these before redoing anything): " + ", ".join(shown))
        if len(evidence["files"]) > len(shown):
            lines.append(f"(+{len(evidence['files']) - len(shown)} earlier file(s))")
    lines.append(
        "Its work is NOT lost and nothing here says its approach was wrong. To continue from where it "
        "stopped, call resume_worker. get_worker_transcript shows its last steps."
    )
    task = next((m.get("content", "") for m in db.get_messages(worker_id) if m["role"] == "user"), "")
    if task:
        lines.append(f"Original task: {task[:_TASK_PREVIEW_CHARS]}")
    return "\n".join(lines)


def _worker_has_live_process(w) -> bool:
    """True when the worker still has a subprocess of its own running."""
    if w is None:
        return False
    try:
        return any(proc is not None and proc.poll() is None for proc in w.all_processes())
    except Exception:
        return False


def _slot_wait_seconds(sid: str) -> float:
    """Seconds this session has been queued for an LLM slot, 0.0 when it is
    not queued (or the scheduler cannot say)."""
    try:
        from core.llm.client import slot_wait_seconds
    except ImportError:
        return 0.0
    try:
        return float(slot_wait_seconds(sid) or 0.0)
    except Exception:
        return 0.0


def _worker_idle_seconds(w) -> int:
    """Seconds since the worker last showed activity — 0 while one of its own
    subprocesses is still running.

    last_activity_time only moves on harness events (tool call start/finish,
    stream chunks), so a worker that handed a 20-minute build or solve to bash
    looked idle for the entire time it was working: check_workers reported
    "idle 900s" and await_workers' stall test abandoned the wave (field case,
    session 3dc5a307d751). A live child process is activity.
    """
    if w is None:
        return 0
    if _worker_has_live_process(w):
        return 0
    # Queued for an LLM slot is waiting on the harness, not silence: the
    # stall test must not abandon a worker the scheduler has not served.
    if _slot_wait_seconds(getattr(w, "session_id", "")) > 0:
        return 0
    try:
        return int(w.idle_seconds)
    except Exception:
        return 0


# A worker counts as slow on its model when it waits this long with nothing
# back, or when its replies so far took this long each on average.
_SLOW_MODEL_WAIT_S = 180
_SLOW_MODEL_PER_REPLY_S = 300


def _model_progress(wid: str, worker_obj, row: dict | None, idle: int) -> list[str]:
    """Status parts that say how a running worker is doing with its model.

    "processing | idle 322s" did not say why. Three workers ran on a model
    that needed about 20 minutes per reply; the parent could not see that,
    waited 36 minutes on them and got nothing. The line now names a model the
    parent chose, counts the replies, and says what to do when the model is
    too slow.
    """
    parts: list[str] = []
    try:
        model = (getattr(worker_obj, "model_override", None) or (row or {}).get("model_override") or "").strip()
        replies = sum(1 for m in db.get_messages(wid) if m.get("role") == "assistant")
        created = (row or {}).get("created_at") or ""
        age = 0
        if created:
            from datetime import datetime, timezone

            age = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(created)).total_seconds()))
        if model:
            parts.append(f"model {model}")
        parts.append(f"{replies} model repl{'y' if replies == 1 else 'ies'} in {age}s")
        # A worker queued for an LLM slot is not slow on its model: telling
        # the parent to cancel it as a SLOW MODEL killed work the scheduler
        # simply had not reached yet.
        wait = _slot_wait_seconds(wid)
        if wait > 1:
            parts.append(f"waiting for an LLM slot for {int(wait)}s")
        parts.extend(_turn_progress(wid, worker_obj))
        if worker_obj is not None and _worker_has_live_process(worker_obj):
            return parts
        if wait > 1:
            return parts
        slow = (replies == 0 and idle >= _SLOW_MODEL_WAIT_S) or (
            replies > 0 and idle >= _SLOW_MODEL_WAIT_S and age / replies >= _SLOW_MODEL_PER_REPLY_S
        )
        if slow and model:
            parts.append(
                f"SLOW MODEL: '{model}' is too slow for this worker. More waiting will not help. "
                "Call cancel_worker, then spawn it again without `model`, or do this part yourself"
            )
        elif slow:
            parts.append("no reply from the model for a long time; check it with get_worker_transcript")
    except Exception as e:  # noqa: BLE001 — a status line must never fail the check
        logger.debug("worker model progress skipped for %s: %s", wid, e)
    return parts


def _turn_progress(wid: str, worker_obj) -> list[str]:
    """`round k/cap`, the tool running now with its elapsed seconds, and the
    last tool timeout, for a worker mid-turn.

    "processing | idle 40s" did not say whether a worker was on round 3 or
    round 290, or that it had sat in one bash call for ten minutes. Read from
    its own rows and its event buffer; nothing here is new state.
    """
    parts: list[str] = []
    if worker_obj is None:
        return parts
    try:
        root = int(getattr(worker_obj, "current_turn_user_msg_id", 0) or 0)
        if root:
            rounds = sum(
                1 for m in db.get_messages(wid) if m.get("role") == "assistant" and int(m.get("id") or 0) > root
            )
            parts.append(f"round {rounds}/{settings.max_tool_rounds}")
        lock = getattr(worker_obj, "_event_lock", None)
        if lock is not None:
            with lock:
                events = list(worker_obj.events)[-300:]
        else:
            events = list(getattr(worker_obj, "events", []))[-300:]
        finished: dict[str, int] = {}
        running: list[tuple[str, object]] = []
        timeout_note = ""
        # Newest first. A tool is running when its start has no result after
        # it and no model call came since; the scan ends at the turn's start.
        # tool.call events land only when the whole round returns, so every
        # unresolved start of the round is listed: naming the first one said
        # "running grep for 214s" while rlm_process did the work.
        past_model_call = False
        for ev in reversed(events):
            kind = ev.get("type")
            name = ev.get("name") or "?"
            if kind == "turn.complete":
                break
            if kind == "stream.done":
                past_model_call = True
            elif kind == "tool.call":
                finished[name] = finished.get(name, 0) + 1
                result = str(ev.get("result") or "")
                if not timeout_note and result.startswith("Error: Tool ") and " timed out after " in result:
                    timeout_note = "last tool timeout: " + result[len("Error: Tool ") :].split("\n", 1)[0][:80]
            elif kind == "tool.start" and not past_model_call:
                if finished.get(name):
                    finished[name] -= 1
                else:
                    running.append((name, ev.get("timestamp")))
        if running:
            running.reverse()  # call order
            stamps = [float(ts) for _n, ts in running if ts]
            elapsed = f" for {int(time.time() - min(stamps))}s" if stamps else ""
            names = [n for n, _ts in running]
            if len(names) == 1:
                parts.append(f"running {names[0]}{elapsed}")
            else:
                parts.append(
                    f"round of {len(names)} tools running{elapsed}: {', '.join(names)} "
                    "(results are reported when the whole round ends)"
                )
            if "rlm_process" in names:
                rlm = _rlm_run_progress(wid)
                if rlm:
                    parts.append(rlm)
        if timeout_note:
            parts.append(timeout_note)
    except Exception as e:  # noqa: BLE001 — a status line must never fail the check
        logger.debug("worker turn progress skipped for %s: %s", wid, e)
    return parts


def _rlm_run_progress(wid: str) -> str:
    """ "rlm_process run <id>: iteration k, n sub-calls" for the session's
    newest running RLM run, or ""."""
    try:
        for run in db.list_rlm_runs(session_id=wid, limit=5):
            if run.get("status") == "running":
                return (
                    f"rlm_process run {str(run.get('run_id') or '?')[:12]}: "
                    f"iteration {int(run.get('iterations') or 0)}, {int(run.get('subcalls') or 0)} sub-calls"
                )
    except Exception as e:  # noqa: BLE001 — a status line must never fail the check
        logger.debug("rlm run progress skipped for %s: %s", wid, e)
    return ""


def check_workers(_context: dict | None = None, _filter_ids: list | None = None) -> str:
    """Check status of all workers spawned by this session.

    _filter_ids: optional allow-list of worker IDs to include; defaults to all.
    """
    ctx = _context or {}
    parent_id = ctx.get("session_id", "")
    if not parent_id:
        return "Error: No session context"

    from sessions.manager import get_manager

    manager = get_manager()
    parent = manager.get(parent_id)
    if not parent:
        return "Error: Session not found in memory"

    # The durable inventory, not the memory-only list: after a restart the
    # in-memory list is empty and this answered "No workers spawned." to a
    # parent with live children in the database (H09).
    inventory = manager.worker_inventory(parent)
    if not inventory:
        return "No workers spawned."

    from sessions import state_v2 as sv2

    lines = []
    done = 0
    failed = 0
    empty = 0
    filter_set = set(_filter_ids) if _filter_ids is not None else None
    wid_list = [w for w in inventory if filter_set is None or w in filter_set]
    for wid in wid_list:
        worker_obj = manager.get(wid)
        _row = db.get_session(wid)
        title = _row.get("title", "?") if _row else "?"
        _kind = (_row or {}).get("worker_kind") or ""
        if _kind:
            title = f"{title} [{_kind}]"

        # v2 state is authoritative. IDLE_READY means "no active turn."
        # But a just-created worker is also IDLE_READY before its first
        # transition fires — distinguish via task (set by manager.prompt).
        # Status payload doesn't carry v2 state directly, so read in-memory.
        if worker_obj is None:
            # Not resident: reaped, or the server restarted. The row knows what
            # memory does not — reading defaults here reported finished workers
            # as "queued (not yet started)" for the rest of the parent's life.
            try:
                v2 = sv2.SessionStateV2((_row or {}).get("state_v2") or "idle_ready")
            except ValueError:
                v2 = sv2.SessionStateV2.IDLE_READY
            idle = 0
            try:
                has_started = db.latest_turn_id(wid) > 0 or bool(db.recent_termination_reasons(wid, 1))
            except Exception:
                has_started = False
        else:
            v2 = sv2._current_state(worker_obj)
            idle = _worker_idle_seconds(worker_obj)
            # Only `_turn_id > 0` truly means a turn ran. AgentSession.task
            # is set the moment run_coroutine_threadsafe schedules the
            # task; using it here would mis-classify a freshly-spawned
            # worker (Task scheduled but not yet executed) as having
            # started, which the await_workers polling loop then treats
            # as "done" if it happens to be in IDLE_READY momentarily.
            has_started = getattr(worker_obj, "_turn_id", 0) > 0

        truly_done = (v2 is sv2.SessionStateV2.IDLE_READY) and has_started
        if truly_done:
            done += 1

        # Build diagnostic status
        parts = [v2.value]
        if v2 is sv2.SessionStateV2.FINALIZING:
            parts.append("finalizing (reflect/post-hooks)")
        elif v2 is sv2.SessionStateV2.AWAITING_USER:
            parts.append("waiting on user answer")
        elif v2 is sv2.SessionStateV2.PAUSED:
            parts.append("paused")
        elif v2 is sv2.SessionStateV2.CANCELLING:
            parts.append("cancelling")
        elif v2 is sv2.SessionStateV2.COMPACTING:
            parts.append("compacting context")
        elif v2 is sv2.SessionStateV2.IDLE_READY and not has_started:
            parts.append("queued (not yet started)")
        if worker_obj and worker_obj.error:
            parts.append(f"ERROR: {worker_obj.error[:100]}")
            failed += 1
        elif truly_done and not _worker_has_output(wid):
            _kind_of_end, _evidence = _silent_end(wid)
            if _kind_of_end == "cancelled":
                parts.append(
                    f"CANCELLED before it wrote a result ({_evidence_counts(_evidence)}) — stopped, not failed"
                )
            elif _kind_of_end == "worked":
                parts.append(f"ended without a written result ({_evidence_counts(_evidence)})")
            else:
                parts.append("WARNING: no output produced")
            empty += 1
        if v2 not in (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER):
            # A live subprocess is work in progress, not silence.
            if _worker_has_live_process(worker_obj):
                parts.append("running subprocess")
            elif _slot_wait_seconds(wid) <= 1:
                parts.append(f"idle {idle}s")
            # else: _model_progress says "waiting for an LLM slot for Ns".
            parts.extend(_model_progress(wid, worker_obj, _row, idle))

        lines.append(f"- {wid} \"{title}\": {' | '.join(parts)}")

    header = f"Workers: {done}/{len(wid_list)} done"
    if failed:
        header += f", {failed} FAILED"
    if empty:
        header += f", {empty} empty (no output)"

    result_text = header + "\n" + "\n".join(lines)

    # Cross-pollinate completed worker findings to running siblings
    if done > 0 and done < len(inventory):
        try:
            xp = cross_pollinate(_context=_context)
            if "Cross-pollinated" in xp:
                result_text += f"\n{xp}"
        except Exception as e:
            logger.debug("Cross-pollination skipped: %s", e)

    return result_text


def _worker_is_mid_turn(worker_obj) -> bool:
    """True while the worker's turn is still running. A running turn has no
    ending yet, so the durable log's answer belongs to a previous run."""
    if worker_obj is None:
        return False
    try:
        from sessions import state_v2 as sv2

        return sv2._current_state(worker_obj) is not sv2.SessionStateV2.IDLE_READY
    except Exception:
        return False


@dataclass
class TrustState:
    """What is actually known about a worker's current output.

    Assembled from records only — the run record, the state log, the grade
    rows and the artifact's digest at grading time. Never from the artifact's
    own first line: that is a line the worker can type, and a worker-authored
    `# AUTO-STAMPED (reflect=pass...)` used to suppress the real verdict.

    One builder serves get_worker_result, _finalize_worker's stamp and the
    parent's resume manifest, because three readers of one record that
    disagree is exactly the failure this replaces.
    """

    worker_id: str
    term_reason: str | None = None
    error: str = ""
    verdict: str | None = None
    reasoning: str = ""
    verification: str = ""
    verification_reason: str = ""
    missing: str = ""
    stale_verdict: str | None = None
    stale_seq: int = 0
    modified: bool = False
    retired: list = field(default_factory=list)
    # "checks" when the grade is core/worker_checks' deterministic record;
    # the legacy LLM grade's reflect_mode ("sync"/"deferred") otherwise.
    source: str = ""

    _CAPS = ("round_ceiling", "stuck_loop", "budget_exhausted", "reasoning_cap")

    def interruption_note(self) -> str:
        """How the turn ended, when it did not end by finishing. Emitted
        regardless of verdict: reflect grading partial output as fine does not
        un-truncate it, and `verdict == "pass"` used to return before this
        check ever ran."""
        r = self.term_reason
        if r == "cancelled":
            return "# CANCELLED (stopped by its parent or the user before it finished; not a worker failure)\n"
        if r in self._CAPS:
            return (
                f"# INCOMPLETE (worker terminated: {r} — a hard cap, not completion)\n"
                f"# Its final message should state what is unfinished; treat missing "
                f"deliverables as NOT DONE, and use get_worker_transcript({self.worker_id[:12]!r}) "
                f"or resume_worker to close the gap.\n"
            )
        if r == "error" or (r is None and self.error):
            if self.error:
                return f"# ERROR (worker exited with error: {self.error})\n"
            return "# INCOMPLETE (worker terminated: error)\n"
        if r in ("compaction_failed", "interrupted"):
            return f"# INCOMPLETE (worker terminated: {r})\n"
        return ""

    def _missing_note(self) -> str:
        """Evidence the grade itself said it never saw. Kept whatever the
        verdict is — it is the one line that names what to go and check."""
        return f"# Missing evidence: {self.missing[:300]}\n" if self.missing else ""

    def verification_note(self) -> str:
        """What the grader said about THIS run's output. Empty only for a
        clean, current, verified pass."""
        # Deterministic checks (core/worker_checks.py) — no LLM involved.
        if self.verdict == "flagged":
            return (
                f"# CHECKS FLAGGED (deterministic checks, not a model's opinion)\n"
                f"# {self.reasoning or '(no detail recorded)'}\n"
                f"# Use get_worker_transcript({self.worker_id[:12]!r}) to see what happened before "
                f"relying on this output.\n"
            )
        if self.verdict == "unchecked":
            # Nothing applied (no named output file, no gate). That is not a
            # problem with the work, so it is not reported as one.
            return ""
        if self.verdict == "escalate":
            return (
                f"# ESCALATED (worker reflect: verdict=escalate)\n"
                f"# Reason: {self.reasoning or '(no reasoning provided)'}\n"
                + self._missing_note()
                + f"# Consider get_worker_transcript({self.worker_id[:12]!r}) to inspect "
                f"the full work stream before trusting this output.\n"
            )
        if self.verdict == "retry":
            return (
                f"# UNVERIFIED (worker reflect: verdict=retry, retries exhausted)\n"
                f"# Reason: {self.reasoning or '(no reasoning provided)'}\n" + self._missing_note()
            )
        if self.verdict == "pass":
            # A pass is a retry disposition, not a certificate. When the grade
            # says so — a confidence downgrade, a self-contradiction, a check
            # that could not run — the parent hears it here instead of finding
            # a marker clipped out of the end of `reasoning` (H11).
            if self.verification and self.verification != "verified":
                return (
                    f"# PASS BUT UNVERIFIED (reflect verdict=pass, verification={self.verification})\n"
                    f"# Why: {self.verification_reason or '(no reason recorded)'}\n"
                    + self._missing_note()
                    + f"# The work was not judged worth retrying; that is not the same as checked. "
                    f"Use get_worker_transcript({self.worker_id[:12]!r}) if the claim matters.\n"
                )
            return self._missing_note()
        if self.stale_verdict:
            return (
                f"# UNVERIFIED (this run has no grade of its own)\n"
                f"# The last recorded verdict is {self.stale_verdict!r}, and it graded run "
                f"{self.stale_seq} — different output. It does not carry.\n"
            )
        return "# UNVERIFIED (no reflect verdict recorded — quality not gated)\n"

    def mutation_note(self) -> str:
        """A verdict is a statement about bytes. If the bytes moved, it did not
        move with them, and the parent is entitled to know before it acts."""
        if not self.modified:
            return ""
        return (
            "# MODIFIED SINCE VERIFICATION (the report changed after it was graded — "
            "the verdict above describes the earlier bytes)\n"
        )

    def footer(self) -> str:
        """Superseded artifacts, named by run. They are kept rather than
        deleted, and labelled rather than served: an earlier run's report is
        that run's output, not this one's."""
        parts = [
            f"\n[run {entry.get('seq')}'s report is retained at {entry.get('path')} — "
            f"an earlier run's output, not this one's]"
            for entry in self.retired
        ]
        return "".join(parts)

    def header(self) -> str:
        head = self.interruption_note() + self.verification_note() + self.mutation_note()
        return head + "\n" if head else ""


def worker_trust(
    worker_id: str,
    *,
    term_reason: str | None = None,
    error: str = "",
    ref=None,
    include_history: bool = True,
) -> TrustState:
    """Build a worker's trust state from the durable record."""
    from core.extensions.orchestration import report as _report

    current, stale, stale_seq = _report.run_scoped_reflect(worker_id)
    grade = current or {}
    return TrustState(
        worker_id=worker_id,
        term_reason=term_reason,
        error=error or "",
        verdict=grade.get("verdict"),
        reasoning=grade.get("reasoning", "") or "",
        verification=grade.get("verification", "") or "",
        verification_reason=grade.get("verification_reason", "") or "",
        missing=grade.get("missing", "") or "",
        stale_verdict=(stale or {}).get("verdict"),
        stale_seq=stale_seq,
        modified=include_history and _report.graded_artifact_changed(worker_id, ref),
        retired=_report.retired_reports(worker_id) if include_history else [],
        source=grade.get("reflect_mode", "") or "",
    )


def worker_termination_reason(worker_id: str, worker_obj=None) -> tuple[str | None, str]:
    """(termination_reason, error) for a worker, memory first, log behind.

    The in-memory object is the fresh source while a session is resident; after
    a reap or a restart the durable state log answers. A live turn has no
    ending yet, so it is never given a previous run's.
    """
    if worker_obj is None:
        from sessions.manager import get_manager as _get_mgr

        worker_obj = _get_mgr().get(worker_id)
    reason = worker_obj.termination_reason if worker_obj else None
    error = (worker_obj.error if worker_obj else "") or ""
    if reason is None and not _worker_is_mid_turn(worker_obj):
        try:
            recent = db.recent_termination_reasons(worker_id, 1)
            reason = recent[0] if recent else None
        except Exception as e:
            logger.debug("durable termination lookup failed for %s: %s", worker_id, e)
    return reason, error


def _next_step(worker_id: str) -> str:
    """What to do about a worker with no result, with its task to reuse.

    The parent knows what it wanted, so a fresh worker's brief comes from it:
    the task is shown here so the parent can extend it, not retype it from
    memory.
    """
    task = next((m.get("content", "") for m in db.get_messages(worker_id) if m["role"] == "user"), "")
    note = (
        " To continue its work, call resume_worker. To start fresh, call spawn_worker "
        "with the full task and what went wrong."
    )
    return f"{note}\nOriginal task: {task[:_TASK_PREVIEW_CHARS]}" if task else note


def _resolve_worker_id(worker_id: str, _context: dict | None = None) -> tuple[str, str]:
    """(full_id, error) for a worker id the model may have shortened.

    check_workers used to print 8-char ids and every lookup here is exact, so
    get_worker_result("a10d83a0") matched nothing and answered "finished with
    no output" about a worker that had written a passing report (session
    c8152c896a11). An exact id — any session, worker or not — passes through
    untouched. Otherwise a unique prefix of this parent's own workers resolves;
    no match or several matches is an explicit error, never a guess.
    """
    wid = (worker_id or "").strip()
    if not wid:
        return wid, "Error: worker_id is required."
    from sessions.manager import get_manager

    manager = get_manager()
    try:
        if manager.get(wid) is not None or db.get_session(wid):
            return wid, ""
    except Exception:
        return wid, ""
    parent_id = (_context or {}).get("session_id", "")
    if not parent_id:
        return wid, ""
    try:
        parent = manager.get(parent_id)
        inventory = manager.worker_inventory(parent) if parent is not None else db.worker_child_ids(parent_id)
    except Exception:
        return wid, ""
    matches = [w for w in inventory if w.startswith(wid)] if len(wid) >= 6 else []
    if len(matches) == 1:
        return matches[0], ""
    if len(matches) > 1:
        return wid, f"Error: worker id '{wid}' matches {len(matches)} workers ({', '.join(matches)}). Use the full id."
    return wid, f"Error: no worker of this session matches id '{wid}'. Call check_workers for the full ids."


def get_worker_result(worker_id: str, _context: dict | None = None, _mark_consumed: bool = True) -> str:
    """Get the final output from a completed worker.

    Quality gate: the header is built from records — how the turn ended, the
    grade recorded for THIS run, and whether the artifact still matches the
    bytes that grade read. A verdict from an earlier run is reported as
    history, never applied as certification.

    _mark_consumed=False reads without recording consumption: a harness
    peek (sibling findings) is not the parent collecting the result.
    """
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    from core.extensions.orchestration import report as _report

    # Typed-kind deterministic gate (Feature 4): a cheap, unambiguous check of
    # the kind's core contract (e.g. research output names zero sources).
    # Warning-only — reflect stays the real gate.
    _kind_name = None
    try:
        _kind_name = (db.get_session(worker_id) or {}).get("worker_kind")
    except Exception:
        pass

    def _kind_warn(body: str) -> str:
        from core.extensions.orchestration.kinds import kind_gate_warning

        return kind_gate_warning(_kind_name, body) or ""

    from sessions.manager import get_manager as _get_mgr

    _worker_obj = _get_mgr().get(worker_id)
    term_reason, _err = worker_termination_reason(worker_id, _worker_obj)

    # A running worker has no result yet. This check used to come after the
    # report file and the last-message fallback, so a call mid-run returned
    # an earlier run's report or a mid-run message and marked it consumed.
    # A queued worker is IDLE_READY too, so a turn must have started (or an
    # ending must be recorded) before idle can mean finished. Never consumes.
    if _worker_obj is not None:
        _started = getattr(_worker_obj, "_turn_id", 0) > 0 or db.latest_turn_id(worker_id) > 0
        if _worker_is_mid_turn(_worker_obj) or (not _started and not _worker_obj.error and not term_reason):
            return _still_running_text(worker_id, _worker_obj)

    def _cap(full_text: str, ref=None) -> str:
        """Truncate to 3000 chars WITH a visible marker — silently cutting a
        worker's report mid-sentence left the parent with no signal that
        content was lost or where to find the rest.

        A preview that clips an artifact hands back the artifact. Both routes
        out of the cap were unsignposted until now: an absolute path reads the
        same from any space, and the transcript can be asked for its END."""
        if len(full_text) <= 3000:
            return full_text
        out = full_text[:3000] + f"\n[truncated at 3000 of {len(full_text)} chars"
        if ref is not None:
            out += f" — the complete report is on disk: file_read({str(ref.path)!r})"
        out += f", or get_worker_transcript({worker_id[:12]!r}, select='tail') for the end of the stream]"
        return out

    def _served(body: str) -> str:
        """Mark the result consumed on the way out.

        This call IS the consumption event, and retention needs to know it
        happened: an uncollected report is unfinished business, a collected
        one is a transcript that has done its job. Recorded only on the paths
        that actually return a result — telling the parent "no output" is not
        a reason to start anyone's deletion clock.
        """
        if not _mark_consumed:
            return body
        try:
            db.mark_worker_result_consumed(worker_id)
        except Exception as e:
            logger.debug("Could not mark worker %s result consumed: %s", worker_id, e)
        return body

    # The run record names one report path; discovery by the worker id in the
    # filename covers workers that predate the record; the shared summary.md is
    # adopted only with provenance, and says so when it is (H08).
    ref = _report.resolve_report(worker_id)
    trust = worker_trust(worker_id, term_reason=term_reason, error=_err, ref=ref)
    if ref is not None:
        try:
            body = ref.read()
        except OSError as _read_err:
            logger.warning("get_worker_result: could not read %s: %s", ref.path, _read_err)
            body = ""
        if body:
            # A stamp THIS harness wrote for THIS run already encodes the state
            # — don't double up. Recognized by the recorded digest, not by the
            # file's first line: that line is one a worker can author, and a
            # worker-authored sentinel used to suppress a real escalate.
            if _report.is_our_stamp(worker_id, ref):
                return _served(ref.label + _cap(body, ref) + trust.footer())
            return _served(ref.label + trust.header() + _kind_warn(body) + _cap(body, ref) + trust.footer())

    # Fallback: last assistant message, always wrapped in a quality header.
    # A run that was stopped (cancelled, or out of output budget) also names
    # the files it wrote: its last message is rarely the deliverable.
    files_note = ""
    if term_reason in _STOPPED_REASONS:
        block = written_files_block(worker_id)
        files_note = f"\n\n{block}" if block else ""
    messages = db.get_messages(worker_id)
    for m in reversed(messages):
        if m["role"] == "assistant" and m.get("content"):
            return _served(trust.header() + _kind_warn(m["content"]) + _cap(m["content"]) + files_note + trust.footer())

    # Retention took the transcript, but not the work. Checked before the "no
    # output" line below, which is what the parent used to be told about a
    # worker that had finished and filed a report: "produced no output. It may
    # have failed silently or timed out. Consider retrying" — three claims,
    # all false, about work that was sitting in a manifest.
    archived = _archived_result(worker_id)
    if archived:
        return archived

    # No output at all
    if _worker_obj and _worker_obj.error:
        return f"Worker {worker_id[:8]} FAILED with error: {_worker_obj.error}.{_next_step(worker_id)}"
    _kind_of_end, _evidence = _silent_end(worker_id, term_reason)
    if _kind_of_end != "empty":
        return _silent_end_report(worker_id, _kind_of_end, _evidence)
    return f"Worker {worker_id[:8]} finished with no output.{_next_step(worker_id)}"


def _still_running_text(worker_id: str, worker_obj) -> str:
    """The answer to get_worker_result for a worker that has not finished.

    Still working is not the same as no output. Told "may have failed
    silently, consider retrying", the model retried live workers, and each
    retry cancelled the run it replaced.
    """
    try:
        from sessions import state_v2 as sv2

        if sv2._current_state(worker_obj) is sv2.SessionStateV2.AWAITING_USER:
            return f"Worker {worker_id[:8]} is waiting on a user answer, so it has no result yet."
    except Exception:
        pass
    progress = ""
    try:
        parts = _model_progress(worker_id, worker_obj, db.get_session(worker_id), _worker_idle_seconds(worker_obj))
        if parts:
            progress = f" ({'; '.join(parts)})"
    except Exception:  # noqa: BLE001 — the answer must not fail on its status line
        progress = ""
    return (
        f"Worker {worker_id[:8]} is still running{progress}, so it has no result yet. "
        "Call await_workers to wait for it, or get_worker_transcript to look at its progress."
    )


def _archived_result(worker_id: str) -> str:
    """A pruned worker's result manifest, rendered for the parent, or "".

    The transcript is gone and cannot be retried into existence, so the header
    says what happened and points at the durable record rather than inviting a
    retry that would redo work already done.
    """
    try:
        manifest = db.get_worker_manifest(worker_id)
    except Exception as e:
        logger.warning("Could not read worker manifest for %s: %s", worker_id, e)
        return ""
    if not manifest:
        return ""
    header = (
        f"# ARCHIVED (worker transcript removed by retention on "
        f"{str(manifest.get('archived_at') or '')[:10]}; this is its preserved result manifest)\n"
        f"# Worker: {manifest.get('title') or 'untitled'} — last active "
        f"{str(manifest.get('last_active_at') or '')[:10]}"
        + (f", ended by {manifest['termination_reason']}" if manifest.get("termination_reason") else "")
        + f"\n# Result source: {manifest.get('result_source') or 'unknown'}. The full transcript is not "
        f"recoverable; a new spawn_worker would redo the work, not retrieve it.\n\n"
    )
    body = manifest.get("result") or ""
    if not body.strip():
        return header + "(the manifest records no result text for this worker)\n"
    return header + body


def get_worker_transcript(
    worker_id: str,
    include_tool_results: bool = True,
    max_chars: int = 30000,
    select: str = "head",
    after_id: int = 0,
    before_id: int = 0,
    message_id: int = 0,
    _context: dict | None = None,
) -> str:
    """Read a worker's message stream, from either end, one page at a time.

    Safety valve for when get_worker_result returns an UNVERIFIED/ESCALATED
    summary, or clips a long report: lets the parent scan what the worker
    actually did (assistant texts, tool calls and their arguments, tool
    results, grades) and read the real findings.

    Every line is addressed: `[#<message id> role] content`. Those ids drive
    the paging.

    select: "head" (default, oldest-first from the start) or "tail" (the END
        of the stream). A worker's deliverable is the LAST thing it says, and
        head-first paging under a char budget could never reach it — the
        recovery route get_worker_result recommends returned early exploration.
    after_id / before_id: only messages with id above / below these.
    message_id: return exactly that one message, in full and unclipped. This
        is what a `[clipped ...]` pointer tells the caller to call.
    """
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    try:
        messages = db.get_messages(worker_id)
    except Exception as e:
        return f"Error reading worker {worker_id[:8]} messages: {e}"

    if not messages:
        return f"Worker {worker_id[:8]} has no messages."

    if message_id:
        row = next((m for m in messages if int(m.get("id") or 0) == int(message_id)), None)
        if row is None:
            return f"Worker {worker_id[:8]} has no message #{message_id}."
        return "\n".join(_transcript_lines([row], include_tool_results=True, full=True)) or (
            f"Message #{message_id} has no renderable content."
        )

    scoped = [
        m
        for m in messages
        if (not after_id or int(m.get("id") or 0) > after_id) and (not before_id or int(m.get("id") or 0) < before_id)
    ]
    if not scoped:
        return f"Worker {worker_id[:8]} has no messages in that id range."

    lines = _transcript_lines(scoped, include_tool_results=include_tool_results, full=False)
    if not lines:
        return f"Worker {worker_id[:8]} has no renderable messages in that range."

    from_tail = str(select or "head").lower() == "tail"
    kept: list[str] = []
    budget = max(0, max_chars)
    used = 0
    for line in reversed(lines) if from_tail else lines:
        if used + len(line) + 1 > budget and kept:
            break
        kept.append(line)
        used += len(line) + 1
    if from_tail:
        kept.reverse()

    dropped = len(lines) - len(kept)
    out = "\n".join(kept)
    if dropped and from_tail:
        edge = _line_msg_id(kept[0]) if kept else 0
        out = (
            f"[{dropped} earlier line(s) omitted — get_worker_transcript(before_id={edge}, select='tail') for the page before this]\n"
            + out
        )
    elif dropped:
        edge = _line_msg_id(kept[-1]) if kept else 0
        out += f"\n[truncated — {dropped} later line(s) omitted; get_worker_transcript(after_id={edge}) continues, or select='tail' for the end]"
    return out


# Per-tool-result budget in a paged transcript: one 200KB grep result must not
# eat the whole page. The clipped line points at the row that holds the rest.
_TOOL_LINE_CHARS = 800


def _line_msg_id(line: str) -> int:
    """The message id a rendered line is addressed by, 0 if unparseable."""
    try:
        return int(line.split("#", 1)[1].split(" ", 1)[0].rstrip("]:"))
    except (IndexError, ValueError):
        return 0


def _tool_call_summary(tc_raw) -> str:
    """`name({args})` per call. Names alone were not enough to reconstruct
    what a worker did: two file_read calls look identical without their paths."""
    try:
        tcs = json.loads(tc_raw) if isinstance(tc_raw, str) else tc_raw
    except (json.JSONDecodeError, TypeError):
        return ""
    parts: list[str] = []
    for tc in tcs if isinstance(tcs, list) else []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name") or tc.get("name") or "?"
        args = fn.get("arguments") if fn else tc.get("arguments")
        if not isinstance(args, str):
            try:
                args = json.dumps(args or {})
            except (TypeError, ValueError):
                args = ""
        parts.append(f"{name}({args[:300]})" if args and args != "{}" else str(name))
    return ", ".join(parts)


def _transcript_lines(messages: list, *, include_tool_results: bool, full: bool) -> list[str]:
    """Render rows to id-addressed lines. `full` disables every per-role clip —
    that is the single-message read a truncation pointer sends you to."""
    lines: list[str] = []

    def clip(text: str, limit: int, mid: int, what: str) -> str:
        if full or len(text) <= limit:
            return text
        return (
            f"{text[:limit]}\n[{what} clipped at {limit} of {len(text)} chars — "
            f"get_worker_transcript(message_id={mid}) for the whole row]"
        )

    for m in messages:
        role = m.get("role", "?")
        mid = int(m.get("id") or 0)
        if role == "tool" and not include_tool_results:
            continue
        content = (m.get("content") or "").replace("\r", "")
        if role == "assistant":
            calls = _tool_call_summary(m.get("tool_calls"))
            if calls:
                lines.append(f"[#{mid} assistant:tool_calls] {calls}")
            if content:
                lines.append(f"[#{mid} assistant] {content}")
        elif role == "tool":
            lines.append(f"[#{mid} tool] {clip(content, _TOOL_LINE_CHARS, mid, 'result')}")
        elif role == "reflect":
            try:
                r = json.loads(content)
                # verification rides beside the verdict, not inside the
                # reasoning: the downgrade marker lives at the END of that
                # string and the clip below is exactly where it disappeared.
                _ver = r.get("verification")
                _ver_txt = f" verification={_ver}" if _ver else ""
                lines.append(
                    f"[#{mid} reflect] verdict={r.get('verdict')}{_ver_txt} "
                    f"reasoning={clip(r.get('reasoning', ''), 200, mid, 'reasoning')}"
                )
            except (json.JSONDecodeError, TypeError):
                lines.append(f"[#{mid} reflect] {clip(content, 200, mid, 'grade')}")
        elif role == "scout":
            try:
                r = json.loads(content)
                approach = r.get("approach") or r.get("approach_guidance") or ""
                lines.append(f"[#{mid} scout] approach={clip(approach, 300, mid, 'approach')}")
            except (json.JSONDecodeError, TypeError):
                lines.append(f"[#{mid} scout] {clip(content, 200, mid, 'report')}")
        elif role == "system":
            lines.append(f"[#{mid} system] {clip(content, 300, mid, 'system note')}")
        elif role == "user":
            lines.append(f"[#{mid} user] {clip(content, 1000, mid, 'message')}")
    return lines


def await_workers(
    stale_threshold: int = 120,
    worker_ids: list | None = None,
    min_done: int = 0,
    suspend: bool = False,
    _context: dict | None = None,
) -> str:
    """Wait for workers to complete.

    Blocking mode returns when all are done, on the first finished worker
    (await_return_on_first, min_done == 0, more than one watched), on a
    worker's notify_parent, or on a user message — whichever comes first.

    worker_ids: optional list of specific worker IDs to watch. Defaults to all
        workers spawned by this session.
    min_done: if > 0, return as soon as at least this many workers have finished
        (Gap 3 — partial-completion unblock).
    suspend: if True, transition the parent session to AWAITING_WORKERS and exit
        the agent loop immediately. The parent will auto-resume (starting a new
        scout turn) once all watched workers complete. Use with spawn_worker
        auto_resume_parent=True for full async delegation (Gap 2).

    When suspend=False: blocks via polling (3s intervals, max 30 minutes),
        returning early as described above.
    When suspend=True: returns immediately after registering the watch-set.
    """
    ctx = _context or {}
    parent_id = ctx.get("session_id", "")
    if not parent_id:
        return "Error: No session context"

    from sessions.manager import get_manager

    manager = get_manager()
    parent = manager.get(parent_id)
    if not parent:
        return "No workers to wait for."
    # Waiting ends the spawn batch: workers spawned after this are a new round,
    # and sibling findings are not shared across rounds.
    _close_batch(parent_id)
    # Taken before any waiting, so a message that lands during the start-up
    # drains below still wakes the blocking wait.
    notify_seq0 = getattr(parent, "worker_notify_seq", 0)
    steer_seq0 = getattr(parent, "user_steer_seq", 0)

    # Race #1 (worker_ids.append queued on event loop): spawn_worker uses
    # loop.call_soon_threadsafe to append to parent.worker_ids. The append
    # is scheduled, not executed synchronously. If the caller spawned
    # workers and called await_workers immediately on the same thread,
    # parent.worker_ids may still be empty when we read it. We drain any
    # pending callbacks via run_coroutine_threadsafe(sleep(0)).result so
    # the appends land before we proceed.
    loop = ctx.get("_loop")
    if worker_ids and loop and not all(wid in parent.worker_ids for wid in worker_ids):
        deadline = time.time() + 5.0
        while time.time() < deadline:
            try:
                asyncio.run_coroutine_threadsafe(
                    asyncio.sleep(0),
                    loop,
                ).result(2)
            except Exception:
                break
            if all(wid in parent.worker_ids for wid in worker_ids):
                break
            time.sleep(0.05)
    if not parent.worker_ids:
        return "No workers to wait for."

    # Race #2 (worker created with Task but turn hasn't started): when
    # the agent task is scheduled on the loop, AgentSession.task is set
    # to a Task object IMMEDIATELY (run_coroutine_threadsafe creates
    # the Task synchronously). But the task hasn't actually run yet, so
    # state is still IDLE_READY and _turn_id is still 0. The polling
    # loop's "done" check used to fire on `task is not None or _turn_id > 0`
    # — for a freshly-spawned worker, task != None made has_started True,
    # state IDLE_READY made the check trigger, the worker was marked
    # done before its first transition. Wave 1 of run fdfe1872 hit this:
    # select-videos worker spawned at 17:10:39, await_workers returned
    # ~2s later, _finalize_step ran on a worker with empty transcript,
    # reflect verdict=retry, retry exhausted, escalate.
    # We give the loop another short grace window to actually start the
    # agent tasks for the watched workers — mirroring how the drain above
    # handles the worker_ids.append race.
    if worker_ids and loop:
        deadline = time.time() + 5.0
        while time.time() < deadline:
            from sessions import state_v2 as sv2

            unstarted = []
            for wid in worker_ids:
                w = manager.get(wid)
                if w is None:
                    continue
                if sv2._current_state(w) is sv2.SessionStateV2.IDLE_READY and getattr(w, "_turn_id", 0) == 0:
                    unstarted.append(wid)
            if not unstarted:
                break
            try:
                asyncio.run_coroutine_threadsafe(
                    asyncio.sleep(0),
                    loop,
                ).result(2)
            except Exception:
                break
            time.sleep(0.05)

    # --- Suspend mode (Gap 2) -------------------------------------------
    if suspend:
        from core.events import call_on_loop
        from sessions import state_v2 as sv2

        # The ENTIRE suspend sequence runs as one callable on the event
        # loop. Two reasons: (1) transition() is loop-affine by contract;
        # (2) _on_watched_worker_done fires on the loop — if a watched
        # worker finished between this thread computing still_running and
        # registering the watch-set, its done-callback found an empty set
        # and never fired again, suspending the parent on a worker that
        # already completed (recovery only via the reaper, minutes later).
        # Running compute+register atomically on the loop closes that race.
        def _suspend_on_loop() -> str:
            # Idempotency guard: if the parent is already AWAITING_WORKERS,
            # a second call would cumulatively .update() new IDs into the
            # watch-set (potentially adding workers that were spawned for
            # a different purpose). Refuse rather than silently corrupt the
            # set — the LLM should call check_workers() and let the existing
            # suspension resolve.
            if sv2._current_state(parent) is sv2.SessionStateV2.AWAITING_WORKERS:
                already = len(getattr(parent, "_watched_worker_ids", set()))
                return (
                    f"Already suspended on {already} worker(s). The previous "
                    "await_workers(suspend=True) call is still pending — wait "
                    "for the parent to auto-resume rather than re-issuing."
                )
            target_ids: set = set(worker_ids) if worker_ids else set(parent.worker_ids)
            if not target_ids:
                return "Error: no worker IDs to watch"

            # Filter out already-completed workers. Completed workers have already
            # fired _on_watched_worker_done and will never do so again. Including them
            # in the watch-set permanently stalls it — the set never empties and the
            # parent never resumes.
            still_running: set = set()
            for wid in target_ids:
                w = manager.get(wid)
                if w is None:
                    continue  # reaped = done
                w_v2 = sv2._current_state(w)
                # See await_workers blocking-mode rationale: only `_turn_id > 0`
                # truly indicates a turn started. `w.task is not None` fires
                # too early (Task scheduled but not yet executed).
                has_started = getattr(w, "_turn_id", 0) > 0
                if w_v2 is sv2.SessionStateV2.IDLE_READY and has_started:
                    continue  # already done
                still_running.add(wid)

            already_done = len(target_ids) - len(still_running)
            if not still_running:
                return (
                    f"All {len(target_ids)} watched worker(s) have already completed. "
                    "Call get_worker_result() to retrieve their outputs."
                )

            # Register watch-set on the parent so _on_watched_worker_done can fire.
            parent._watched_worker_ids.update(still_running)
            manager._persist_watched(parent)
            # Transition PROCESSING → AWAITING_WORKERS so the agent loop exits cleanly.
            current_v2 = sv2._current_state(parent)
            if current_v2 is sv2.SessionStateV2.PROCESSING:
                sv2.transition(parent, sv2.SessionStateV2.AWAITING_WORKERS, "workers-dispatched")
            done_note = f" ({already_done} already completed)" if already_done else ""
            return (
                f"Session suspended — watching {len(still_running)} worker(s){done_note}. "
                "Parent will auto-resume with get_worker_result() context once all finish."
            )

        return call_on_loop(_suspend_on_loop, loop=ctx.get("_loop"))

    # --- Blocking poll mode (existing behavior + Gap 3 enhancements) -----
    loop = ctx.get("_loop")
    max_wait = 1800  # 30 minutes
    start = time.time()
    effective_min_done = max(0, min_done)
    # A blocking wait used to hear nothing for up to 30 minutes: not a
    # worker's notify_parent, not the user's message, not the first worker
    # that finished. It now returns on each of those so the model can act.
    return_on_first = bool(getattr(settings, "await_return_on_first", True))

    # Touch the parent session so its idle_seconds reflects that work IS
    # happening, even though there's no user/LLM activity. The reaper
    # otherwise treats this PROCESSING session as stuck after 300s and
    # transitions it to IDLE_READY mid-run. (A caller holding an explicit
    # background ref is the primary defense; this is the secondary one, and
    # it keeps diagnostic queries that read idle_seconds honest.)
    parent.touch()
    parent.blocking_await_active = True
    try:
        return _blocking_wait(
            parent,
            manager,
            worker_ids=worker_ids,
            effective_min_done=effective_min_done,
            stale_threshold=stale_threshold,
            return_on_first=return_on_first,
            notify_seq0=notify_seq0,
            steer_seq0=steer_seq0,
            loop=loop,
            start=start,
            max_wait=max_wait,
            _context=_context,
        )
    finally:
        parent.blocking_await_active = False


def _unread_injection(parent) -> str:
    """ "user" or "worker" when the parent's current turn holds an injected
    row not yet read by a model call (user wins), else ""."""
    root = int(getattr(parent, "current_turn_user_msg_id", 0) or 0)
    if not root:
        return ""
    found = ""
    try:
        rows = db.get_messages(parent.session_id, last=100)
    except Exception:
        return ""
    for m in rows:
        if m.get("role") != "user" or int(m.get("id") or 0) <= root:
            continue
        try:
            meta = json.loads(m.get("metadata") or "{}")
        except (ValueError, TypeError):
            continue
        if not meta.get("injected") or meta.get("delivery_status") != "pending":
            continue
        is_worker = meta.get("origin") == "worker" or str(m.get("content") or "").startswith("[Worker ")
        if not is_worker:
            return "user"
        found = "worker"
    return found


# Poll interval of the blocking wait. A module constant so tests can shorten it.
_AWAIT_POLL_S = 3


def _await_result(worker_snapshot: list, done_ids: set, _context: dict | None) -> str:
    """check_workers for the watched set plus a warning line per finished
    worker that failed, was cancelled or left nothing. Only finished workers
    are judged: a running worker has no output yet, which is not a failure."""
    fail_ids = []
    empty_ids = []
    from sessions.manager import get_manager

    manager = get_manager()
    for wid in worker_snapshot:
        if wid not in done_ids:
            continue
        w = manager.get(wid)
        if w and w.error:
            fail_ids.append(wid)
        elif not _worker_has_output(wid):
            empty_ids.append(wid)
    result = check_workers(_context=_context, _filter_ids=worker_snapshot)
    if fail_ids:
        result += f"\n⚠ {len(fail_ids)} FAILED: {', '.join(fail_ids)} — call get_worker_result on each for its task and next step."
    if empty_ids:
        ends = {wid: _silent_end(wid)[0] for wid in empty_ids}
        cancelled_ids = [wid for wid in empty_ids if ends[wid] == "cancelled"]
        worked_ids = [wid for wid in empty_ids if ends[wid] == "worked"]
        nothing_ids = [wid for wid in empty_ids if ends[wid] == "empty"]
        if cancelled_ids:
            result += (
                f"\n⚠ {len(cancelled_ids)} CANCELLED before writing a result: {', '.join(cancelled_ids)} — "
                "stopped by the user or the parent, NOT a failure. Its work so far stands: call "
                "get_worker_result to see what it did, resume_worker to continue it."
            )
        if worked_ids:
            result += (
                f"\n⚠ {len(worked_ids)} ended without a written result: {', '.join(worked_ids)} — it did "
                "work (see the tool-call counts above). Call get_worker_result for what it did and how it ended."
            )
        if nothing_ids:
            result += f"\n⚠ {len(nothing_ids)} produced NO OUTPUT: {', '.join(nothing_ids)} — call get_worker_result on each for its task and next step."
    return result


def _blocking_wait(
    parent,
    manager,
    *,
    worker_ids,
    effective_min_done: int,
    stale_threshold: int,
    return_on_first: bool,
    notify_seq0: int,
    steer_seq0: int,
    loop,
    start: float,
    max_wait: int,
    _context: dict | None,
) -> str:
    """The polling half of await_workers (suspend=False)."""
    done_at_start: set | None = None
    while time.time() - start < max_wait:
        # Snapshot to avoid RuntimeError from concurrent event-loop appends.
        if worker_ids:
            worker_snapshot = [wid for wid in worker_ids if wid in parent.worker_ids]
        else:
            worker_snapshot = list(parent.worker_ids)

        from sessions import state_v2 as sv2

        done_count = 0
        pending_count = 0
        stalled = []
        done_ids: set = set()
        # Stale detection only applies to states where the worker is in an
        # interactive tool-call/LLM-streaming loop. Post-terminal states
        # (FINALIZING runs reflect/eval/distill, COMPACTING runs context
        # compression, CANCELLING is awaiting graceful shutdown) consist of
        # bounded LLM calls that legitimately take 60-180s without bumping
        # last_activity_time. A 120s stale threshold there caused the caller
        # to abandon a worker mid-reflect and read verdict='unknown', marking
        # it failed even though reflect would land 'pass' moments later.
        # (Repro: run 024c370f, 2026-04-26 — crawl-subs, under the workflow
        # engine that has since been removed; the hazard is the threshold,
        # not the engine, so it applies to any await_workers caller.)
        # AWAITING_USER is also gated: in an orchestrated / cron context there
        # is no human who can answer ask_user, so a worker that hits this
        # state would otherwise stall the entire wave for max_wait (30 min)
        # waiting for an answer that never comes. A task can tell a worker
        # not to ask, but workers don't always honor it. Treating
        # AWAITING_USER as stale lets the orchestrator finalize the step
        # after the threshold rather than hanging indefinitely.
        STALE_GATED_STATES = (
            sv2.SessionStateV2.PROCESSING,
            sv2.SessionStateV2.SCOUTING,
            sv2.SessionStateV2.AWAITING_USER,
        )
        for wid in worker_snapshot:
            w = manager.get(wid)
            if w is None:
                done_count += 1  # reaped = done
                done_ids.add(wid)
                continue
            v2 = sv2._current_state(w)
            # Has the worker actually completed at least one turn?
            # Previously this was `task is not None or _turn_id > 0`, but
            # AgentSession.task is set IMMEDIATELY when run_coroutine_threadsafe
            # schedules the agent task on the loop — before the task has
            # actually run to transition the state. So between spawn and
            # first transition (typically <100ms but real), a worker briefly
            # appears as `IDLE_READY + has_started=True` and is wrongly
            # marked done. Only `_turn_id > 0` truly indicates a turn ran.
            # (Real failure: run fdfe1872 wave 1 select-videos, 2026-04-27 —
            # finalized 2s after spawn, escalated, halted the whole run.)
            has_started = getattr(w, "_turn_id", 0) > 0
            # Terminal: IDLE_READY after at least one turn started.
            # AWAITING_USER is explicitly NOT terminal.
            if v2 is sv2.SessionStateV2.IDLE_READY and has_started:
                done_count += 1
                done_ids.add(wid)
                continue
            # A worker whose spawn FAILED never starts a turn, so has_started
            # stays False and it sat here as "pending" until the caller's
            # full max_wait (30 minutes by default) elapsed — even though
            # spawn-time cleanup had already stamped it errored. The reaper
            # and the suspend path both treat this as terminal; this was the
            # one place that did not.
            if v2 is sv2.SessionStateV2.IDLE_READY and (w.error or w.termination_reason):
                done_count += 1
                done_ids.add(wid)
                continue
            pending_count += 1
            if v2 in STALE_GATED_STATES:
                idle = _worker_idle_seconds(w)
                if idle > stale_threshold:
                    stalled.append(wid)

        all_done = pending_count == 0
        min_satisfied = effective_min_done > 0 and done_count >= effective_min_done
        total = len(worker_snapshot)
        remaining = total - done_count
        # Workers already finished on the first pass do not count as news:
        # calling again after a partial return must wait for the NEXT one.
        first_pass = done_at_start is None
        if first_pass:
            done_at_start = set(done_ids)

        if all_done or min_satisfied:
            result = _await_result(worker_snapshot, done_ids, _context)
            if min_satisfied and not all_done:
                result = f"[Partial: {done_count}/{total} done]\n" + result
            return result

        # The counters were read when this call started, so a message that
        # landed while the model was still writing the call is already in
        # them. Unread injected rows in this turn are that message.
        unread = _unread_injection(parent) if first_pass else ""
        if unread == "worker" or getattr(parent, "worker_notify_seq", 0) != notify_seq0:
            return (
                "[Partial: a worker sent a message; it is in your context]\n"
                + _await_result(worker_snapshot, done_ids, _context)
                + f"\n{remaining} worker(s) still running: call await_workers again to keep waiting."
            )
        if unread == "user" or getattr(parent, "user_steer_seq", 0) != steer_seq0:
            return (
                "[Interrupted: the user sent a message]\n"
                + _await_result(worker_snapshot, done_ids, _context)
                + f"\n{remaining} worker(s) still running. Read the user's message first."
            )
        if return_on_first and effective_min_done == 0 and total > 1 and (done_ids - done_at_start):
            return (
                f"[Partial: {done_count}/{total} done]\n"
                + _await_result(worker_snapshot, done_ids, _context)
                + f"\n{remaining} worker(s) still running: read the finished result(s) now, then call "
                "await_workers again for the rest."
            )

        if stalled:
            # Only abandon the wave when every pending worker is stalled.
            # Previously a single stalled wave-mate caused the whole wait to
            # return early, which made the orchestrator finalize all eligible
            # steps — including healthy workers that were still actively
            # producing output. That triggered redundant ~100s recovery
            # reflects on those healthy workers and ultimately tore them
            # down. Healthy workers should keep being awaited; only stalled
            # ones get reported.
            healthy_pending = pending_count - len(stalled)
            if healthy_pending <= 0:
                return (
                    f"Warning: all {len(stalled)} pending worker(s) appear "
                    f"stalled (idle > {stale_threshold}s).\n" + check_workers(_context=_context)
                )
            # Log once per minute so we surface the stalled worker without
            # spamming. The orchestrator's _finalize_step path will inspect
            # each worker's actual state when this wait ultimately returns.
            now_ts = time.time()
            if now_ts - parent._await_stalled_logged_at > 60:
                logger.warning(
                    "await_workers: %d/%d worker(s) stalled (>%ds idle): "
                    "%s — continuing to wait on %d healthy peer(s).",
                    len(stalled),
                    pending_count,
                    stale_threshold,
                    ", ".join(s[:8] for s in stalled),
                    healthy_pending,
                )
                parent._await_stalled_logged_at = now_ts

        if loop:
            # The sleep coroutine runs on the event loop; the .result() wait
            # blocks this worker thread until it completes. The timeout cushion
            # has to absorb genuine event-loop pressure (sibling worker scouts
            # doing sync DB I/O / prompt construction during their first slice
            # before yielding) — a tight 3.5s cushion would surface as
            # `concurrent.futures.TimeoutError` (whose str() is empty, so it
            # propagated out as a literal "Error: " from the tool dispatcher and
            # orphaned the run). 30s is a generous cap that still falls
            # well inside the outer max_wait loop. If even 30s is exceeded the
            # loop is genuinely wedged; fall back to a thread-side sleep so the
            # caller doesn't die — the next iteration will re-check workers.
            try:
                asyncio.run_coroutine_threadsafe(asyncio.sleep(_AWAIT_POLL_S), loop).result(30)
            except TimeoutError:
                logger.warning(
                    "await_workers: event-loop sleep exceeded 30s — loop "
                    "appears wedged. Falling back to thread sleep."
                )
                time.sleep(_AWAIT_POLL_S)
        else:
            time.sleep(_AWAIT_POLL_S)
        # Refresh activity stamp every poll so the reaper's idle_seconds
        # check stays current. (Backup to any background_ref the caller
        # holds — covers callers that hold none.)
        parent.touch()

    return (
        f"Timeout after {max_wait}s.\n"
        + check_workers(_context=_context)
        + "\nPrefer await_workers(suspend=True) for long work: it spends no time waiting and resumes "
        "you when the workers finish."
    )


# How long the off-loop caller waits for a steer before giving up on it. A
# module constant so the regression test can shorten it; the value is the
# same 10s the tool has always used, comfortably inside its 15s tool timeout.
STEER_DELIVERY_TIMEOUT = 10


def message_worker(worker_id: str, message: str, _context: dict | None = None) -> str:
    """Send a fire-and-forget message to a worker.

    Routing is state-aware:
      * IDLE_READY or AWAITING_USER → `manager.prompt()` — starts (or queues
        into) a new turn. For AWAITING_USER this behaves like an answer,
        chained via parent_turn_id by the state machine.
      * SCOUTING/PROCESSING/COMPACTING/PAUSE_REQUESTED/PAUSED/FINALIZING →
        `inject_user_message()` — appends a `user` row to `db.messages` so
        the worker sees the message on its next `compile_context` call
        without queuing a new turn. This is the supervisor-injection
        pattern; previously it was always queued.
      * CANCELLING → rejected with a clear error; the user must re-prompt
        after cancel completes.
    """
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    from sessions import state_v2 as sv2
    from sessions.manager import get_manager

    manager = get_manager()

    worker = manager.get(worker_id)
    if worker is None:
        return f"Error: Worker {worker_id[:8]} not in memory"

    current = sv2._current_state(worker)

    if current is sv2.SessionStateV2.CANCELLING:
        return f"Refused: worker {worker_id[:8]} is cancelling. " f"Wait for IDLE_READY and retry."

    # Start a new turn when the worker is idle-like.
    if current in (sv2.SessionStateV2.IDLE_READY, sv2.SessionStateV2.AWAITING_USER):
        ctx = _context or {}
        try:
            loop = ctx.get("_loop") or asyncio.get_running_loop()
        except RuntimeError:
            return "Error: No event loop"
        # An IDLE_READY re-prompt is a fresh RUN, exactly like resume_worker:
        # without a boundary the previous run's artifact stays in place,
        # _finalize_worker short-circuits on it, and run N's report comes back
        # as run N+1's result. AWAITING_USER is the opposite case — answering a
        # question continues the SAME turn, so it keeps the same run.
        if current is sv2.SessionStateV2.IDLE_READY:
            from core.extensions.orchestration import report as _report

            # A re-prompted worker runs alongside what the parent spawns now,
            # so it joins the parent's open batch, as a revived one does.
            _parent_id = ctx.get("session_id", "")
            _report.begin_run(
                worker_id,
                workspace_home=worker.workspace_home,
                reason="message_worker",
                batch=_current_batch(_parent_id, manager.get(_parent_id)) if _parent_id else None,
            )
        asyncio.run_coroutine_threadsafe(manager.prompt(worker_id, message), loop)
        return f"Message sent to worker {worker_id[:8]} (will start new turn)"

    ctx = _context or {}
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    loop = ctx.get("_loop") or current_loop
    if loop is None:
        return "Error: No event loop"
    delivery = manager.steer(worker_id, message, origin="worker")
    if current_loop is loop:
        # The caller is already on the loop, so awaiting the steer here would
        # deadlock against the worker's session lock. The coroutine is
        # detached instead — which means this return value cannot honestly
        # claim delivery. It used to say "Message submitted", so a rejection
        # (worker cancelling, shutdown draining) was invisible to the agent.
        manager._spawn_detached(
            _report_steer_outcome(manager, ctx.get("session_id", ""), worker_id, message, delivery),
            "worker-steering",
        )
        return (
            f"Queued for worker {worker_id[:8]} — NOT yet delivered. Delivery is confirmed by a "
            "`worker.steered` event on this session (a `worker.steer_rejected` event carries the "
            "reason if it fails); either way a one-line note lands in your context next round. "
            "Do not re-send on the strength of this reply."
        )
    future = asyncio.run_coroutine_threadsafe(delivery, loop)
    try:
        result = future.result(timeout=STEER_DELIVERY_TIMEOUT)
    except TimeoutError:
        # Without the cancel the coroutine kept running on the loop and could
        # still deliver, while the tool raised into the agent — which then
        # retried and duplicated the message. Cancel first, then say plainly
        # that nothing was delivered, so a retry is the safe move.
        future.cancel()
        logger.warning(
            "message_worker: steer to %s timed out after %ss; cancelled",
            worker_id[:8],
            STEER_DELIVERY_TIMEOUT,
        )
        return (
            f"Error: message to worker {worker_id[:8]} was NOT delivered — the delivery timed out "
            f"after {STEER_DELIVERY_TIMEOUT}s and has been cancelled. Retrying is safe."
        )
    if result["status"] == "rejected":
        return f"Refused: {result['reason']}"
    return f"Message {result['status']} into worker {worker_id[:8]}"


async def _report_steer_outcome(manager, parent_id: str, worker_id: str, message: str, delivery) -> None:
    """Await a detached steer and tell the calling session what happened.

    Two channels, because they answer to different readers: an event for the
    UI and anything watching the stream, and one `system` row in the parent's
    transcript, which is what the agent itself actually sees on its next
    compile_context. A tool that cannot wait for its own result has to put the
    result somewhere the caller will find it.
    """
    from db import models as _db

    try:
        result = await delivery
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("Detached worker steer to %s failed: %s", worker_id[:8], e)
        result = {"status": "rejected", "reason": f"{type(e).__name__}: {e}"}

    rejected = result.get("status") == "rejected"
    # Two literal event names, one per branch, so tests/test_sse_event_sync.py
    # can see both from the source without evaluating the condition.
    if rejected:
        event: dict = {"type": "worker.steer_rejected", "reason": result.get("reason")}
    else:
        event = {"type": "worker.steered", "message_id": result.get("message_id")}
    event.update(
        {
            "worker_id": worker_id,
            "status": result.get("status"),
            "preview": message[:120],
        }
    )
    if not parent_id:
        return
    manager.emit(parent_id, event)
    if rejected:
        note = (
            f"[Worker steer NOT delivered] Your message to worker {worker_id[:8]} was refused: "
            f"{result.get('reason')}. It is safe to send it again."
        )
    else:
        note = f"[Worker steer delivered] Your message to worker {worker_id[:8]} was {result.get('status')}."
    try:
        await asyncio.to_thread(_db.add_message, parent_id, "system", note)
    except Exception as e:
        logger.warning("Could not record worker-steer note for %s: %s", parent_id[:12], e)


def _age_note(worker_id: str) -> str:
    """How old a worker is, as " at N s old", or "" if unknown."""
    try:
        created = (db.get_session(worker_id) or {}).get("created_at", "")
        started = datetime.fromisoformat(created.replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return f" at {int((datetime.now(timezone.utc) - started).total_seconds())} s old"
    except (TypeError, ValueError):
        return ""


def cancel_worker(worker_id: str, _context: dict | None = None) -> str:
    """Cancel a running worker."""
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    from sessions.manager import get_manager

    # Cancellation is the parent explicitly giving up on this task, which is
    # what retention needs in order to ever release a worker it is otherwise
    # protecting as unfinished business. Recorded before the cancel itself so
    # it holds even if the loop-affine part below finds nothing to stop.
    try:
        db.mark_worker_abandoned(worker_id)
    except Exception as e:
        logger.debug("Could not mark worker %s abandoned: %s", worker_id, e)

    manager = get_manager()
    session = manager.get(worker_id)
    if not session:
        return f"Worker {worker_id} not found in memory"

    # This tool runs on a worker thread; Task.cancel() and the process
    # sweep are loop-affine, so marshal like pause_worker does.
    def _cancel_on_loop() -> str:
        if manager.cancel_session(session):
            # Says who stopped it, so reflect and distill cannot read this as
            # a worker that failed on its own.
            return f"Worker {worker_id[:8]} cancelled by this session{_age_note(worker_id)}"
        return f"Worker {worker_id[:8]} is not running"

    from core.events import call_on_loop

    return call_on_loop(_cancel_on_loop, loop=(_context or {}).get("_loop"))


def pause_worker(worker_id: str, _context: dict | None = None) -> str:
    """Pause a worker at its next pre-round checkpoint.

    Clears the pause_event (the cooperative signal) and transitions the v2
    state to PAUSE_REQUESTED. The worker's agent loop observes the cleared
    event at `core/agent.py:341` and transitions PAUSE_REQUESTED → PAUSED
    before blocking on `await session.pause_event.wait()`. Pause does not
    interrupt a tool already in flight.
    """
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    from core.events import call_on_loop
    from sessions.manager import get_manager

    result = call_on_loop(get_manager().control_session, worker_id, "pause", loop=(_context or {}).get("_loop"))
    return result["detail"]


def _resume_paused(session, worker_id: str, _context: dict | None = None) -> str:
    from core.events import call_on_loop
    from sessions.manager import get_manager

    result = call_on_loop(get_manager().control_session, worker_id, "resume", loop=(_context or {}).get("_loop"))
    return result["detail"]


def resume_worker(
    worker_id: str,
    note: str = "",
    auto_resume_parent: bool = False,
    _context: dict | None = None,
) -> str:
    """Resume a worker wherever it stopped (spec Feature 5).

    Three cases, one mental model — "bring the worker back to life":
      * PAUSED / PAUSE_REQUESTED → release the pause (original behavior).
      * Mid-turn states → nothing to resume; reports the live state.
      * Terminal (cancelled / errored / round-capped / reaped from memory /
        lost to a server restart) → REVIVE: rehydrate the session from the DB
        (message history, kind allowlist and pinned model persist), validate
        the model still resolves, clear the stale summary stamp, re-attach to
        the parent, and start a continuation turn carrying `note`.

    Non-worker sessions only ever get the pause-release path — the generic
    /resume API endpoint routes through here, and reviving an idle NORMAL
    session would start an unrequested turn.
    """
    worker_id, _id_err = _resolve_worker_id(worker_id, _context)
    if _id_err:
        return _id_err
    from sessions import state_v2 as sv2
    from sessions.manager import get_manager

    manager = get_manager()
    session = manager.get(worker_id)
    row = db.get_session(worker_id)

    if session is not None and session.session_type != "worker":
        return _resume_paused(session, worker_id, _context)

    if session is not None:
        current = sv2._current_state(session)
        if current in (sv2.SessionStateV2.PAUSED, sv2.SessionStateV2.PAUSE_REQUESTED):
            return _resume_paused(session, worker_id, _context)
        if current is sv2.SessionStateV2.AWAITING_USER:
            return (
                f"Worker {worker_id[:8]} is waiting on a question, not paused. "
                "Answer it with message_worker(worker_id, <answer>)."
            )
        if current is not sv2.SessionStateV2.IDLE_READY:
            return f"Worker {worker_id[:8]} is {current.value} — already running; nothing to resume."
        if getattr(session, "_turn_id", 0) == 0 and session.termination_reason is None:
            return f"Worker {worker_id[:8]} is queued and has not started yet; nothing to resume."

    if row is None:
        return f"Worker {worker_id} not found"
    if (row.get("session_type") or "") != "worker":
        return f"Error: {worker_id[:8]} is not a worker session; resume_worker only revives workers."

    # --- Revival path -----------------------------------------------------
    ctx = _context or {}
    loop = ctx.get("_loop")
    if not loop:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return "Error: Cannot resume worker — no event loop available."

    parent_id = row.get("parent_session_id") or ""
    parent = manager.get(parent_id) if parent_id else None

    # Respect the same concurrency cap as spawn — a revival occupies a slot.
    if parent is not None:
        active = _count_active_workers(manager, parent)
        if active >= settings.max_concurrent_workers:
            return (
                f"Error: Max active workers ({settings.max_concurrent_workers}) reached — "
                "await or cancel running workers before resuming this one."
            )

    from core.events import call_on_loop

    def _revive_on_loop() -> str:
        # Hydrate (or reuse) the in-memory session. get_or_create restores
        # state_v2, model_override and the kind allowlist from the row.
        w = manager.get_or_create(worker_id)
        w_state = sv2._current_state(w)
        # A crash can persist a mid-turn state; no task survives a restart,
        # so forcing home is safe — mirrors the boot reconcile sweeps.
        task_alive = w.task is not None and not w.task.done()
        if w_state is not sv2.SessionStateV2.IDLE_READY:
            if task_alive:
                return f"Worker {worker_id[:8]} is {w_state.value} with a live turn; nothing to resume."
            try:
                sv2.transition(w, sv2.SessionStateV2.IDLE_READY, "reaper-unstick")
            except Exception as _e:
                return f"Error: could not reset worker state ({w_state.value}): {_e}"
        w.cancel_requested = False
        w.pause_event.set()
        w.error = None

        # Staleness guard: the pinned model may have been removed since the
        # worker last ran. Fall back to the default rather than dying on the
        # first LLM call — and say so.
        model_note = ""
        if w.model_override:
            try:
                from core.llm.client import get_llm_client

                registry = get_llm_client().router.registry
                resolved = registry.resolve_model_id(w.model_override)
                if not registry.get_model_info(resolved):
                    model_note = (
                        f" NOTE: your previous model '{w.model_override}' is no longer "
                        "available; you are on the default model now."
                    )
                    w.model_override = None
                    db.update_session(worker_id, model_override=None)
            except Exception as _e:
                logger.debug("resume_worker model validation skipped: %s", _e)

        # Re-attach to the parent so check_workers/await_workers see it.
        if parent is not None and worker_id not in parent.worker_ids:
            parent.worker_ids.append(worker_id)
        # Watch-set parity with spawn_worker(auto_resume_parent=True): the
        # revived worker's completion wakes the parent via the normal
        # _on_watched_worker_done path.
        if parent is not None and auto_resume_parent:
            parent._watched_worker_ids.add(worker_id)
            manager._persist_watched(parent)

        # Open run N+1. The previous run's artifact is retired (versioned),
        # not deleted: it would otherwise shadow everything the resumed run
        # produces, and deleting a valid report to make room loses work the
        # parent may still want. The record also moves the transcript boundary,
        # which is what stops run N's verdict certifying run N+1's output.
        from core.extensions.orchestration import report as _report

        # A revived worker runs alongside whatever the parent spawns now, so it
        # joins the parent's open batch, not the one it first ran in.
        _new_run = _report.begin_run(
            worker_id,
            workspace_home=w.workspace_home,
            reason="resume_worker",
            batch=_current_batch(parent_id, parent) if parent_id else None,
        )

        prior = w.termination_reason or ("unknown — memory was reaped or the server restarted")
        w.termination_reason = None
        if parent_id:
            manager.emit(
                parent_id,
                {
                    "type": "worker.resumed",
                    "worker_id": worker_id,
                    "title": row.get("title") or "worker",
                    "kind": row.get("worker_kind") or "",
                    "prior_termination": prior,
                },
            )
        return prior + "|" + model_note + "|" + _new_run["report_path"]

    outcome = call_on_loop(_revive_on_loop, loop=loop)
    if outcome.startswith(("Error:", "Worker ")):
        return outcome
    prior, _sep, _rest = outcome.partition("|")
    model_note, _sep2, report_path = _rest.partition("|")

    # Budget parity with spawn_worker: a parent that revives a worker and then
    # awaits it needs its LLM wall-clock extended past the child's runtime,
    # or the synthesis turn dies on its first acquire.
    if parent is not None:
        try:
            from core.llm.client import extend_session_budget as _extend

            base = float(settings.llm_session_timeout) if settings.llm_session_timeout > 0 else 0.0
            if base > 0:
                _extend(parent_id, min(2 * base, 24 * 3600.0))
        except Exception as _ext_err:
            logger.debug("resume_worker: failed to extend parent budget: %s", _ext_err)

    resume_msg = (
        f"[resumed by resume_worker] Your previous run ended: {prior}.{model_note}\n"
        + (f"Operator note: {note}\n" if note else "")
        + "Your full prior transcript is above (compacted if long). Review what "
        "is already done, then CONTINUE the original task to completion — do not "
        f"start over. The previous report was retired; write this run's report to "
        f"{report_path} when done."
    )
    asyncio.run_coroutine_threadsafe(get_manager().prompt(worker_id, resume_msg), loop)
    return f"Worker {worker_id[:8]} revived (previous end: {prior}) — continuation turn started."


def set_worker_state(worker_id: str, paused: bool, _context: dict | None = None) -> str:
    """Pause or resume a worker. Pass paused=true to pause, paused=false to resume."""
    if paused:
        return pause_worker(worker_id, _context=_context)
    return resume_worker(worker_id, _context=_context)


def _sibling_finding_text(wid: str) -> tuple[str | None, bool]:
    """What a finished worker would share with its siblings, and whether it
    is a harness stamp of its last reply.

    A stamp is read from the stored file, not through get_worker_result:
    the served text adds a label, a written-files block and a footer, which
    is boilerplate to a sibling and would pad a one-line reply past the
    length floor. Nothing here marks the result consumed.
    """
    from core.extensions.orchestration import report as _report

    try:
        ref = _report.resolve_report(wid)
    except Exception:
        ref = None
    if ref is not None:
        try:
            raw = ref.read()
        except OSError:
            raw = ""
        first = raw.split("\n", 1)[0]
        if raw and (_report.is_stamp_header(first) or _report.is_our_stamp(wid, ref)):
            body, _found = _report.strip_stamp_header(raw)
            cut = body.find("Files this worker wrote:")
            if cut != -1:
                body = body[:cut]
            return body.replace("[truncated]", "").strip(), True

    result = get_worker_result(wid, _mark_consumed=False)
    if not result or result.startswith("Worker "):
        return None, False
    content, stamped = _report.strip_stamp_header(result)
    return content, stamped


def cross_pollinate(_context: dict | None = None) -> str:
    """Share completed worker findings with still-running siblings.

    LogAct-inspired supervisor pattern: when one worker discovers a solution,
    propagate it to other active workers so they don't rediscover the same thing.
    Triggered on natural checkpoints (check_workers / await_workers), not polling.

    Delivery: injects a system message into the running worker's message history
    so it appears in the next context compilation. Uses session_messages table
    to track what was already sent (dedup).

    Limits: only between workers of one spawn batch (see _current_batch); a
    stamped last reply under _SIBLING_MIN_STAMP_CHARS, or one with nothing
    beyond its header, is not shared; the stamp header itself is stripped;
    a worker receives at most _SIBLING_MAX_PER_RUN findings per run.

    NOTE: cross_pollinate writes directly to `session_messages` (memory/DB only).
    It does NOT go through `manager.prompt()`, does NOT trigger a new turn, and
    does NOT produce a state_v2 transition. A future maintainer wondering why
    a message appears in a worker's history without a corresponding
    session.state_changed event should look here first.
    """
    ctx = _context or {}
    parent_id = ctx.get("session_id", "")
    if not parent_id:
        return "Error: No session context"

    from sessions.manager import get_manager

    manager = get_manager()
    parent = manager.get(parent_id)
    if not parent or len(parent.worker_ids) < 2:
        return "Cross-pollination requires 2+ workers."

    # Classify workers: completed (with output) vs still running
    completed = []
    running = []
    for wid in parent.worker_ids:
        status = manager.get_status(wid)
        state = status.get("status", "unknown")
        if state in ("idle", "unknown") and _worker_has_output(wid):
            completed.append(wid)
        elif state in ("scouting", "processing"):
            running.append(wid)

    if not completed or not running:
        return "No cross-pollination needed (no completed+running workers simultaneously)."

    # Track what we've already cross-pollinated (source_worker → set of recipient_workers)
    # Use session_messages table as the dedup ledger
    from db.models import connect_sessions

    already_sent: set[tuple[str, str]] = set()
    with connect_sessions() as conn:
        rows = conn.execute(
            """SELECT sender_id, recipient_id FROM session_messages
               WHERE message_type = 'cross_pollinate'
               AND sender_id IN ({})""".format(",".join("?" * len(completed))),
            completed,
        ).fetchall()
        for r in rows:
            already_sent.add((r["sender_id"], r["recipient_id"]))

    from core.extensions.orchestration import report as _report

    def _batch_of(wid: str) -> str:
        return ((_report.load_run(wid) or {}).get("batch")) or ""

    # Only siblings of one spawn batch share findings. A worker with no batch
    # on record (spawned before batches existed) shares with no one.
    running_batch = {rwid: _batch_of(rwid) for rwid in running}
    running = [rwid for rwid in running if running_batch[rwid]]
    if not running:
        return "No new findings to cross-pollinate."

    # How many sibling findings each running worker has had in its current run.
    received: dict[str, int] = {}
    with connect_sessions() as conn:
        for rwid in running:
            started = (_report.load_run(rwid) or {}).get("started_at") or ""
            row = conn.execute(
                """SELECT COUNT(*) AS n FROM session_messages
                   WHERE message_type = 'cross_pollinate'
                   AND recipient_id = ? AND created_at >= ?""",
                (rwid, started),
            ).fetchone()
            received[rwid] = int(row["n"] if row else 0)

    # Extract key findings from completed workers and deliver to running ones.
    # Quality gate: only cross-pollinate from workers whose reflect verdict was
    # 'pass'. An escalated / retry / missing reflect means the work isn't
    # trusted — broadcasting it poisons siblings (real case: a preamble-only
    # worker was cross-pollinated and seeded confusion in parallel workers).
    sent_count = 0

    for cwid in completed:
        batch = _batch_of(cwid)
        targets = [
            rwid
            for rwid in running
            if running_batch[rwid] == batch
            and (cwid, rwid) not in already_sent
            and received[rwid] < _SIBLING_MAX_PER_RUN
        ]
        if not batch or not targets:
            continue
        # Run-scoped, like every other reader: a pass that graded an earlier
        # run of a resumed worker is not a licence to broadcast this run's
        # findings to its siblings.
        reflect, _stale, _seq = _report.run_scoped_reflect(cwid)
        if not reflect or reflect.get("verdict") not in ("pass", "unchecked"):
            logger.info(
                "Skipping cross-pollination from worker %s — reflect verdict=%s " "(only 'pass' is propagated)",
                cwid[:8],
                (reflect or {}).get("verdict"),
            )
            continue

        content, stamped = _sibling_finding_text(cwid)
        if content is None:
            continue  # No useful output or error message
        # A stamped last reply with little in it ("A done") is not worth an
        # interruption, and one with nothing beyond the header never is.
        if not content or (stamped and len(content) < _SIBLING_MIN_STAMP_CHARS):
            logger.info("Skipping cross-pollination from worker %s — stamped reply too short", cwid[:8])
            continue

        session_info = db.get_session(cwid)
        title = session_info.get("title", "worker") if session_info else "worker"
        summary = content[:_SIBLING_PREVIEW_CHARS]

        for rwid in targets:
            if received[rwid] >= _SIBLING_MAX_PER_RUN:
                continue

            finding_msg = (
                f'[Sibling worker finding — "{title}"]\n{summary}\n'
                f"Use this context if relevant to your task. Ignore if not applicable."
            )

            # Inject as a system message into the running worker's conversation
            db.add_message(rwid, "system", finding_msg)

            # Record in session_messages for dedup tracking
            db.send_session_message(
                sender_id=cwid,
                recipient_id=rwid,
                message_type="cross_pollinate",
                payload=title,
            )
            received[rwid] += 1
            sent_count += 1

    if sent_count:
        return f"Cross-pollinated {sent_count} finding(s) from {len(completed)} completed worker(s) to {len(running)} running worker(s)."
    return "No new findings to cross-pollinate."


def notify_parent(
    message: str = "",
    findings_summary: str = "",
    _context: dict | None = None,
) -> str:
    """Push a message from this worker up to the parent session (Gap 4).

    Routing is state-aware (mirrors message_worker in reverse):
      * Parent IDLE_READY / AWAITING_WORKERS / AWAITING_USER → manager.prompt()
        with origin="worker" starts (or queues) a turn for the notification.
      * Parent mid-turn (SCOUTING/PROCESSING/etc.) → manager.steer() with
        origin="worker": an injected correction the parent reads before its
        next model call. A parent blocked in await_workers is woken for it.
      * No parent → returns an error.

    Only callable from worker sessions (not in any denied_session_types set).
    """
    ctx = _context or {}
    session_id = ctx.get("session_id", "")

    from sessions.manager import get_manager

    manager = get_manager()
    worker_obj = manager.get(session_id)
    if not worker_obj or worker_obj.session_type != "worker":
        return "Error: notify_parent can only be called from a worker session"

    parent_id = worker_obj.parent_session_id
    if not parent_id:
        return "Error: this worker has no parent session"
    parent = manager.get(parent_id)
    if not parent:
        return f"Error: parent session {parent_id[:8]} not found (may have been reaped)"

    # Always labelled: the parent must be able to tell a worker's words from
    # the user's, and readers of old rows key on this prefix.
    full_msg = f"[Worker {session_id[:8]} notification]\n{message}"
    if findings_summary:
        full_msg += f"\n\nFindings: {findings_summary}"

    from sessions import state_v2 as sv2

    parent_v2 = sv2._current_state(parent)
    loop = ctx.get("_loop")
    if not loop:
        return "Error: no event loop in context — cannot deliver to the parent"

    idle_states = (
        sv2.SessionStateV2.IDLE_READY,
        sv2.SessionStateV2.AWAITING_WORKERS,
        sv2.SessionStateV2.AWAITING_USER,
    )
    # Mid-turn, the message goes through steer — the same path a user's
    # correction takes — so it is stamped injected/pending, the compiler shows
    # it in the live turn and it is marked consumed once a model call read it.
    # A bare user row written here used to be hidden by the compiler and later
    # read as an orphan that opened a stale turn. Idle, it starts (or queues)
    # a turn of its own, marked as a worker's so nothing takes it for the user.
    if parent_v2 in idle_states:
        delivery = manager.prompt(parent_id, full_msg, origin="worker")
    else:
        delivery = manager.steer(parent_id, full_msg, origin="worker")

    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if current_loop is loop:
        # On the loop the outcome cannot be awaited without deadlocking on the
        # parent's lock; deliver detached and say so.
        async def _detached() -> None:
            try:
                await delivery
                parent.worker_notify_seq += 1
            except Exception as e:  # noqa: BLE001 — logged, the worker already returned
                logger.warning("notify_parent: detached delivery to %s failed: %s", parent_id[:8], e)

        manager._spawn_detached(_detached(), "notify-parent")
        return f"Queued for parent {parent_id[:8]}; not yet confirmed delivered."

    future = asyncio.run_coroutine_threadsafe(delivery, loop)
    try:
        result = future.result(timeout=STEER_DELIVERY_TIMEOUT)
    except TimeoutError:
        future.cancel()
        return (
            f"Error: message to parent {parent_id[:8]} was NOT delivered — the delivery timed out "
            f"after {STEER_DELIVERY_TIMEOUT}s and has been cancelled. Retrying is safe."
        )
    # steer returns a dict, prompt an Admission.
    if isinstance(result, dict):
        status, reason = result.get("status"), result.get("reason") or ""
    else:
        status, reason = getattr(result, "outcome", ""), getattr(result, "reason", "") or ""
    if status == "rejected":
        return f"Refused: the parent did not take the message ({reason}). It is safe to send it again."

    # Bumped only after the row exists, so a woken await always finds it.
    # steer and prompt emit their own events.
    parent.worker_notify_seq += 1
    if status == "injected":
        if parent.blocking_await_active:
            return (
                f"Delivered to parent {parent_id[:8]}: the parent is waiting on workers and is woken "
                "for it; it reads the message before its next model call."
            )
        return f"Delivered to parent {parent_id[:8]}: the parent reads it before its next model call."
    if status == "started":
        return f"Delivered to parent {parent_id[:8]}: it starts a new parent turn."
    return f"Queued for parent {parent_id[:8]}: it reads the message when its current turn ends."


def register(reg) -> None:
    """Register orchestration extension tools."""
    common = {"category": "orchestration", "source": "extension", "denied_session_types": {"worker"}}
    orch_tags = ["parallel", "worker", "orchestrate", "delegate", "concurrent", "spawn", "multi"]

    from core.extensions.orchestration.kinds import builtin_kind_names

    reg.register(
        name="spawn_worker",
        func=spawn_worker,
        description=(
            "Spawn a worker agent for a subtask. Worker runs in fresh context with its own scout. "
            "Leave model empty for the local default model; a paid model needs model_reason, and "
            "should be the cheapest one that can do the subtask. Returns worker ID. "
            f"kind selects a typed worker bundle ({', '.join(builtin_kind_names())}) — a role "
            "preamble, a task-appropriate tool allowlist and a verification gate; prefer a kind "
            "over a free-form charter when one fits. "
            "Set auto_resume_parent=True to add this worker to the parent watch-set so the parent "
            "auto-resumes when all watched workers finish (use with await_workers suspend=True). "
            "Concurrency cap: configurable via max_concurrent_workers (default 5). When the cap is "
            "hit, spawn returns an error immediately — there is no queue. For embarrassingly-parallel "
            "work like N chunks: spawn up to the cap, call await_workers (suspend=True for cron/long "
            "tasks), then spawn the next batch."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_description": {"type": "string", "description": "Detailed task for the worker"},
                "title": {"type": "string", "description": "Short title for the worker"},
                "model": {
                    "type": "string",
                    "description": (
                        "Leave empty for the local default model. Set it only for a subtask the local "
                        "model cannot do; a paid model needs model_reason. Pick the cheapest model "
                        "that can do the subtask."
                    ),
                },
                "model_reason": {
                    "type": "string",
                    "enum": ["", "capability", "stuck", "user_request"],
                    "description": (
                        "Required for a paid model: capability (the subtask needs vision, audio or a "
                        "larger context than the current model has), stuck (this task has failed on the "
                        "local model), or user_request (the user asked for it). Checked by the harness."
                    ),
                },
                "kind": {
                    "type": "string",
                    "description": (
                        "Optional typed worker kind: "
                        + ", ".join(builtin_kind_names())
                        + " (or a custom kind from data/worker_kinds/). Empty = untyped."
                    ),
                },
                "auto_resume_parent": {
                    "type": "boolean",
                    "description": "Add worker to parent watch-set for auto-resume (default false)",
                },
            },
            "required": ["task_description"],
        },
        tags=orch_tags + ["spawn", "create", "start", "kind", "typed"],
        timeout=60,
        parallel_safe=False,
        safety_level="safe",
        **common,
    )
    reg.register(
        name="resume_worker",
        func=resume_worker,
        description=(
            "Resume a worker wherever it stopped. A paused worker is released; a "
            "cancelled, errored, round-capped, reaped or restart-lost worker is REVIVED: "
            "its persisted history, kind and model are rehydrated and a continuation "
            "turn starts from where it left off (optionally carrying your note). "
            "Cheaper than a new spawn_worker when the prior partial work is worth keeping."
        ),
        parameters={
            "type": "object",
            "properties": {
                "worker_id": {"type": "string", "description": "Worker session ID"},
                "note": {
                    "type": "string",
                    "description": "Optional guidance injected into the continuation turn",
                },
                "auto_resume_parent": {
                    "type": "boolean",
                    "description": (
                        "Add the revived worker to the parent watch-set so the parent "
                        "auto-resumes when it finishes (default false; same contract as spawn_worker)"
                    ),
                },
            },
            "required": ["worker_id"],
        },
        tags=orch_tags + ["resume", "revive", "continue", "rehydrate", "restart"],
        timeout=30,
        parallel_safe=False,
        safety_level="safe",
        **common,
    )
    reg.register(
        name="check_workers",
        func=check_workers,
        description="Check status of all workers (running/done/stalled).",
        parameters={"type": "object", "properties": {}},
        tags=orch_tags + ["status", "check", "monitor"],
        timeout=15,
        parallel_safe=True,
        idempotent=False,  # a poll's answer changes between rounds — never dedup-cache it
        **common,
    )
    reg.register(
        name="get_worker_result",
        func=get_worker_result,
        description=(
            "Get the final summary from a completed worker. If the worker's "
            "reflect verdict was not 'pass' the result is prefixed with an "
            "UNVERIFIED/ESCALATED header — call get_worker_transcript to "
            "inspect the full work stream before trusting the output."
        ),
        parameters={
            "type": "object",
            "properties": {"worker_id": {"type": "string", "description": "Worker session ID"}},
            "required": ["worker_id"],
        },
        tags=orch_tags + ["result", "output", "summary"],
        timeout=30,
        parallel_safe=True,
        **common,
    )
    reg.register(
        name="get_worker_transcript",
        func=get_worker_transcript,
        description=(
            "Read a worker's message stream (user, scout, assistant texts, tool "
            "calls with arguments, tool results, reflect), one id-addressed line "
            "per message. Use when get_worker_result returns an "
            "UNVERIFIED/ESCALATED summary or clips a long report. select='tail' "
            "reads the END of the stream — that is where a worker's deliverable "
            "is; after_id/before_id page through it; message_id reads one row whole."
        ),
        parameters={
            "type": "object",
            "properties": {
                "worker_id": {"type": "string", "description": "Worker session ID"},
                "include_tool_results": {
                    "type": "boolean",
                    "description": "Include tool result messages (default true)",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Max total chars to return (default 30000)",
                },
                "select": {
                    "type": "string",
                    "enum": ["head", "tail"],
                    "description": (
                        "'head' (default) reads from the start; 'tail' reads the END — "
                        "use it to reach a long worker's final report."
                    ),
                },
                "after_id": {"type": "integer", "description": "Only messages with id above this"},
                "before_id": {"type": "integer", "description": "Only messages with id below this"},
                "message_id": {
                    "type": "integer",
                    "description": "Return exactly this message, unclipped (what a [clipped ...] pointer names)",
                },
            },
            "required": ["worker_id"],
        },
        tags=orch_tags + ["transcript", "history", "stream", "debug"],
        timeout=30,
        parallel_safe=True,
        **common,
    )
    reg.register(
        name="await_workers",
        func=await_workers,
        description=(
            "Wait for workers to complete. Prefer suspend=True: it exits the agent loop at once, "
            "spends no time waiting, and you are resumed when all watched workers finish "
            "(spawn them with auto_resume_parent=True). "
            "Blocking mode (default) returns on the FIRST finished worker, a worker's message or a "
            "user message, and says how many are still running; call it again to keep waiting. "
            "worker_ids + min_done: return once N of those workers finish."
        ),
        parameters={
            "type": "object",
            "properties": {
                "stale_threshold": {"type": "integer", "description": "Seconds of inactivity = stalled (default 120)"},
                "worker_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Specific worker IDs to wait for (default: all)",
                },
                "min_done": {
                    "type": "integer",
                    "description": "Return as soon as this many workers complete (0 = wait for all)",
                },
                "suspend": {
                    "type": "boolean",
                    "description": "Suspend parent session until workers complete instead of blocking (default false)",
                },
            },
        },
        tags=orch_tags + ["wait", "block", "sync", "suspend"],
        timeout=1800,
        parallel_safe=False,
        long_poll=True,
        idempotent=False,  # waiting again is a new wait, not a cached answer
        **common,
    )
    reg.register(
        name="notify_parent",
        func=notify_parent,
        description=(
            "Push a message or findings summary from this worker up to the parent session. "
            "Use when you discover something the parent needs immediately, before all workers finish. "
            "Parent idle → starts a new turn. Parent busy → it reads the message before its next "
            "model call; a parent waiting in await_workers is woken for it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "Message to send to the parent"},
                "findings_summary": {"type": "string", "description": "Optional structured findings summary"},
            },
            "required": ["message"],
        },
        tags=orch_tags + ["notify", "message", "push", "communicate"],
        timeout=15,
        parallel_safe=False,
        safety_level="safe",
        category="orchestration",
        source="extension",
    )
    reg.register(
        name="message_worker",
        func=message_worker,
        description="Send a fire-and-forget message to a running worker.",
        parameters={
            "type": "object",
            "properties": {
                "worker_id": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["worker_id", "message"],
        },
        tags=orch_tags + ["message", "send", "communicate"],
        timeout=15,
        parallel_safe=False,
        safety_level="safe",
        **common,
    )
    reg.register(
        name="cancel_worker",
        func=cancel_worker,
        description="Cancel a running worker.",
        parameters={"type": "object", "properties": {"worker_id": {"type": "string"}}, "required": ["worker_id"]},
        tags=orch_tags + ["cancel", "stop", "kill"],
        timeout=15,
        parallel_safe=False,
        safety_level="safe",
        **common,
    )
    reg.register(
        name="set_worker_state",
        func=set_worker_state,
        description=(
            "Pause or resume a worker. Pass paused=true to pause at next checkpoint, "
            "paused=false to resume (a terminated worker is revived — see resume_worker)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "worker_id": {"type": "string"},
                "paused": {"type": "boolean", "description": "true to pause, false to resume"},
            },
            "required": ["worker_id", "paused"],
        },
        tags=orch_tags + ["pause", "resume", "suspend", "continue", "unpause"],
        timeout=15,
        parallel_safe=False,
        **common,
    )
