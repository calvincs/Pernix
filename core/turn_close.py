"""Pernix — turn close: the deterministic outcome of a finished turn.

Every finished turn writes one post-mortem row with no model call. Its
verdict rests on what a program can check: the worker checks (named
deliverables, stated size budgets) and the agent loop's termination reason.
A turn with neither records 'unchecked'. outcome_source is 'gate'; a thumb on the turn later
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
    a gate or check passed             -> pass (1.0)
    otherwise                          -> unchecked (0.0): no outcome claimed
    """
    from core.checks import failing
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
        if passed:
            r.verdict, r.failure_cause, r.confidence = "pass", "none", 1.0
            r.verification = "verified"
            r.verification_reason = f"{passed} deterministic check(s) passed"
        else:
            # Nothing was checked: the row still exists (a thumb lands on it
            # and the turn ledger anchors to it) but it claims no outcome.
            # Every consumer reads 'unchecked' as neither a win nor a loss.
            r.verdict, r.failure_cause, r.confidence = "unchecked", "none", 0.0
            r.verification = "unknown"
            r.verification_reason = "nothing deterministic to check"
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
    metrics_root_msg_id: int | None = None,
    legs: int | None = None,
):
    """Derive the turn's outcome and write its post-mortem. Blocking; never raises.

    metrics_root_msg_id is the user row that opened the task's first leg;
    turn_metrics start there so a multi-leg turn counts every leg."""
    try:
        result = derive_outcome(gate_results, checks, termination_reason, errored)
    except Exception as e:
        logger.warning("turn close: outcome derivation failed for %s: %s", session_id, e)
        return None
    extra = {"termination_reason": termination_reason or ""}
    if checks:
        extra["worker_checks"] = {k: checks.get(k) for k in ("flags", "deliverables_missing", "over_budget")}
    if legs is not None:
        extra["legs"] = int(legs)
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
        metrics_root_msg_id=metrics_root_msg_id,
    )
    if turn_user_msg_id:
        mark_delivery_use(session_id, int(turn_user_msg_id))
        from core.scout import filehint

        filehint.close_turn(session_id, int(turn_user_msg_id))
    return result


# Share of an entry's distinctive words the turn's replies must reuse before
# the delivery counts as used. Word overlap, not proof: a relative signal.
USED_OVERLAP = 0.3
_STOPWORDS = frozenset(
    "that this with from have were been their there which about would could should into when what where "
    "them then than they your will also only some more most other such each just like over very after "
    "before because these those does done make made using used uses user session provenance msgs agent "
    "assertion tool verified result cited".split()
)


def _distinctive_tokens(text: str) -> set[str]:
    from core.memory.dedup import content_tokens

    body = "\n".join(line for line in (text or "").splitlines() if not line.startswith("[Provenance:"))
    return {t for t in content_tokens(body) if len(t) >= 4 and t not in _STOPWORDS and not t.isdigit()}


def mark_delivery_use(session_id: str, turn_user_msg_id: int) -> int:
    """Stamp overlap/used on this turn's scout delivery rows. Never raises;
    returns rows marked."""
    try:
        rows = db.scout_deliveries_for_turn(session_id, turn_user_msg_id)
        rows = [r for r in rows if (r.get("content") or "").strip()]
        if not rows:
            return 0
        turn_tokens = _distinctive_tokens("\n".join(db.turn_assistant_texts(session_id, turn_user_msg_id)))
        marked = 0
        for r in rows:
            entry_tokens = _distinctive_tokens(r["content"])
            if not entry_tokens:
                continue
            overlap = len(entry_tokens & turn_tokens) / len(entry_tokens)
            db.mark_scout_delivery_use(r["id"], round(overlap, 3), overlap >= USED_OVERLAP)
            marked += 1
        return marked
    except Exception as e:
        logger.debug("scout delivery mark failed for %s: %s", session_id, e)
        return 0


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
    metrics_root_msg_id: int | None = None,
) -> None:
    """Persist a post-mortem artifact for this reflect invocation (Phase 2c).

    Always called — pass, retry, escalate, parse-failure. Never raises.
    The artifact is what snooze consumes; a missing row means silent signal
    loss, so we log failures but never let them propagate.

    extra_payload merges into the JSON payload (e.g. parse_error markers).

    reflect_mode stamps what produced the row: "turn_close" for every row
    written since the LLM grade was removed ("sync", "deferred" and
    "debrief" remain on older rows).

    outcome_source names what the verdict rests on: "gate" (turn close);
    "llm", "next_turn" and "user" remain on older rows.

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
        _metrics_root = metrics_root_msg_id or turn_user_msg_id
        if _metrics_root and "turn_metrics" not in payload:
            try:
                _msg = db.get_message(int(_metrics_root))
                _t0 = str((_msg or {}).get("created_at") or "")
                if _t0:
                    # End bound = the next user row the user really sent,
                    # exclusive. Injected rows (steer corrections, worker
                    # notes, the resume row) arrive inside the turn and do
                    # not end it; anchoring on them once gave a 13-round
                    # turn tokens 0 and llm_calls 0. No such row means the
                    # turn is the newest one: the row is written at turn
                    # close, so "now" is its end. The bound is looked up
                    # from the LAST leg's own row: a resume row is stored as
                    # a plain user row, so looking from the first leg's root
                    # stopped at it and left the finishing leg out.
                    _last_leg = max(int(_metrics_root), int(turn_user_msg_id or 0))
                    _t1 = db.turn_end_bound(session_id, _last_leg) or ""
                    _usage = db.session_token_usage_since(session_id, _t0, until_iso=_t1, until_exclusive=True)
                    _tokens = int(_usage.get("total") or 0)
                    _calls = int(_usage.get("calls") or 0)
                    # A user turn that interjected while the task was parked
                    # on its workers has its own row. Its model calls fall
                    # inside this window and are not this task's.
                    if _last_leg != int(_metrics_root):
                        for _a, _b in db.interjection_windows(session_id, int(_metrics_root), _last_leg):
                            _mid = db.session_token_usage_since(session_id, _a, until_iso=_b, until_exclusive=True)
                            _tokens -= int(_mid.get("total") or 0)
                            _calls -= int(_mid.get("calls") or 0)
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
                        "tokens": max(_tokens, 0),
                        "llm_calls": max(_calls, 0),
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
    except Exception as e:
        logger.warning("Failed to persist post-mortem for session %s: %s", session_id, e)
