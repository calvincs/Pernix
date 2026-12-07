"""Pernix — Post-task hooks: auto-title, memory distillation, gates, turn close.

Every DB read here runs off the event loop. Post-hooks fire at the tail of
each turn while other sessions are mid-stream, and several of these load the
full transcript — with 100KB tool results that is enough to freeze every
session's SSE for the duration if done inline.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from config import settings
from db import models as db

logger = logging.getLogger("pernix.sessions.hooks")

# How much of the transcript tail _maybe_reflect loads. A single turn —
# scout row, assistant rounds, tool results, reflect row — is far smaller
# than this even for a long tool loop, so the window comfortably covers the
# turn while keeping the read bounded on a long-lived session.
REFLECT_TAIL_MESSAGES = 400

# Sessions with a distill task running, and the newest request that arrived
# during it. Loop-only state, see _schedule_distill.
_distill_running: set[str] = set()
_distill_rerun: dict[str, dict] = {}


def _strip_thinking(text: str) -> str:
    """Strip LLM thinking/reasoning blocks from response content.

    Handles <think>...</think> tags and 'Thinking Process:' style prefixes
    that thinking models emit before the actual answer.
    """
    # Remove <think>...</think> blocks (greedy, handles multiline)
    text = re.sub(r"<think>.*?</think>\s*", "", text, flags=re.DOTALL)
    # If a TITLE: line exists, strip everything before it
    m = re.search(r"^(TITLE:.*)", text, flags=re.MULTILINE)
    if m:
        text = text[m.start() :]
    return text.strip()


async def run_post_task_hooks(session_id: str, emit=None, session_obj=None) -> None:
    """Run all post-task hooks for a completed session turn.

    Args:
        emit: Optional callback(event_dict) to emit SSE events.
        session_obj: Optional AgentSession for Reflect state tracking.
    """
    # The work below is for this one session: carry its incognito mark (or
    # the lack of one) into every task started from here. Set, not assumed:
    # the caller's context may hold another session's value.
    from core import incognito as _incognito

    _incognito.set_turn(_incognito.root_of(session_id))

    session = await asyncio.to_thread(db.get_session, session_id)
    if not session:
        return

    # Auto-title if still default
    if session["title"] == "New session":
        await _auto_title(session_id, emit=emit)

    # Clean up any stale questions (answered inline or moot after turn completed)
    await _cleanup_stale_questions(session_id, session_obj=session_obj)

    # Memory distillation. Never awaited here: it is an LLM call that took up
    # to ~100 s, and a user's next message waits for FINALIZING to end.
    _schedule_distill(session_id, session, session_obj)

    # Deterministic gates (plan 3a): run in FINALIZING immediately before
    # Reflect, once per attempt (they re-run on every reflect retry — the
    # unchanged-watch_paths guard exists for exactly that). Results feed the
    # clamp inside reflect; when reflect doesn't run, a failing gate
    # requests the retry directly.
    gate_results: list = []
    if settings.gates_enabled and session_obj:
        gate_results = await _run_turn_gates(session_id, session, session_obj, emit=emit)

    # Deterministic worker checks: they fill the result header the parent
    # reads, and a missing named deliverable joins the gates as a failure.
    checks: dict = {}
    if session_obj and settings.worker_checks_enabled and session.get("session_type") == "worker":
        gate_results = await _run_worker_checks(session_id, session_obj, gate_results, out=checks)

    # Turn close: one post-mortem per attempt, derived from the gates, the
    # worker checks and the termination reason. No model call.
    if session_obj:
        await _close_turn(session_id, session_obj, gate_results, checks)

    # Retry on a failing gate or worker check: the only retry trigger. No
    # model grades the turn.
    if gate_results and session_obj:
        await _apply_gate_retry(session_id, session, session_obj, gate_results, emit=emit)


async def _close_turn(session_id: str, session_obj, gate_results: list, checks: dict) -> None:
    """Write the turn's deterministic post-mortem. A turn suspended on the
    user or cancelled has no outcome to record yet."""
    from core.turn_close import close_turn
    from sessions import state_v2 as sv2

    reason = getattr(session_obj, "termination_reason", None)
    try:
        if sv2._current_state(session_obj) is sv2.SessionStateV2.AWAITING_USER or reason == "cancelled":
            return
    except Exception as e:
        logger.debug("turn close state probe failed for %s: %s", session_id, e)
    turn = getattr(session_obj, "turn", None)
    if turn is None:
        return
    await asyncio.to_thread(
        close_turn,
        session_id,
        attempt=turn.reflect_count + 1,
        gate_results=gate_results,
        checks=checks or None,
        termination_reason=reason,
        errored=bool(getattr(session_obj, "error", None)),
        scout_report=getattr(session_obj, "last_scout_report", None),
        tool_summary=dict(turn.tool_summary or {}) or None,
        tool_summary_attempts=[dict(a) for a in (turn.tool_summary_attempts or [])] or None,
        turn_user_msg_id=getattr(session_obj, "current_turn_user_msg_id", None),
    )


def _worker_task_text(session_id: str, tail: list[dict], turn_msg_id: int | None) -> tuple[str, str]:
    """(full task, this turn's own text). The full task is the spawn task (the
    worker's first user row) plus this turn's user row when it differs (a
    resume_worker follow-up); the second item is that follow-up alone, or "".
    Blocking DB read."""
    parts: list[str] = []
    try:
        with db.connect_sessions() as conn:
            row = conn.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                (session_id,),
            ).fetchone()
        if row and row[0]:
            parts.append(row[0])
    except Exception as e:
        logger.debug("worker task lookup failed for %s: %s", session_id, e)
    cur = next((m for m in tail if m.get("id") == turn_msg_id and m.get("role") == "user"), None)
    turn_text = ""
    if cur and cur.get("content") and cur["content"] not in parts:
        parts.append(cur["content"])
        turn_text = cur["content"]
    return "\n\n".join(parts), turn_text


def _worker_check_scope(session_id: str, ws: Path, override: bool) -> tuple[list[Path], float | None, float | None]:
    """Where to look for a worker's deliverables, and since when they count.

    Roots: an override workspace alone; else the worker's own home first (its
    relative writes land there), then the shared workspace. Times: the
    session's creation (for files the spawn task names: run 1 may have
    written them) and the current run's start (for files only this turn's
    follow-up names; begin_run fires on every message/resume). Blocking."""
    from core.extensions.orchestration import report as _report

    roots: list[Path] = [ws]
    if not override:
        try:
            roots = list(_report.search_roots(session_id)) or [ws]
        except Exception as e:
            logger.debug("worker check roots failed for %s: %s", session_id, e)
    created: float | None = None
    run_start: float | None = None
    try:
        created = _report._epoch((db.get_session(session_id) or {}).get("created_at"))
        run_start = _report._epoch((_report.load_run(session_id) or {}).get("started_at"))
    except Exception as e:
        logger.debug("worker run start lookup failed for %s: %s", session_id, e)
    return roots, created, run_start


async def _run_worker_checks(session_id: str, session_obj, gate_results: list, out: dict | None = None) -> list:
    """Run core.worker_checks for this turn, record the result, and return the
    gate list — plus a synthetic failing gate when a named deliverable is
    missing on the first attempt (one automatic retry, never more)."""
    from core import worker_checks as wc
    from core.reflect import _effective_workspace, _messages_since_attempt_start

    try:
        messages = await asyncio.to_thread(db.get_messages, session_id, last=REFLECT_TAIL_MESSAGES)
        turn_msg_id = getattr(session_obj, "current_turn_user_msg_id", None)
        task, turn_task = await asyncio.to_thread(_worker_task_text, session_id, messages, turn_msg_id)
        final_reply = next(
            (m["content"] for m in reversed(messages) if m["role"] == "assistant" and m.get("content")), ""
        )
        attempt_msgs = _messages_since_attempt_start(messages, turn_msg_id)
        ws, override = _effective_workspace(session_id)
        roots, created, run_start = await asyncio.to_thread(_worker_check_scope, session_id, Path(ws), override)
        checks = await asyncio.to_thread(
            wc.run_checks,
            session_id,
            task=task,
            final_reply=final_reply,
            attempt_msgs=attempt_msgs,
            workspace=Path(ws),
            gate_results=gate_results,
            roots=roots,
            run_started=created,
            turn_task=turn_task,
            turn_started=run_start or created,
        )
    except Exception as e:
        logger.warning("Worker checks failed for %s: %s", session_id, e)
        return gate_results
    if out is not None:
        out.update(checks)
    gates = list(gate_results or [])
    if checks["deliverables_missing"] and settings.worker_deliverable_retry and session_obj.turn.reflect_count == 0:
        gates.append(wc.missing_deliverable_gate(checks["deliverables_missing"], checks.get("deliverables_stale")))
    if checks.get("over_budget") and settings.worker_deliverable_retry and session_obj.turn.reflect_count == 0:
        gates.append(wc.size_budget_gate(checks["over_budget"]))
    row = wc.checks_row(checks)
    try:
        await asyncio.to_thread(db.add_message, session_id, "reflect", wc.dumps(row))
    except Exception as e:
        logger.debug("Worker checks row insert failed for %s: %s", session_id, e)
    logger.info("Worker checks for %s: %s (%s)", session_id, row["verdict"], row["reasoning"][:200])
    return gates


async def _cleanup_stale_questions(session_id: str, session_obj=None) -> None:
    """Delete questions that the user answered inline (bypassing the modal).

    A question is stale if a user message was sent AFTER the question was created,
    meaning the conversation continued without using the question answer flow.
    Questions from the current turn are NOT deleted — the user hasn't seen them yet.
    """
    questions = db.get_questions(session_id)
    if not questions:
        return

    last_user_ts = db.get_last_message_at(session_id, "user")
    if not last_user_ts:
        return
    cleaned = 0
    for q in questions:
        if q.get("created_at", "") < last_user_ts:
            db.delete_question(q["id"])
            cleaned += 1

    if cleaned:
        # If every stale question was cleaned and the session is still parked
        # in AWAITING_USER, transition it out via question-dismissed so the
        # state machine agrees with the DB (no outstanding question rows).
        remaining = db.get_questions(session_id)
        if not remaining and session_obj:
            from sessions import state_v2 as sv2

            if sv2._current_state(session_obj) is sv2.SessionStateV2.AWAITING_USER:
                try:
                    sv2.transition(
                        session_obj,
                        sv2.SessionStateV2.IDLE_READY,
                        "question-dismissed",
                    )
                except Exception as e:
                    logger.error("stale-question cleanup transition failed: %s", e)
        logger.info("Cleaned up %d stale question(s) for session %s", cleaned, session_id)


async def _auto_title(session_id: str, emit=None) -> None:
    """Generate a session title and subtitle from the first user+assistant exchange."""
    # Full read: the title comes from the FIRST exchange, so `last=` can't
    # bound it. Off-loop instead.
    messages = await asyncio.to_thread(db.get_messages, session_id)
    user_msgs = [m for m in messages if m["role"] == "user"]
    if not user_msgs:
        return

    # Build context from first exchange — assistant response reveals actual topic
    asst_msgs = [m for m in messages if m["role"] == "assistant"]
    context_parts = [f"User: {user_msgs[0]['content'][:300]}"]
    if asst_msgs:
        context_parts.append(f"Assistant: {asst_msgs[0]['content'][:300]}")
    context = "\n".join(context_parts)

    try:
        from core.llm.client import get_llm_client

        client = get_llm_client()
        model = settings.background_model or settings.llm_model

        system_prompt = (
            "Generate two things for this conversation:\n"
            "1. TITLE: A concise title (3-6 words) capturing the specific intent. "
            "Use an action verb for requests (e.g. 'Fix nginx proxy timeout'). "
            "For questions, lead with the topic (e.g. 'Redis caching strategies').\n"
            "2. SUBTITLE: A brief phrase (3-5 words) describing the task area or domain "
            "(e.g. 'backend api debugging', 'weather data lookup', 'ui component styling').\n\n"
            "Reply in exactly this format, nothing else:\n"
            "TITLE: <title>\n"
            "SUBTITLE: <subtitle>"
        )

        from core.llm import reasoning as reasoning_mod
        from core.llm.client import chat_with_backup

        with reasoning_mod.background_work():
            response = await chat_with_backup(
                client,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": context},
                ],
                model=model,
                max_tokens=300,
            )
        raw = _strip_thinking(response.content)
        title = ""
        subtitle = ""
        for line in raw.split("\n"):
            line = line.strip()
            if line.upper().startswith("TITLE:"):
                title = line[6:].strip().strip("\"'")[:60]
            elif line.upper().startswith("SUBTITLE:"):
                subtitle = line[9:].strip().strip("\"'")[:40]

        # Fallback: if model didn't follow format, use whole response
        # BUT reject thinking/reasoning garbage
        if not title:
            candidate = raw.strip().strip("\"'")[:60]
            if not re.match(r"^(Thinking|Thought|<think|Step \d|1\.|I need to)", candidate, re.IGNORECASE):
                title = candidate

        if title:
            updates = {"title": title}
            if subtitle:
                updates["subtitle"] = subtitle
            db.update_session(session_id, **updates)
            logger.debug("Auto-titled session %s: %s [%s]", session_id, title, subtitle)
            if emit:
                emit({"type": "session.title", "title": title, "subtitle": subtitle})
    except Exception as e:
        logger.warning("Auto-title failed for %s: %s", session_id, e)


def _schedule_distill(session_id: str, session: dict, session_obj=None) -> None:
    """Distill in the background, one run per session at a time.

    Two overlapping runs would read the same watermark and save the same
    entries twice. A turn that ends during a run asks for one more pass, so
    its messages are not left waiting for the next turn. Dying mid-run is
    safe: the watermark only moves after a chunk is stored.
    """
    if session_id in _distill_running:
        _distill_rerun[session_id] = session
        return
    from sessions.manager import get_manager

    _distill_running.add(session_id)
    # Same protection as post-hooks: keeps the reaper and snooze off the session.
    if session_obj:
        session_obj.add_background_ref()
    get_manager()._spawn_detached(
        _distill_task(session_id, session, session_obj),
        f"distill:{session_id[:12]}",
    )


async def _distill_task(session_id: str, session: dict, session_obj=None) -> None:
    try:
        current: dict | None = session
        while current is not None:
            try:
                await _maybe_distill(session_id, current)
            except Exception as e:
                logger.warning("Distillation failed for %s: %s", session_id, e)
            current = _distill_rerun.pop(session_id, None)
    finally:
        _distill_running.discard(session_id)
        _distill_rerun.pop(session_id, None)
        if session_obj:
            session_obj.remove_background_ref()


async def _maybe_distill(session_id: str, session: dict) -> None:
    """Trigger memory distillation if session qualifies."""
    if not settings.memory_recall:
        return
    # Canary isolation (plan §5): memory writes are disabled for synthetic
    # runs — reads stay (recall quality is part of what canaries measure).
    if session.get("session_type") == "canary":
        return
    # Incognito: nothing from the session becomes memory.
    from core import incognito

    if session.get("incognito_root") or incognito.is_incognito(session_id):
        return

    # Full read: distill_session summarizes the whole session. Off-loop.
    messages = await asyncio.to_thread(db.get_messages, session_id)
    substantive = [m for m in messages if m["role"] in ("user", "assistant")]

    # Quality gate: need enough substance to distill
    if len(substantive) < 4:
        return
    total_chars = sum(len(m.get("content", "")) for m in substantive)
    if total_chars < 500:
        return

    try:
        from core.memory.distill import distill_session

        await distill_session(
            session_id=session_id,
            title=session.get("title", ""),
            messages=messages,
            session_type=session.get("session_type", "normal"),
        )
    except Exception as e:
        logger.warning("Distillation failed for %s: %s", session_id, e)


async def _run_turn_gates(session_id: str, session: dict, session_obj, emit=None) -> list:
    """Execute this attempt's gates (blocking runner via to_thread), persist
    a transcript-visible eval row, emit SSE, log the outcomes to the standing
    ledgers. Never raises."""
    import json as _json

    from core.gates import run_gates_for_turn

    try:
        attempt = session_obj.turn.reflect_count + 1
        results = await asyncio.to_thread(run_gates_for_turn, session_id, session_obj, attempt)
    except Exception as e:
        logger.warning("Gate execution failed for %s: %s", session_id, e)
        return []
    if not results:
        return []
    failed = [r for r in results if not r.passed]

    # A gate that could not RUN is a defect in the gate, not a failure of the
    # turn. It no longer clamps the verdict or forces a retry (core.gates
    # .failing excludes it), so this is the only channel that tells the agent
    # its check has been verifying nothing — carried to the next turn's scout
    # via reflect_lessons, the same way retry guidance travels.
    try:
        from core.gates import format_broken_notice

        notice = format_broken_notice(results)
        if notice:
            existing = session_obj.turn.reflect_lessons or ""
            if notice not in existing:
                session_obj.turn.reflect_lessons = (existing + "\n\n" + notice).strip()
            logger.info("Gate(s) broken for %s — notice carried to the next turn", session_id)
    except Exception as e:
        logger.debug("Broken-gate notice skipped for %s: %s", session_id, e)
    try:
        await asyncio.to_thread(
            db.add_message,
            session_id,
            "eval",
            _json.dumps({"kind": "gate", "attempt": attempt, "gates": [r.to_payload() for r in results]}),
        )
    except Exception as e:
        logger.debug("Gate eval-row insert skipped: %s", e)
    if emit:
        emit(
            {
                "type": "gates.done",
                "attempt": attempt,
                "total": len(results),
                "failed": len(failed),
                "names_failed": [r.name for r in failed],
                "names_broken": [r.name for r in results if r.broken],
            }
        )
    return results


def _same_failure_repeating(session_id: str, turn_started_iso: str | None = None) -> str | None:
    """Cross-retry circuit breaker predicate (audit P1f).

    Returns a short human-readable signature when the two most recent
    post-mortems for this session are both 'retry' verdicts with the same
    failure_cause and near-identical reasoning — i.e. the retry mechanism is
    reproducing the failure rather than correcting it. Callers only invoke
    this once reflect_count >= 2, so both rows belong to the current turn.
    Field case 2072ab68cfd4: ten consecutive retries, byte-similar reasoning
    ("spawned workers against explicit scout instruction") every time.
    """
    import json as _json
    from difflib import SequenceMatcher

    from db import models as db

    try:
        pms = db.list_post_mortems(session_id=session_id, limit=2)
    except Exception:
        return None
    if len(pms) < 2:
        return None
    a, b = pms[0], pms[1]
    # Turn scoping: the second row can belong to a previous turn, and
    # gate-failure texts are templated enough to false-trip the breaker.
    # Both rows must postdate this turn's user message.
    if turn_started_iso and (a.get("created_at", "") < turn_started_iso or b.get("created_at", "") < turn_started_iso):
        return None
    if a.get("verdict") != "retry" or b.get("verdict") != "retry":
        return None
    if a.get("failure_cause") != b.get("failure_cause"):
        return None

    def _txt(pm: dict) -> str:
        try:
            p = _json.loads(pm.get("payload_json") or "{}")
        except Exception:
            p = {}
        return ((p.get("reasoning") or "") + " " + (p.get("diagnostic") or "")).strip().lower()

    ta, tb = _txt(a), _txt(b)
    if not ta or not tb:
        return None
    if SequenceMatcher(None, ta, tb).ratio() < 0.7:
        return None
    return f"cause={a.get('failure_cause')}: {ta[:160]}"


async def _apply_gate_retry(session_id: str, session: dict, session_obj, gate_results, emit=None) -> None:
    """A failing gate or worker check requests a retry, up to the retry cap.

    AWAITING_USER and errored turns get none: waiting on a human is a
    legitimate block, and an errored turn lacks reliable evidence. When the
    last two attempts of this turn failed the same way, the third is not
    run (circuit breaker): it would repeat the failure, not correct it."""
    from core.gates import failing, format_retry_guidance
    from sessions import state_v2 as sv2

    bad = failing(gate_results)
    if not bad:
        return
    try:
        if sv2._current_state(session_obj) is sv2.SessionStateV2.AWAITING_USER:
            return
    except Exception as e:
        logger.debug("gate retry state probe failed for %s: %s", session_id, e)
    if getattr(session_obj, "error", None):
        return
    turn = session_obj.turn
    max_retries = (
        settings.reflect_max_retries_worker if session.get("session_type") == "worker" else settings.reflect_max_retries
    )
    if turn.reflect_count >= max_retries:
        logger.info("Gates failing for %s but retry cap reached (%d)", session_id, turn.reflect_count)
        if emit:
            emit({"type": "reflect.exhausted", "attempts": turn.reflect_count, "max": max_retries, "last_result": ""})
        return
    if turn.reflect_count >= 2:
        started = None
        try:
            msg_id = getattr(session_obj, "current_turn_user_msg_id", None)
            if msg_id:
                started = ((await asyncio.to_thread(db.get_message, msg_id)) or {}).get("created_at")
        except Exception:
            started = None
        repeat = await asyncio.to_thread(_same_failure_repeating, session_id, started)
        if repeat:
            logger.warning("Retry circuit breaker for %s after %d attempts: %s", session_id, turn.reflect_count, repeat)
            if emit:
                emit({"type": "reflect.circuit_breaker", "attempts": turn.reflect_count, "signature": repeat})
            try:
                await asyncio.to_thread(
                    db.add_message,
                    session_id,
                    "notice",
                    f"[retry circuit breaker: the last two attempts failed identically ({repeat[:180]}) — "
                    f"retries stopped after {turn.reflect_count} attempts]",
                )
            except Exception as e:
                logger.debug("Circuit-breaker notice insert skipped: %s", e)
            return
    turn.reflect_count += 1
    guidance = format_retry_guidance(gate_results)
    turn.reflect_lessons = ((turn.reflect_lessons or "") + "\n\n" + guidance).strip()
    turn.reflect_retry_requested = True
    names = ", ".join(g.name for g in bad)
    logger.info("Gate retry: requesting retry #%d for %s (%s failing)", turn.reflect_count, session_id, names)
    if emit:
        emit(
            {
                "type": "reflect.retry",
                "attempt": turn.reflect_count,
                "max": max_retries,
                "reasoning": f"deterministic check failed ({names})",
                "strategy": "",
            }
        )
