"""Pernix — turn close: the deterministic outcome of a finished turn.

Every finished turn writes one post-mortem row with no model call. Its
verdict rests on what a program can check: the deterministic gates, the
worker checks (named deliverables, stated size budgets) and the agent loop's
termination reason. outcome_source is 'gate'; a thumb on the turn later
re-stamps it 'user'. Synthesis, scout, metrics and the trust surface read
these rows as before.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from config import settings
from db import models as db

if TYPE_CHECKING:
    from core.reflect import ReflectResult

logger = logging.getLogger("pernix.turn_close")

# Termination reasons that end a turn on a hard wall the agent ran into, and
# those where the environment failed under it.
_AGENT_WALLS = frozenset({"stuck_loop", "round_ceiling", "reasoning_cap"})
_ENV_FAILURES = frozenset({"error", "compaction_failed", "budget_exhausted"})


def derive_outcome(
    gate_results: list | None,
    checks: dict | None = None,
    termination_reason: str | None = None,
    errored: bool = False,
):
    """A ReflectResult-shaped verdict from code-checkable evidence only.

    failing gate or worker-check flag -> retry/agent (confidence 1.0)
    agent hit a hard wall              -> retry/agent (0.8)
    error / budget / compaction        -> escalate/env (1.0)
    otherwise                          -> pass; verification 'verified' when a
                                          gate or check passed, else 'unknown'
    """
    from core.gates import failing
    from core.reflect import Deliverable, ReflectResult

    gates = list(gate_results or [])
    bad = [g.name for g in failing(gates)]
    flags = list((checks or {}).get("flags") or [])
    reason = str(termination_reason or "")
    r = ReflectResult(reflect_model="", reflect_latency_ms=0)
    found = (checks or {}).get("deliverables_found") or {}
    missing = (checks or {}).get("deliverables_missing") or []
    r.deliverables = [Deliverable(description=p, status="met", evidence_ref=w) for p, w in found.items()] + [
        Deliverable(description=p, status="unmet") for p in missing
    ]
    if bad or flags:
        r.verdict, r.failure_cause, r.confidence = "retry", "agent", 1.0
        r.failure_kind = "gate" if bad else "worker_check"
        parts = (["gate failed: " + ", ".join(bad)] if bad else []) + [f for f in flags if not f.startswith("gate")]
        r.reasoning = r.what_failed = "; ".join(parts)
        r.verification, r.verification_reason = "verified", "deterministic checks failed"
    elif errored or reason in _ENV_FAILURES:
        r.verdict, r.failure_cause, r.confidence = "escalate", "env", 1.0
        r.failure_kind = "termination"
        r.reasoning = r.what_failed = f"turn ended: {reason or 'error'}"
        r.verification, r.verification_reason = "unknown", "the turn did not finish"
    elif reason in _AGENT_WALLS:
        r.verdict, r.failure_cause, r.confidence = "retry", "agent", 0.8
        r.failure_kind = "termination"
        r.reasoning = r.what_failed = f"turn ended: {reason}"
        r.verification, r.verification_reason = "unknown", "the turn hit a hard wall"
    else:
        passed = sum(1 for g in gates if getattr(g, "passed", False)) + len(found)
        r.verdict, r.failure_cause = "pass", "none"
        r.confidence = 1.0 if passed else 0.5
        r.verification = "verified" if passed else "unknown"
        r.verification_reason = (
            f"{passed} deterministic check(s) passed" if passed else "nothing deterministic to check"
        )
        r.reasoning = r.verification_reason
    return r


def close_turn(
    session_id: str,
    *,
    attempt: int,
    gate_results: list | None,
    checks: dict | None = None,
    termination_reason: str | None = None,
    errored: bool = False,
    scout_report=None,
    tool_summary: dict | None = None,
    tool_summary_attempts: list | None = None,
    turn_user_msg_id: int | None = None,
):
    """Derive the turn's outcome and write its post-mortem. Blocking; never raises."""
    try:
        result = derive_outcome(gate_results, checks, termination_reason, errored)
    except Exception as e:
        logger.warning("turn close: outcome derivation failed for %s: %s", session_id, e)
        return None
    extra = {"termination_reason": termination_reason or ""}
    if checks:
        extra["worker_checks"] = {k: checks.get(k) for k in ("flags", "deliverables_missing", "over_budget")}
    write_post_mortem(
        session_id,
        attempt,
        result,
        scout_report,
        tool_summary,
        extra_payload=extra,
        reflect_mode="turn_close",
        tool_summary_attempts=tool_summary_attempts,
        turn_user_msg_id=turn_user_msg_id,
        outcome_source="gate",
    )
    return result


def write_post_mortem(
    session_id: str,
    attempt: int,
    result: ReflectResult,
    scout_report,
    tool_summary: dict | None,
    extra_payload: dict | None = None,
    reflect_mode: str = "sync",
    tool_summary_attempts: list | None = None,
    turn_user_msg_id: int | None = None,
    outcome_source: str = "llm",
    next_msg_correction: bool | None = None,
) -> None:
    """Persist a post-mortem artifact for this reflect invocation (Phase 2c).

    Always called — pass, retry, escalate, parse-failure. Never raises.
    The artifact is what snooze consumes; a missing row means silent signal
    loss, so we log failures but never let them propagate.

    extra_payload merges into the JSON payload (e.g. parse_error markers).

    reflect_mode stamps which grading regime produced this row ("sync" =
    blocking, retry-capable; "deferred" = observe-only background grade).
    The verdict sample now spans both, and a rate computed across the two
    without splitting them is meaningless.

    outcome_source names what the verdict rests on: "llm" (the grader alone)
    or "next_turn" (the grader plus the user's reply as evidence). A third
    value, "user", is written later by core/feedback.py when a thumb lands on
    the turn. next_msg_correction is the deterministic reading of that reply,
    recorded whatever the grader concluded.

    Not written for an incognito session. The row holds a digest of the
    transcript, and scout, synthesis and dream all read these rows; with no
    row, none of them ever reaches the session. The in-turn check still ran
    and still decided the retry.
    """
    try:
        from core import incognito

        if incognito.is_active() or incognito.is_incognito(session_id):
            return
    except Exception as e:
        logger.warning("Post-mortem skipped, incognito state unknown: %s", type(e).__name__)
        return
    try:
        payload = {
            "verdict": result.verdict,
            "failure_kind": result.failure_kind,
            "failure_evidence": result.failure_evidence,
            "correction_rejected": result.correction_rejected,
            "reflect_mode": reflect_mode,
            "outcome_source": outcome_source,
            "reasoning": result.reasoning,
            "diagnostic": result.diagnostic,
            "what_worked": result.what_worked,
            "what_failed": result.what_failed,
            "strategy": result.strategy,
            "missing": result.missing,
            "failure_cause": result.failure_cause,
            "confidence": result.confidence,
            "deliverables": [
                {"description": d.description, "status": d.status, "evidence_ref": d.evidence_ref}
                for d in result.deliverables
            ],
            "tool_summary": tool_summary or {},
        }
        # Per-attempt breakdown (C2) — persisted so the deferred grader and
        # later audits can scope counts per attempt; absent pre-C2 rows read
        # via .get() as before.
        if tool_summary_attempts:
            payload["tool_summary_attempts"] = tool_summary_attempts
        # Persist turn_digest when present so the next scout can read it on
        # retry (sessions/manager.py composes scout_message from this).
        # Older readers use .get(), so adding the key is back-compat-safe.
        if result.turn_digest:
            payload["turn_digest"] = result.turn_digest
        if result.experience:
            payload["experience"] = result.experience
        if (result.grounding or {}).get("ungrounded") or (result.grounding or {}).get("unverified_rows"):
            payload["grounding"] = result.grounding
        if extra_payload:
            payload.update(extra_payload)
        # Canary isolation (plan §5): stamp the payload so downstream
        # consumers (synthesis, dream evidence, the Phase 4 tripwire window)
        # can exclude these rows even after the session itself is pruned.
        try:
            _sess = db.get_session(session_id) or {}
            if _sess.get("session_type") == "canary":
                payload["session_type"] = "canary"
        except Exception:
            pass
        # H2 stamps (plan §12.4), here at the single choke point so EVERY
        # post-mortem carries them (parse-error and error paths included).
        # model_override is an in-memory AgentSession field, never a DB
        # column — reading it from the sessions row mislabeled every
        # override-running session as settings.llm_model.
        if "agent_model" not in payload and turn_user_msg_id:
            # The turn's own rows first: the live override is the model NOW,
            # which a deferred grade reads minutes after a user switch.
            try:
                _turn_model = db.turn_agent_model(session_id, int(turn_user_msg_id))
                if _turn_model:
                    payload["agent_model"] = _turn_model
            except Exception as _e:
                logger.debug("turn model lookup failed for %s: %s", session_id, _e)
        if "agent_model" not in payload:
            try:
                from sessions.manager import get_manager as _get_mgr

                _live = _get_mgr().get(session_id)
                payload["agent_model"] = (
                    (getattr(_live, "model_override", None) if _live else None) or settings.llm_model or ""
                )
            except Exception:
                pass
        if scout_report is not None and "task_category" not in payload:
            # Scout's task_type is the real classification axis; the old
            # execution_mode stamp survives only as the fallback for reports
            # that predate the field (cache, fallback, older deploys) so
            # rows never lose their category outright.
            payload["task_category"] = (
                getattr(scout_report, "task_type", "") or getattr(scout_report, "execution_mode", "") or ""
            )
        # Decoupled turn metrics (tokens + wall clock, retries included):
        # anchored on the turn's user message so synthesis can accumulate
        # per-(model, category) averages. Observability only — no consumer
        # routes or budgets on it. Guarded: a metrics failure must never
        # cost the post-mortem row.
        if turn_user_msg_id and "turn_metrics" not in payload:
            try:
                _msg = db.get_message(int(turn_user_msg_id))
                _t0 = str((_msg or {}).get("created_at") or "")
                if _t0:
                    # End anchor = the turn's last message, NOT now: deferred
                    # reflect grades minutes after the turn ends, and a
                    # now-anchored window would add the deferred delay to
                    # wall_ms and swallow any next turn's tokens.
                    _t1 = db.session_last_message_at(session_id, int(turn_user_msg_id)) or ""
                    _usage = db.session_token_usage_since(session_id, _t0, until_iso=_t1)
                    _started = datetime.fromisoformat(_t0)
                    if _started.tzinfo is None:
                        _started = _started.replace(tzinfo=timezone.utc)
                    if _t1:
                        _ended = datetime.fromisoformat(_t1)
                        if _ended.tzinfo is None:
                            _ended = _ended.replace(tzinfo=timezone.utc)
                    else:
                        _ended = datetime.now(timezone.utc)
                    _wall_ms = int((_ended - _started).total_seconds() * 1000)
                    payload["turn_metrics"] = {
                        "tokens": int(_usage.get("total") or 0),
                        "llm_calls": int(_usage.get("calls") or 0),
                        "wall_ms": max(_wall_ms, 0),
                    }
            except Exception as me:
                logger.debug("turn_metrics stamp failed for %s: %s", session_id, me)
        scout_viability = None
        execution_mode = None
        if scout_report is not None:
            scout_viability = getattr(scout_report, "viability", None)
            execution_mode = getattr(scout_report, "execution_mode", None)
            payload["scout_summary"] = {
                "viability": scout_viability,
                "viability_notes": list(getattr(scout_report, "viability_notes", []) or []),
                "execution_mode": execution_mode,
                "task_type": getattr(scout_report, "task_type", "") or "",
                "recommended_tools": list(scout_report.recommended_tools or []),
                "recommended_skills": list(scout_report.recommended_skills or []),
                "deliverables_plan": [
                    {"description": d.description, "execution_hint": d.execution_hint}
                    for d in (scout_report.deliverables_plan or [])
                ],
                "from_cache": bool(getattr(scout_report, "from_cache", False)),
                "from_fallback": bool(getattr(scout_report, "from_fallback", False)),
            }
        if next_msg_correction is not None:
            payload["next_msg_correction"] = bool(next_msg_correction)
        # Turn anchor: the only handle that ties this grade to the message the
        # user can put a thumb on. The time-window match it replaces stopped
        # being reliable the moment a grade could land after the next turn's
        # own user message.
        if turn_user_msg_id is not None:
            payload["turn_user_msg_id"] = int(turn_user_msg_id)
        pm_id = db.add_post_mortem(
            session_id=session_id,
            attempt=attempt,
            verdict=result.verdict,
            failure_cause=result.failure_cause,
            confidence=result.confidence,
            reflect_model=result.reflect_model,
            reflect_latency_ms=result.reflect_latency_ms,
            scout_viability=scout_viability,
            execution_mode=execution_mode,
            payload_json=json.dumps(payload, ensure_ascii=False),
            outcome_source=outcome_source,
        )
        result.artifact_id = pm_id
        # A thumb that landed before the grade did: carry it onto the grade
        # now, so synthesis sees the user's verdict rather than the model's.
        try:
            fb = db.feedback_for_turn(session_id, payload.get("turn_user_msg_id"))
            if fb and fb.get("signal"):
                db.stamp_post_mortem_user_signal(pm_id, fb["signal"])
        except Exception as fe:
            logger.debug("feedback carry-over failed for %s: %s", session_id, fe)
    except Exception as e:
        logger.warning("Failed to persist post-mortem for session %s: %s", session_id, e)
