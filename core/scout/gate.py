"""Pernix — scout memory gate (Phase 1).

On a later turn whose message the user typed, a small separate call on the
scout model decides whether the turn needs memory at all, and writes the
search query: {mode: none|recall|plan, query, why}.

Live mode (the default): the gate runs before the turn briefing is built,
with a 5.0 s deadline (a busy box waits for a stream inside it). none -> no memory block unless one hit is very strong (>= 3.0); recall -> the quick plan
recalls with the gate's query; plan -> the mini-scout (core/scout/plan.py).
A timeout, no free stream or an unusable reply leaves the Phase 0 rules
(recall on the raw message) in place. Every call is logged with its run
mode, the path taken and the fallback reason.

Shadow mode: the call starts only after the turn's main model call has
started, never touches the session's prompt, and only logs. Each row in
scout_gate_shadow holds the decision, its latency, and the top three
memory hits for the gate's query and for the raw message, so the two can be
compared offline.

The gate is a separate short prompt: the session's cached prefix is never
touched.

The gate never calls the Backup model and never a paid model; when no local
stream is free soon after the main call starts it logs "skipped: busy".
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from config import settings
from db import models as db

logger = logging.getLogger("pernix.scout.gate")

GATE_MODES = ("off", "shadow", "live")
_DECISIONS = ("none", "recall", "plan")

GATE_SYSTEM_PROMPT = (
    "You prepare memory lookups for an assistant. Given the user's new message and a short session "
    "summary, decide what the assistant needs before it answers:\n"
    '- "none": the message needs no long-term memory (small talk, a reply the session summary already '
    "covers, a plain follow-up).\n"
    '- "recall": facts about the user, past decisions, past work or lessons would help.\n'
    '- "plan": the message starts a new task that needs both memory and a fresh plan.\n'
    'Reply ONLY JSON: {"mode": "none"|"recall"|"plan", "query": "<search query of key nouns, '
    'borrowing names from the summary; empty for none>", "why": "<=15 words"}'
)

# How long to wait for the turn's main call to start before giving up, and
# for a free local stream once it has.
_MAIN_CALL_WAIT_S = 120.0
_SLOT_WAIT_S = 0.5
_SLOT_POLL_S = 0.05
_SUMMARY_MESSAGES = 4
_SUMMARY_CHARS = 300
_MESSAGE_CHARS = 600


# Live mode: the whole gate call (slot wait included) must finish within
# this, or the turn goes on with the Phase 0 rules. Measured on the box:
# median 1.3 s, p90 2.7 s; the owner chose quality over speed: 5.0 s, and
# a busy box waits for a stream inside it rather than skipping.
GATE_LIVE_DEADLINE_S = 5.0


def gate_mode() -> str:
    mode = str(getattr(settings, "scout_gate_mode", "live") or "live").strip().lower()
    return mode if mode in GATE_MODES else "live"


def gate_eligible(
    message: str,
    *,
    fallback_reason: str | None,
    reused_prior: bool = False,
    goal_continuation: bool = False,
    is_retry: bool = False,
    session_type: str = "normal",
    incognito: bool = False,
) -> bool:
    """A later-turn message the user typed: not harness text, not a goal
    continuation, not an answer-resumed turn, not a retry."""
    from core.scout.runner import _HARNESS_MESSAGE_PREFIXES

    if gate_mode() == "off" or incognito:
        return False
    if reused_prior or goal_continuation or is_retry:
        return False
    if (session_type or "normal") != "normal":
        return False
    # Later turns only: the quick plan (run-once mode) is what the gate is for.
    if fallback_reason != "no_llm":
        return False
    text = (message or "").strip()
    if not text or text.startswith(_HARNESS_MESSAGE_PREFIXES) or text.startswith("/"):
        return False
    return True


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def first_json_object(text: str) -> dict | None:
    """The first JSON object in a model reply: bare JSON, a ```json fence,
    or the first {...} in prose. None when there is none."""
    raw = (text or "").strip()
    if not raw:
        return None
    candidates = [raw]
    candidates += [m.group(1).strip() for m in _FENCE_RE.finditer(raw)]
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        candidates.append(raw[start : end + 1])
    for c in candidates:
        try:
            parsed = json.loads(c)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_gate_reply(text: str) -> dict | None:
    """Tolerant parse of the gate's reply: bare JSON, a ```json fence, or the
    first {...} object in prose. Accepts the experiment's older shape
    ({need_memory: bool}). None when nothing usable is found."""
    obj = first_json_object(text)
    if obj is None:
        return None
    mode = str(obj.get("mode") or "").strip().lower()
    if mode not in _DECISIONS:
        if "need_memory" in obj:
            mode = "recall" if obj.get("need_memory") in (True, "true", "True", 1) else "none"
        else:
            return None
    query = " ".join(str(obj.get("query") or "").split())[:300]
    why = " ".join(str(obj.get("why") or "").split())[:200]
    if mode == "none":
        query = ""
    return {"mode": mode, "query": query, "why": why}


def build_gate_input(session_id: str, message: str, turn_user_msg_id: int | None = None) -> str:
    """Session title, the plan in effect, and the last four user/assistant
    messages before this turn, each cut to 300 chars; then the message."""
    lines: list[str] = []
    try:
        sess = db.get_session(session_id) or {}
        lines.append(f"Title: {sess.get('title') or 'untitled'}")
    except Exception:
        pass
    try:
        rows = db.get_messages(session_id, last=80)
    except Exception:
        rows = []
    plan = ""
    for m in rows:
        if m.get("role") != "scout":
            continue
        try:
            ev = json.loads(m.get("content") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(ev, dict) and not ev.get("from_fallback") and ev.get("approach"):
            plan = " ".join(str(ev["approach"]).split())[:_SUMMARY_CHARS]
    if plan:
        lines.append(f"Plan in effect: {plan}")
    recent = [
        m
        for m in rows
        if m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
        and m.get("content").strip()
        and (turn_user_msg_id is None or int(m.get("id") or 0) < int(turn_user_msg_id))
    ][-_SUMMARY_MESSAGES:]
    if recent:
        lines.append("Recent messages:")
        for m in recent:
            lines.append(f"  {m['role']}: {' '.join(m['content'].split())[:_SUMMARY_CHARS]}")
    summary = "\n".join(lines) or "(none)"
    return f"SESSION SUMMARY:\n{summary}\n\nNEW USER MESSAGE:\n{(message or '')[:_MESSAGE_CHARS]}"


def _top_hits(query: str, session_id: str, limit: int = 3) -> list[dict]:
    """Top hits for a query, as [{key, score}], without counting them as hits."""
    if not (query or "").strip():
        return []
    try:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if not store:
            return []
        space = None
        try:
            from core.spaces import space_slug_for_session

            space = space_slug_for_session(session_id)
        except Exception:
            space = None
        results = store.search(query[:_MESSAGE_CHARS], limit=limit, _track_hits=False, space_slug=space)
        return [
            {"key": f"{r.entry.file_name}@{r.entry.epoch}", "score": round(float(r.score), 3)} for r in results[:limit]
        ]
    except Exception as e:
        logger.debug("gate top hits failed: %s", e)
        return []


def _gate_model() -> str:
    return settings.background_model or settings.llm_model


async def _wait_for_slot(client, model: str, wait_s: float = _SLOT_WAIT_S) -> bool:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            if client.has_capacity(model):
                return True
        except Exception:
            return False
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_SLOT_POLL_S)


async def run_gate_shadow(
    session_id: str,
    message: str,
    turn_user_msg_id: int | None,
    main_call_started: asyncio.Event | None,
) -> dict:
    """Run the gate once and log it. Never raises; returns the logged row."""
    row: dict = {"status": "error"}
    try:
        if main_call_started is not None:
            try:
                await asyncio.wait_for(main_call_started.wait(), timeout=_MAIN_CALL_WAIT_S)
            except asyncio.TimeoutError:
                row = {"status": "skipped: no main call"}
                await asyncio.to_thread(db.log_scout_gate_shadow, session_id, turn_user_msg_id, **row)
                return row
        row = await _gate_once(session_id, message, turn_user_msg_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("gate shadow failed for %s: %s", session_id, e)
        row = {"status": f"error: {type(e).__name__}"}
    try:
        await asyncio.to_thread(
            db.log_scout_gate_shadow,
            session_id,
            turn_user_msg_id,
            **row,
            run_mode="shadow",
            path=row.get("mode", "") if row.get("status") == "ok" else "phase0",
            fallback="" if row.get("status") == "ok" else str(row.get("status") or ""),
        )
    except Exception:
        pass
    logger.info(
        "scout.gate shadow session=%s mode=%s status=%s latency_ms=%s query=%r",
        session_id[:12],
        row.get("mode", ""),
        row.get("status"),
        row.get("latency_ms"),
        row.get("query", ""),
    )
    return row


async def run_gate_live(session_id: str, message: str, turn_user_msg_id: int | None) -> dict:
    """Run the gate before the briefing, within GATE_LIVE_DEADLINE_S.

    Returns {status, mode, query, why, latency_ms, path, fallback}. path is
    none|recall|plan when the decision is used, "phase0" otherwise, with the
    reason in fallback. Logs one row (run_mode live). Never raises."""
    started = time.monotonic()
    try:
        row = await asyncio.wait_for(
            _gate_once(session_id, message, turn_user_msg_id, with_hits=False, slot_wait_s=GATE_LIVE_DEADLINE_S),
            timeout=GATE_LIVE_DEADLINE_S,
        )
    except asyncio.TimeoutError:
        row = {"status": "timeout"}
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("gate live failed for %s: %s", session_id, e)
        row = {"status": f"error: {type(e).__name__}"}
    row.setdefault("latency_ms", int((time.monotonic() - started) * 1000))
    ok = row.get("status") == "ok"
    row["path"] = row.get("mode", "") if ok else "phase0"
    row["fallback"] = "" if ok else str(row.get("status") or "")
    try:
        log_row = {k: v for k, v in row.items() if k not in ("path", "fallback")}
        await asyncio.to_thread(
            db.log_scout_gate_shadow,
            session_id,
            turn_user_msg_id,
            **log_row,
            run_mode="live",
            path=row["path"],
            fallback=row["fallback"],
        )
    except Exception:
        pass
    logger.info(
        "scout.gate live session=%s path=%s status=%s latency_ms=%s query=%r",
        session_id[:12],
        row["path"],
        row.get("status"),
        row.get("latency_ms"),
        row.get("query", ""),
    )
    return row


async def _gate_once(
    session_id: str,
    message: str,
    turn_user_msg_id: int | None,
    *,
    with_hits: bool = True,
    slot_wait_s: float = _SLOT_WAIT_S,
) -> dict:
    from core.llm import reasoning as reasoning_mod
    from core.llm.client import get_llm_client
    from core.llm.router import no_backup

    model = _gate_model()
    try:
        from core.llm import pricing

        if pricing.is_paid(model):
            return {"status": "skipped: paid model"}
    except Exception:
        return {"status": "skipped: model unknown"}

    client = get_llm_client()
    if not await _wait_for_slot(client, model, slot_wait_s):
        return {"status": "skipped: busy"}

    user_content = await asyncio.to_thread(build_gate_input, session_id, message, turn_user_msg_id)
    started = time.monotonic()
    # Low effort, set per call: the background rule would hand it whatever
    # reasoning_effort_background says.
    with reasoning_mod.call_effort("low"), no_backup():
        response = await client.chat(
            messages=[
                {"role": "system", "content": GATE_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            model=model,
            max_tokens=600,
            temperature=1.0,
            session_id=session_id,
            usage_source="scout_gate",
        )
    latency_ms = int((time.monotonic() - started) * 1000)
    parsed = parse_gate_reply(getattr(response, "content", "") or "")
    if not with_hits:
        # Live: the briefing's own recall runs next; no comparison searches
        # in front of the turn.
        if parsed is None:
            return {"status": "parse_error", "latency_ms": latency_ms}
        return {"status": "ok", "latency_ms": latency_ms, **parsed}
    raw_hits = await asyncio.to_thread(_top_hits, message, session_id)
    if parsed is None:
        return {"status": "parse_error", "latency_ms": latency_ms, "raw_hits": raw_hits}
    gate_hits = await asyncio.to_thread(_top_hits, parsed["query"], session_id) if parsed["query"] else []
    return {
        "status": "ok",
        "mode": parsed["mode"],
        "query": parsed["query"],
        "why": parsed["why"],
        "latency_ms": latency_ms,
        "gate_hits": gate_hits,
        "raw_hits": raw_hits,
    }
