"""Pernix — scout plan mode (Phase 2): a mini-scout for a new task.

When the memory gate says a later turn starts a new task ("plan"), the
quick plan gets a short written plan instead of raw memory entries. The
material is gathered without a model: the top 8 memory hits for the gate's
query (floor and same-session rules applied), the top lessons, a keyword
skill pointer, and tools outside the session's fixed list (named for
use_tool; the tool list itself never changes). One short separate call on
the scout model condenses it to at most 150 words of sourced facts and one
"Approach:" line.

The call blocks the turn for up to PLAN_BLOCK_S. When it is late, the turn
starts with the gate-query recall block, and the plan is parked here; the
agent loop adds it as an injected harness note at the next round boundary
(never a turn root, never a user turn).

Local only, never the backup model, temperature 1.0, low effort; a separate
short prompt, so the session's cached prefix is never touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from db import models as db

logger = logging.getLogger("pernix.scout.plan")

PLAN_SYSTEM_PROMPT = (
    "You brief an assistant that is about to start a new task. Using ONLY the material given, write at most "
    "150 words: the facts that matter for this message, each cited as [file], then one final line that starts "
    "with 'Approach:' and suggests how to go about the task (name a skill or tool from the material only if it "
    "fits). Leave out health and financial facts unless the message asks about them. Never add facts that are "
    "not in the material. If nothing in the material is relevant, reply exactly: NO RELEVANT MEMORY."
)
NO_RELEVANT = "NO RELEVANT MEMORY"

# How long the turn waits for the plan before it starts without it.
PLAN_BLOCK_S = 4.0
# Hard caps on the plan: model tokens (reasoning included) and words kept.
PLAN_MAX_TOKENS = 700
PLAN_MAX_WORDS = 150
PLAN_HITS = 8
PLAN_LESSONS = 3
PLAN_EXTRA_TOOLS = 3
_HIT_CHARS = 800
_LESSON_CHARS = 300
# A late plan older than this is dropped rather than delivered.
_LATE_PLAN_TTL_S = 600.0

_HEALTH_MONEY_RE = re.compile(
    r"\b(health|medical|doctor|diagnos\w*|medication|symptom\w*|blood|cholesterol|weight|sleep|"
    r"money|financ\w*|salary|income|budget|bank|invest\w*|tax(?:es)?|debt|loan|price|cost|\$)",
    re.IGNORECASE,
)


_PRIVATE_FILE_RE = re.compile(r"health|medical|financ|money|budget", re.IGNORECASE)


def message_asks_health_or_money(message: str) -> bool:
    return bool(_HEALTH_MONEY_RE.search(message or ""))


def gather_material(session_id: str, message: str, query: str) -> dict:
    """Model-free material for the plan. Never raises.

    {hits: [(key, file, score, content)], lessons: [(key, content)],
     skill: name|"", extra_tools: [name]}"""
    from core.scout.runner import QUICK_MEMORY_FLOOR, _keyword_skill_pointer, _session_written_keys

    out: dict = {"hits": [], "lessons": [], "skill": "", "extra_tools": []}
    q = (query or message or "")[:600]
    asks_private = message_asks_health_or_money(message)
    try:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if store:
            space = None
            try:
                from core.spaces import space_slug_for_session

                space = space_slug_for_session(session_id)
            except Exception:
                space = None
            own = _session_written_keys(session_id)
            provenance = f"[Provenance: session {session_id}," if session_id else None
            seen: set[str] = set()
            for r in store.search(q, limit=PLAN_HITS * 2, _track_hits=False, space_slug=space):
                if r.score < QUICK_MEMORY_FLOOR or len(out["hits"]) >= PLAN_HITS:
                    continue
                key = f"{r.entry.file_name}@{r.entry.epoch}"
                if key in seen or key in own or (provenance and provenance in (r.entry.content or "")):
                    continue
                if not asks_private and _PRIVATE_FILE_RE.search(r.entry.file_name or ""):
                    continue  # health and money facts only when the message asks
                seen.add(key)
                out["hits"].append((key, r.entry.file_name, float(r.score), r.entry.content or ""))
            try:
                from core.lessons import pitfall_candidates

                for r in pitfall_candidates(q, limit=PLAN_LESSONS * 2):
                    key = f"{r.entry.file_name}@{r.entry.epoch}"
                    if r.score < 1.0 or key in seen or len(out["lessons"]) >= PLAN_LESSONS:
                        continue
                    seen.add(key)
                    out["lessons"].append((key, r.entry.content or ""))
            except Exception as e:
                logger.debug("plan lessons failed: %s", e)
    except Exception as e:
        logger.debug("plan recall failed for %s: %s", session_id, e)
    try:
        from core.skills.registry import get_skill_registry

        out["skill"], _ = _keyword_skill_pointer(get_skill_registry(), f"{message} {query}")
    except Exception as e:
        logger.debug("plan skill pointer failed: %s", e)
    try:
        from core.tools.native import NATIVE_TOOLS
        from core.tools.registry import get_registry

        reg = get_registry()
        names = []
        for t in reg.discover(q, limit=10):
            if t.name in NATIVE_TOOLS or reg.is_disabled(t.name) or t.name in names:
                continue
            names.append(t.name)
            if len(names) >= PLAN_EXTRA_TOOLS:
                break
        out["extra_tools"] = names
    except Exception as e:
        logger.debug("plan tool search failed: %s", e)
    return out


def build_plan_input(message: str, material: dict) -> str:
    lines = [f"USER MESSAGE:\n{(message or '')[:1200]}", "", "MEMORY HITS:"]
    for _, file_name, score, content in material.get("hits") or []:
        lines.append(f"[{file_name} score={score:.1f}] {' '.join(content.split())[:_HIT_CHARS]}")
    if not material.get("hits"):
        lines.append("(none)")
    if material.get("lessons"):
        lines += ["", "LESSONS FROM PAST TOOL FAILURES:"]
        for _, content in material["lessons"]:
            lines.append(f"- {' '.join(content.split())[:_LESSON_CHARS]}")
    if material.get("skill"):
        lines += ["", f"SKILL THAT MAY FIT: {material['skill']} (load_skill)"]
    if material.get("extra_tools"):
        lines += ["", f"TOOLS OUTSIDE THE FIXED LIST (call via use_tool): {', '.join(material['extra_tools'])}"]
    return "\n".join(lines)


def cap_words(text: str, limit: int = PLAN_MAX_WORDS) -> str:
    """At most `limit` words, keeping line breaks and the Approach line."""
    lines = [ln.rstrip() for ln in (text or "").strip().splitlines() if ln.strip()]
    approach = next((ln for ln in reversed(lines) if ln.lstrip().lower().startswith("approach:")), "")
    body = [ln for ln in lines if ln is not approach]
    budget = limit - len(approach.split())
    kept: list[str] = []
    for ln in body:
        words = ln.split()
        if budget <= 0:
            break
        if len(words) > budget:
            kept.append(" ".join(words[:budget]) + " …")
            budget = 0
            break
        kept.append(ln)
        budget -= len(words)
    if approach:
        kept.append(" ".join(approach.split()[:limit]))
    return "\n".join(kept)


async def build_plan(session_id: str, message: str, query: str) -> dict:
    """Gather the material and condense it. Never raises.

    {status: ok|no_relevant|skipped: …|error: …, text, delivered: [rows],
     skill, extra_tools, latency_ms}"""
    started = time.monotonic()
    out: dict = {"status": "error", "text": "", "delivered": [], "skill": "", "extra_tools": []}
    try:
        material = await asyncio.to_thread(gather_material, session_id, message, query)
        out["skill"] = material.get("skill") or ""
        out["extra_tools"] = list(material.get("extra_tools") or [])
        if not material["hits"] and not material["lessons"]:
            out["status"] = "no_relevant"
            return out
        from core.llm import pricing
        from core.llm import reasoning as reasoning_mod
        from core.llm.client import get_llm_client
        from core.llm.router import no_backup
        from core.scout.gate import _gate_model, _wait_for_slot

        model = _gate_model()
        if pricing.is_paid(model):
            out["status"] = "skipped: paid model"
            return out
        client = get_llm_client()
        if not await _wait_for_slot(client, model):
            out["status"] = "skipped: busy"
            return out
        with reasoning_mod.call_effort("low"), no_backup():
            response = await client.chat(
                messages=[
                    {"role": "system", "content": PLAN_SYSTEM_PROMPT},
                    {"role": "user", "content": build_plan_input(message, material)},
                ],
                model=model,
                max_tokens=PLAN_MAX_TOKENS,
                temperature=1.0,
                session_id=session_id,
                usage_source="scout_plan",
            )
        text = (getattr(response, "content", "") or "").strip()
        if not text or NO_RELEVANT in text.upper():
            out["status"] = "no_relevant"
            return out
        out["text"] = cap_words(text)
        out["status"] = "ok"
        cited = set(re.findall(r"\[([\w.\-]+)\]", text))
        out["delivered"] = [
            {"entry_key": key, "score": score, "channel": "plan", "content": content}
            for key, file_name, score, content in material["hits"]
            if file_name in cited
        ]
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.debug("scout plan failed for %s: %s", session_id, e)
        out["status"] = f"error: {type(e).__name__}"
    finally:
        out["latency_ms"] = int((time.monotonic() - started) * 1000)
    return out


# ── a plan that missed the turn's start ────────────────────────────────

_late: dict[str, tuple[asyncio.Task, int | None, float]] = {}

LATE_NOTE_PREFIX = "[background note]"


def park_late_plan(session_id: str, task: asyncio.Task, turn_user_msg_id: int | None) -> None:
    drop_late_plan(session_id)
    _late[session_id] = (task, turn_user_msg_id, time.monotonic())


def drop_late_plan(session_id: str) -> None:
    """Forget a parked plan (a new turn starts, or the turn ended)."""
    entry = _late.pop(session_id, None)
    if entry and not entry[0].done():
        entry[0].cancel()


def late_plan_note(plan_text: str) -> str:
    return (
        f"{LATE_NOTE_PREFIX} Scout plan for this task. It arrived after the turn started; it is a harness "
        f"note, not a message from the user.\n{plan_text}"
    )


def take_late_plan(session_id: str, turn_user_msg_id: int | None) -> dict | None:
    """The parked plan once it is ready, for this turn only; else None.
    A plan for another turn, or one that failed, is dropped."""
    entry = _late.get(session_id)
    if not entry:
        return None
    task, turn_id, at = entry
    if turn_id != turn_user_msg_id or time.monotonic() - at > _LATE_PLAN_TTL_S:
        drop_late_plan(session_id)
        return None
    if not task.done():
        return None
    _late.pop(session_id, None)
    if task.cancelled() or task.exception() is not None:
        return None
    result = task.result() or {}
    return result if result.get("status") == "ok" and result.get("text") else None


def deliver_late_plan(session_id: str, turn_user_msg_id: int | None) -> bool:
    """Write a ready late plan as an injected harness row. Returns True when
    one was written. Called by the agent loop at a round boundary."""
    plan = take_late_plan(session_id, turn_user_msg_id)
    if not plan:
        return False
    meta: dict = {"injected": True, "origin": "harness", "scout_plan": True}
    if turn_user_msg_id is not None:
        meta["parent_user_msg_id"] = turn_user_msg_id
    db.add_message(session_id, "user", late_plan_note(plan["text"]), metadata=json.dumps(meta))
    try:
        from core import incognito

        if not incognito.is_incognito(session_id):
            db.log_scout_deliveries(session_id, turn_user_msg_id, plan.get("delivered") or [])
    except Exception:
        pass
    logger.info("scout.plan late note delivered session=%s", session_id[:12])
    return True
