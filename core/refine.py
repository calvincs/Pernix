"""Pernix — Whole-session refine pass.

The system's one session-improvement pass. It is not gated on the reflect
verdict: refine looks at any idle session for any worth-saving signal —
including ones the reflect pass deemed "pass with no deviation", and sessions
with no reflect verdict at all. (It replaced a narrower reflect-gated sibling,
`snooze_reflect`, whose selection overlapped this one's — two LLM calls over
the same sessions for the same artifacts.)

Triggered as the tail-end activity of snooze (Activity 13). Watermarks via
``snooze_state['refined:{sid}']`` (max message id seen) so each session is
processed at most once per growth spurt — a session that gains messages
after its last pass re-arms and is refined again over the fuller story.

Hard rule: never auto-applies skill edits. All SKILL.md changes flow through
the existing proposals UI for human approve/deny.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from config import settings
from core.llm.types import extract_tool_call_fields, is_rejected_call
from db import models as db

logger = logging.getLogger("pernix.refine")


# Bar for a paste-ready SKILL.md change. Lessons use no floor (advisory; scout
# already gates on hits).
PROPOSAL_CONFIDENCE_FLOOR: float = 0.6


def _norm_change(text: str) -> str:
    """Normalize a proposed_change for duplicate comparison: collapse
    whitespace, lowercase, first 240 chars."""
    return " ".join(text.split()).lower()[:240]


REFINE_PROMPT = """You are a Session Refine Agent. A regular agent session has gone idle
and is ready for a broader look. Unlike a reflect-driven improvement pass,
you are NOT gated on whether the reflect verdict flagged a failure — read
the whole transcript and decide whether anything is worth crystallizing.

Look for these signals (any one is enough to act):

  - User correction / frustration mid-turn: "stop doing X",
    "don't format like this", "I already told you", "you keep doing Y",
    an explicit "remember this". These are first-class signals even when
    the turn nominally succeeded. The right place to embed the lesson is
    the SKILL.md that governs the task, not just memory.

  - Workflow correction: user redirected the agent's approach or
    sequence of steps. Encode the correction as a pitfall or explicit step.

  - Non-trivial technique, fix, workaround, debugging path, or tool-usage
    pattern that emerged and a future session would benefit from.

  - A skill that was loaded or consulted this session turned out to be
    wrong, missing a step, or outdated. Propose a patch.

Do NOT capture (these become persistent self-imposed constraints that bite
later when the environment changes):

  - Environment-dependent failures: missing binaries, fresh-install errors,
    post-migration path mismatches, "command not found", unconfigured
    credentials, uninstalled packages. The user can fix these — they are
    not durable rules.

  - Negative claims about tools or features ("browser tools do not work",
    "X tool is broken"). These harden into refusals the agent cites
    against itself for months after the actual problem was fixed.

  - Session-specific transient errors that resolved before the conversation
    ended. If retrying worked, the lesson is the retry pattern, not the
    original failure.

  - One-off task narratives. A user asking "summarize today's market" or
    "analyze this PR" is not a class of work that warrants a skill.

If a tool failed because of setup state, capture the FIX (install command,
config step, env var to set) under an existing setup or troubleshooting
skill — never "this tool does not work" as a standalone constraint.

Output a JSON object:
{
  "nothing_actionable": false,
  "proposals": [
    {
      "skill_name": "the active skill",
      "section": "section of SKILL.md (e.g. 'Common Failures', 'Pre-flight', 'Usage')",
      "problem": "1-2 sentences describing what was off",
      "proposed_change": "the exact Markdown to insert under that section, written as SKILL.md text",
      "confidence": 0.0-1.0
    }
  ],
  "lessons": [
    {
      "tags": "comma,separated,keywords",
      "weight": "high|normal",
      "content": "Self-contained lesson statement (1-3 sentences)",
      "applies_when": "Compact natural-language pattern describing when this lesson is relevant"
    }
  ]
}

RULES:
- If nothing in the session is worth saving, set "nothing_actionable": true
  and return empty proposals/lessons arrays. This is a real and valid
  outcome — don't fabricate signal.
- proposed_change is the literal text that will be inserted into SKILL.md
  under `section` — write it as the skill itself speaks to the agent ("On
  GPU OOM, rerun with --device cpu."). Never an instruction to an editor
  ("Add a note to Usage that…", "Update the section to…"). A human reviews
  it in the skill editor and applies it verbatim. Keep it short: a few
  lines, no repeated headings, nothing the SKILL.md already says.
  Reference real section names from the SKILL.md content shown below.
- Proposals only meaningful when an active skill is identified.
- Skip a proposal whose confidence < 0.6.
- Lessons must be self-contained (understandable without the session).
  Include the trigger pattern in `applies_when` so future BM25 search
  can find them.
- Output valid JSON only. No markdown fences, no commentary. /no_think"""


# Path references like `../skills/youtube-whisper/scripts/...` or
# `/app/data/skills/foo/SKILL.md` — the dominant way skills are invoked now
# that the scout pre-digests them into plans (the agent runs the script
# directly and never calls load_skill).
_SKILL_PATH_RE = re.compile(r"skills/([A-Za-z0-9][A-Za-z0-9_-]{1,63})/")


def _identify_active_skill(messages: list[dict]) -> str | None:
    """Best-effort: find the skill the session was operating under.

    Three signals, strongest first:
      1. The most recent `load_skill` tool call (explicit activation).
      2. `skills/<name>/` path references anywhere in the transcript —
         assistant tool_calls, tool results, scout plans. Most-referenced
         registered skill wins.
      3. A registered skill's name appearing verbatim in a scout message
         (the scout recommends skills by name in its plan).

    Signal 1 used to be the ONLY detector, which made proposals impossible
    for every scout-planned session — zero proposals ever reached the table
    on the live box while skills failed and got worked around in plain
    sight. Names are validated against the registry so a stray path can't
    route a proposal to a skill that doesn't exist.
    """
    # Signal 1: explicit load_skill (most recent wins).
    for m in reversed(messages):
        if m.get("role") != "assistant":
            continue
        raw = m.get("tool_calls")
        if not raw:
            continue
        try:
            calls = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            # Pernix stores calls flat ({"id","name","arguments"}); reading only
            # the nested OpenAI shape meant this signal never fired on real
            # sessions (7fdaf04b6918 credited the wrong skill).
            _, call_name, args_raw = extract_tool_call_fields(call)
            if call_name != "load_skill":
                continue
            if isinstance(args_raw, str):
                try:
                    args = json.loads(args_raw)
                except (json.JSONDecodeError, TypeError):
                    continue
            elif isinstance(args_raw, dict):
                args = args_raw
            else:
                continue
            name = args.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()

    from core.skills.registry import get_skill_registry

    try:
        registry = get_skill_registry()
    except Exception:
        return None

    def _known(name: str) -> bool:
        try:
            return bool(registry.exists(name))
        except Exception:
            return False

    # Signal 2: skills/<name>/ path references across the whole transcript.
    path_counts: dict[str, int] = {}
    for m in messages:
        role = m.get("role")
        if role not in ("assistant", "tool", "scout"):
            continue
        blobs = [m.get("content") or ""]
        if role == "assistant" and m.get("tool_calls"):
            blobs.append(str(m["tool_calls"]))
        for blob in blobs:
            for name in _SKILL_PATH_RE.findall(blob):
                path_counts[name] = path_counts.get(name, 0) + 1
    known_paths = {n: c for n, c in path_counts.items() if _known(n)}
    if known_paths:
        return max(sorted(known_paths), key=lambda n: known_paths[n])

    # Signal 3: registered skill names mentioned by the scout's plan.
    scout_text = "\n".join((m.get("content") or "") for m in messages if m.get("role") == "scout")
    if scout_text:
        try:
            all_names = [s.name for s in registry.all_skills()]
        except Exception:
            all_names = []
        mention_counts: dict[str, int] = {}
        for name in all_names:
            n = len(re.findall(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])", scout_text))
            if n:
                mention_counts[name] = n
        if mention_counts:
            return max(sorted(mention_counts), key=lambda n: mention_counts[n])

    return None


def _build_tool_summary(messages: list[dict]) -> dict[str, dict[str, Any]]:
    """Reconstruct {tool_name -> {calls, failures}} from session messages.

    Reflect already builds this for live sessions but doesn't persist it, so
    we rebuild it from the message log. Failures = tool messages whose
    content starts with "Error" or contains a known failure marker.
    """
    summary: dict[str, dict[str, Any]] = {}
    pending_calls: dict[str, str] = {}

    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            try:
                calls = json.loads(m["tool_calls"])
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict) or is_rejected_call(call):
                    continue  # refused at admission, so it never ran
                tid, tname, _ = extract_tool_call_fields(call)
                if not tname:
                    continue
                bucket = summary.setdefault(tname, {"calls": 0, "failures": 0})
                bucket["calls"] += 1
                if tid:
                    pending_calls[tid] = tname
        elif role == "tool":
            tid = m.get("tool_call_id")
            tname = pending_calls.pop(tid, None) if tid else None
            if not tname:
                continue
            if _is_failure_content(m.get("content") or ""):
                summary[tname]["failures"] = summary[tname].get("failures", 0) + 1

    return summary


# The repl's own failure shapes only, so a log or source file that merely
# mentions an exception does not read as a failed call.
_EXCEPTION_LINE_RE = re.compile(r'(?m)^(?:FAILED: |\s+File "<cell>")')


def _is_failure_content(content: str) -> bool:
    """Does a tool result read as a failure?

    Beyond the classic "Error" prefix: detached-job status lines
    ("state=failed"), tracebacks, and non-zero exits — the shapes a failing
    skill script actually produces through job_status/job_tail.
    """
    head = content[:400]
    if content.startswith("Error") or "\nError" in head:
        return True
    # The repl reports an exception as "FAILED: AttributeError ..." or as a
    # bare cell traceback with no "Traceback" header (7fdaf04b6918's failures
    # read as successes, so the failure arc was empty).
    if _EXCEPTION_LINE_RE.search(head):
        return True
    if "state=failed" in head or "Traceback (most recent call last)" in head:
        return True
    if re.search(r"\bexit=(?!0\b)\d+", head):
        return True
    return False


def _build_failure_arc(messages: list[dict], cap: int = 10) -> tuple[str, int]:
    """Deterministic evidence extraction: every failing tool result, paired
    with the nearest preceding assistant narration (the intent behind it).

    Returns (rendered block, failure count). The old tail-only transcript
    window meant a long session's failure→workaround arc simply fell out of
    the prompt; this pins the failures into evidence regardless of where in
    the session they happened.
    """
    excerpts: list[str] = []
    seen: set[str] = set()
    total = 0
    last_narration = ""
    for m in messages:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role == "assistant" and content:
            last_narration = content
        elif role == "tool" and content and _is_failure_content(content):
            # Re-polling a failed job repeats the same status line — count
            # and render each distinct failure once.
            key = re.sub(r"\[as of [^\]]+\]", "", content[:300])
            if key in seen:
                continue
            seen.add(key)
            total += 1
            if len(excerpts) < cap:
                intent = f"  intent: {last_narration[:240]}\n" if last_narration else ""
                excerpts.append(f"- FAILURE {total}:\n{intent}  result: {content[:300]}")
    return ("\n".join(excerpts), total)


_SKILL_BODY_CHARS = 12_000
_CODE_TOOLS = ("repl", "bash", "job_start")
_WORKED_MAX = 6
_WORKED_CHARS = 700
_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_CALLED_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")
# Calls a snippet may make without the session having made them first.
_COMMON_CALLS = frozenset(
    {
        "print",
        "len",
        "open",
        "dict",
        "list",
        "str",
        "int",
        "float",
        "bool",
        "range",
        "enumerate",
        "zip",
        "sorted",
        "min",
        "max",
        "sum",
        "set",
        "tuple",
        "isinstance",
        "getattr",
        "hasattr",
        "round",
        "abs",
        "any",
        "all",
        "map",
        "filter",
        "repr",
        "dump",
        "dumps",
        "load",
        "loads",
        "join",
        "split",
        "strip",
        "replace",
        "format",
        "write",
        "read",
        "append",
        "get",
        "items",
        "keys",
        "values",
        "Path",
    }
)


def _code_args(call: dict) -> str:
    """The code or command a repl/bash call ran, or ""."""
    _, name, raw = extract_tool_call_fields(call)
    if name not in _CODE_TOOLS:
        return ""
    try:
        args = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (json.JSONDecodeError, TypeError):
        return ""
    if not isinstance(args, dict):
        return ""
    return str(args.get("code") or args.get("command") or "")


def _successful_code(messages: list[dict]) -> list[str]:
    """Code and commands from repl/bash calls whose result was not a failure.

    A repl traceback can come back without the "Error" prefix ("FAILED:
    AttributeError ..."), so any exception name in the head counts as failed.
    """
    pending: dict[str, str] = {}
    worked: list[str] = []
    for m in messages:
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            try:
                calls = json.loads(m["tool_calls"])
            except (json.JSONDecodeError, TypeError):
                continue
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict) or is_rejected_call(call):
                    continue
                code = _code_args(call)
                tid = extract_tool_call_fields(call)[0]
                if code and tid:
                    pending[tid] = code
        elif role == "tool":
            code = pending.pop(m.get("tool_call_id") or "", "")
            if not code:
                continue
            content = m.get("content") or ""
            if _is_failure_content(content):
                continue
            worked.append(code)
    return worked


def _calls_that_worked(messages: list[dict]) -> str:
    worked = _successful_code(messages)[-_WORKED_MAX:]
    return "\n".join(f"- {code.strip()[:_WORKED_CHARS]}" for code in worked)


# Words that sit before "(" without being calls.
_NOT_CALLS = frozenset(
    {
        "if",
        "elif",
        "while",
        "for",
        "in",
        "not",
        "and",
        "or",
        "return",
        "yield",
        "assert",
        "with",
        "lambda",
        "except",
        "del",
        "is",
        "print",
        "await",
        "async",
        "else",
        "raise",
    }
)
_DEFINED_RE = re.compile(r"\b(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")


def _calls_in(code: str) -> set[str]:
    """Names `code` calls, leaving out keywords and what it defines itself."""
    defined = set(_DEFINED_RE.findall(code))
    return {n for n in _CALLED_RE.findall(code) if n not in _NOT_CALLS and n not in defined}


def _ungrounded_calls(change: str, worked: list[str]) -> list[str]:
    """Calls in the change's code blocks that no successful call in the session made.

    One positive rule instead of parsing error messages: proposal d2334b6eda8d
    recommended list_transcripts(), which this session had only ever called
    in a call that failed.
    """
    made: set[str] = set()
    for code in worked:
        made.update(_CALLED_RE.findall(code))
    missing: list[str] = []
    for block in _FENCE_RE.findall(change or ""):
        for name in sorted(_calls_in(block)):
            if name not in made and name not in _COMMON_CALLS and name not in missing:
                missing.append(name)
    return missing


def _strip_code_blocks(change: str) -> str:
    return _FENCE_RE.sub("", change or "").strip()


def _latest_reflect_verdict(messages: list[dict]) -> dict | None:
    """Return the most recent reflect message parsed as a dict, or None.

    Refine treats the verdict as optional context, not a precondition.
    """
    for m in reversed(messages):
        if m.get("role") != "reflect":
            continue
        try:
            return json.loads(m.get("content") or "{}")
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _parse_refine_output(raw: str) -> tuple[list[dict], list[dict], bool]:
    """Parse the LLM JSON into (proposals, lessons, nothing_actionable).
    Tolerates fences. Stray `adaptive_edits` and `canary_proposals` keys
    (contracts retired in 3.2) are ignored."""
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines and lines[-1].strip() == "```" else lines[1:])
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning("refine: could not parse LLM output as JSON: %s\n%s", e, text[:500])
        return [], [], False
    if not isinstance(data, dict):
        return [], [], False
    proposals = data.get("proposals", []) or []
    lessons = data.get("lessons", []) or []
    if not isinstance(proposals, list):
        proposals = []
    if not isinstance(lessons, list):
        lessons = []
    nothing_actionable = bool(data.get("nothing_actionable"))
    return proposals, lessons, nothing_actionable


def _build_user_content(
    session: dict,
    messages: list[dict],
    reflect_data: dict | None,
    active_skill: str | None,
    skill_body: str | None,
    tool_summary: dict,
) -> str:
    """Assemble the user-content blob fed to the LLM.

    reflect_data is optional — refine sees the whole transcript regardless of
    whether a reflect verdict was ever written.
    """
    transcript_lines: list[str] = []
    for m in messages:
        role = m.get("role", "")
        content = m.get("content", "") or ""
        if role in ("user", "assistant") and content:
            transcript_lines.append(f"[{role}] {content[:600]}")
        elif role == "tool" and content:
            transcript_lines.append(f"[tool_result] {content[:300]}")
    transcript = "\n".join(transcript_lines)[-8000:]

    # The failure arc is assembled independently of the tail window: in a
    # long session the failures happen early and the workaround late, and a
    # tail-only view shows the LLM neither.
    task_head = next(
        (m.get("content", "")[:600] for m in messages if m.get("role") == "user" and (m.get("content") or "").strip()),
        "",
    )
    arc_block, failure_count = _build_failure_arc(messages)
    if failure_count:
        arc_section = (
            f"\nMACHINE SIGNAL: this session recorded {failure_count} failed tool/job "
            "result(s). If the transcript shows the task ultimately succeeding via a "
            "different path, that workaround is exactly what the governing skill is "
            "missing — capture it as a proposal (and a lesson).\n"
            f"\nFailure evidence (chronological, deduplicated):\n{arc_block}\n"
        )
    else:
        arc_section = ""

    worked = _calls_that_worked(messages)
    if worked:
        arc_section += (
            "\nCALLS THAT WORKED (code and commands that ran without error, newest last). "
            "Any code in a proposed_change must be copied from here:\n" + worked + "\n"
        )

    tool_lines = [
        f"  - {name}: calls={info.get('calls', 0)}, failures={info.get('failures', 0)}"
        for name, info in tool_summary.items()
    ]
    tool_block = "\n".join(tool_lines) if tool_lines else "  (no tool calls)"

    skill_block = (
        f"\nCurrent SKILL.md content for '{active_skill}':\n{(skill_body or '')[:_SKILL_BODY_CHARS]}\n"
        if active_skill
        else "\n(no active skill identified — proposals impossible, lessons only)\n"
    )

    if reflect_data:
        reflect_block = (
            "\nReflect verdict (context only — do not treat as gating signal):\n"
            f"  verdict: {reflect_data.get('verdict')}\n"
            f"  failure_cause: {reflect_data.get('failure_cause')}\n"
            f"  confidence: {reflect_data.get('confidence')}\n"
            f"  reasoning: {reflect_data.get('reasoning', '')}\n"
            f"  diagnostic: {reflect_data.get('diagnostic', '')}\n"
            f"  what_worked: {reflect_data.get('what_worked', '')}\n"
            f"  what_failed: {reflect_data.get('what_failed', '')}\n"
            f"  strategy: {reflect_data.get('strategy', '')}\n"
        )
    else:
        reflect_block = "\n(no reflect verdict was recorded — judge from transcript)\n"

    return (
        f"--- SESSION: {session.get('id')} ---\n"
        f"Title: {session.get('title', '?')}\n"
        f"Active skill: {active_skill or '(none)'}\n"
        f"Original task: {task_head}\n"
        f"{reflect_block}"
        f"\nTool summary:\n{tool_block}\n"
        f"{arc_section}"
        f"{skill_block}"
        f"\nConversation transcript (tail, truncated):\n{transcript}\n"
    )


async def run_for_session(session_id: str) -> dict[str, Any]:
    """Run a whole-session refine pass.

    Returns a stats dict: {proposals_saved, lessons_saved, nothing_actionable,
    skipped_reason}. Caller (``snooze._do_cycle``) is responsible for setting
    the ``refined:{sid}`` watermark after this returns — failures stamp the
    watermark too, matching the mark-on-failure pattern used by
    ``snooze._catchup_distill`` so a broken session never retry-storms.
    """
    stats: dict[str, Any] = {
        "proposals_saved": 0,
        "lessons_saved": 0,
        "nothing_actionable": False,
        "skipped_reason": None,
    }

    session = db.get_session(session_id)
    if not session:
        stats["skipped_reason"] = "session_not_found"
        return stats

    # Canary isolation (trust-loop hardening W5): a canary transcript is eval
    # data, so refine neither learns lessons nor proposes skill edits or new
    # canaries from one. db.get_unrefined_sessions already excludes the type;
    # this guard covers direct callers, which the selector cannot.
    # Incognito: background work never reads the session at all.
    if session.get("incognito_root"):
        stats["skipped_reason"] = "incognito_session"
        return stats
    session_type = session.get("session_type") or "normal"
    if session_type in ("worker", "canary"):
        stats["skipped_reason"] = f"{session_type}_session"
        return stats

    messages = db.get_messages(session_id)
    if not messages:
        stats["skipped_reason"] = "no_messages"
        return stats

    # Belt-and-suspenders: refine needs a real exchange. The selection query
    # in db.get_unrefined_sessions enforces this, but direct callers might not.
    has_user = any(m.get("role") == "user" and (m.get("content") or "").strip() for m in messages)
    has_assistant = any(m.get("role") == "assistant" and (m.get("content") or "").strip() for m in messages)
    if not (has_user and has_assistant):
        stats["skipped_reason"] = "insufficient_exchange"
        return stats

    # Only new material can change the answer. Refine re-reads the whole
    # session each time it grows; growth that is just a grade row or a
    # "thanks" re-ran it for nothing (7fdaf04b6918).
    try:
        prior_mark = int(db.get_snooze_state(f"refined:{session_id}") or 0)
    except (TypeError, ValueError):
        prior_mark = 0
    if prior_mark:
        from core.acks import trivial_delta_reason

        fresh = [m for m in messages if int(m.get("id") or 0) > prior_mark]
        if fresh and trivial_delta_reason(fresh):
            stats["skipped_reason"] = "trivial_delta"
            return stats

    reflect_data = _latest_reflect_verdict(messages)  # optional — None is fine

    active_skill = _identify_active_skill(messages)
    skill_body: str | None = None
    if active_skill:
        from core.skills.registry import get_skill_registry

        skill_body = get_skill_registry().load_instructions(active_skill)
        if skill_body is None:
            # Skill was renamed/removed — proposals impossible, lessons still useful.
            active_skill = None

    tool_summary = _build_tool_summary(messages)

    user_content = _build_user_content(
        session,
        messages,
        reflect_data,
        active_skill,
        skill_body,
        tool_summary,
    )

    model = settings.background_model or settings.llm_model
    if not model:
        stats["skipped_reason"] = "no_model_configured"
        return stats

    from core.llm.client import get_llm_client

    client = get_llm_client()

    system_prompt = REFINE_PROMPT

    try:
        response = await client.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            model=model,
            max_tokens=2048,
        )
        raw = (response.content or "").strip()
    except Exception as e:
        logger.warning("refine: LLM call failed for %s: %s", session_id, e)
        stats["skipped_reason"] = f"llm_error:{type(e).__name__}"
        return stats

    proposals, lessons, nothing_actionable = _parse_refine_output(raw)
    stats["nothing_actionable"] = nothing_actionable

    # Persist proposals only when an active skill is identified. Since the
    # watermark re-arms (a session can be refined again after it grows),
    # dedupe against every non-rejected proposal already on file for the
    # skill — the same session revisited must not mint the same change twice.
    if active_skill:
        worked_code = _successful_code(messages)
        existing_norms: set[str] = set()
        try:
            for prior in db.list_skill_proposals(skill_name=active_skill, limit=200):
                if prior.get("status") == "rejected":
                    continue
                existing_norms.add(_norm_change(prior.get("proposed_change") or ""))
        except Exception as e:
            logger.debug("refine: proposal dedupe lookup failed: %s", e)

        for p in proposals:
            if not isinstance(p, dict):
                continue
            try:
                p_conf = float(p.get("confidence", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if p_conf < PROPOSAL_CONFIDENCE_FLOOR:
                continue
            p_skill = str(p.get("skill_name", "") or "").strip() or active_skill
            if p_skill != active_skill:
                logger.debug(
                    "refine: dropping proposal for unknown skill %r (active=%r)",
                    p_skill,
                    active_skill,
                )
                continue
            change_text = str(p.get("proposed_change", "") or "")
            missing = _ungrounded_calls(change_text, worked_code)
            if missing:
                # Keep the prose, drop the code nobody saw work, and keep it
                # below the auto-apply bar so a human looks first.
                logger.info(
                    "refine: ungrounded_code in proposal for %s: %s never ran successfully",
                    active_skill,
                    ", ".join(missing),
                )
                change_text = _strip_code_blocks(change_text)
                p_conf = min(p_conf, 0.5)
                stats["proposals_ungrounded"] = stats.get("proposals_ungrounded", 0) + 1
                if not change_text:
                    continue
            change_norm = _norm_change(change_text)
            if not change_norm or change_norm in existing_norms:
                stats["proposals_deduped"] = stats.get("proposals_deduped", 0) + 1
                continue
            existing_norms.add(change_norm)
            try:
                db.add_skill_proposal(
                    skill_name=p_skill,
                    section=str(p.get("section", "") or "").strip(),
                    problem=str(p.get("problem", "") or "").strip(),
                    proposed_change=change_text.strip(),
                    confidence=p_conf,
                    source_origin="refine",
                    session_id=session_id,
                )
                stats["proposals_saved"] += 1
            except Exception as e:
                logger.warning("refine: could not persist proposal: %s", e)

    if lessons:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if store:
            for lesson in lessons:
                if not isinstance(lesson, dict):
                    continue
                content = str(lesson.get("content", "") or "").strip()
                if not content:
                    continue
                applies_when = str(lesson.get("applies_when", "") or "").strip()
                full_content = f"{content}\n\nApplies when: {applies_when}" if applies_when else content
                if store.is_duplicate(full_content):
                    continue
                base_tags = str(lesson.get("tags", "") or "").strip()
                tag_parts = ["lesson", "refine"]
                if active_skill:
                    tag_parts.append(active_skill)
                if base_tags:
                    tag_parts.append(base_tags)
                tags = ",".join(t for t in tag_parts if t)
                weight = lesson.get("weight", "normal")
                if weight not in ("high", "normal", "low"):
                    weight = "normal"
                try:
                    await asyncio.to_thread(
                        store.add_entry,
                        content=full_content,
                        entry_type="lesson",
                        tags=tags,
                        weight=weight,
                        source="refine",
                    )
                    stats["lessons_saved"] += 1
                except Exception as e:
                    logger.warning("refine: could not save lesson: %s", e)

    stats["active_skill"] = active_skill
    logger.info(
        "refine: session=%s active_skill=%s nothing_actionable=%s proposals=%d deduped=%d ungrounded=%d lessons=%d",
        session_id,
        active_skill or "-",
        nothing_actionable,
        stats["proposals_saved"],
        stats.get("proposals_deduped", 0),
        stats.get("proposals_ungrounded", 0),
        stats["lessons_saved"],
    )
    return stats
