"""Pernix — Scout agent runner: lifecycle, caching, fallback, validation.

The scout runs as a multi-turn tool-calling agent. It gathers context
iteratively via read-only tools (memory, skills, tools, sessions), then
submits a structured ScoutReport via the submit_report tool.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import traceback
from pathlib import Path
from typing import Callable

import httpx

from config import settings
from core.llm import reasoning as reasoning_mod
from core.llm.errors import FailoverError, FailoverReason
from core.llm.router import no_backup
from core.llm.semaphore import (
    PRIORITY_BACKGROUND,
    PRIORITY_ORCHESTRATOR,
    PRIORITY_WORKER,
    LLMConcurrencyError,
    wait_for_active,
)
from core.llm.types import TokenUsage
from core.scout.report import ScoutReport, SessionBrief
from db import models as db

# A scout queued this long for a local slot gives up and returns the
# deterministic report. scout_timeout counts model time only.
_SCOUT_MAX_SLOT_WAIT_S = 600

logger = logging.getLogger("pernix.scout")


# ---------------------------------------------------------------------------
# Retry helpers
# ---------------------------------------------------------------------------

# HTTP status codes that are safe to retry (transient server issues, model loading)
_RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 429})

# FailoverReasons worth retrying. AUTH / MODEL_NOT_FOUND / CONTEXT_OVERFLOW /
# FORMAT_ERROR will not fix themselves on retry.
_RETRYABLE_FAILOVER_REASONS = frozenset(
    {
        FailoverReason.RATE_LIMIT,
        FailoverReason.OVERLOADED,
        FailoverReason.TIMEOUT,
        FailoverReason.UNKNOWN,
    }
)


def _is_retryable(error: Exception) -> bool:
    """Check if an error is transient and worth retrying."""
    if isinstance(error, FailoverError):
        if error.reason in _RETRYABLE_FAILOVER_REASONS:
            return True
        if isinstance(error.original, httpx.HTTPStatusError):
            return error.original.response.status_code in _RETRYABLE_STATUS_CODES
        return False
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in _RETRYABLE_STATUS_CODES
    if isinstance(error, (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout)):
        return True
    if isinstance(error, ConnectionError | OSError):
        return True
    return False


def _retry_wait_seconds(error: Exception, attempt: int) -> int:
    """Backoff schedule for a failed scout attempt before the next retry.

    Server-side errors (FailoverError, HTTPStatusError) recover quickly so we
    keep their wait short. Connection / timeout errors may indicate the model
    is loading or the server is saturated, so we back off more aggressively.
    """
    if isinstance(error, FailoverError) or isinstance(error, httpx.HTTPStatusError):
        return 2 * attempt  # 2s, 4s
    return 5 * attempt  # 5s, 10s


def _log_scout_error(error: Exception, session_id: str, attempt: int, max_attempts: int, elapsed_ms: int) -> None:
    """Log detailed diagnostic info for scout failures."""
    parts = [
        f"Scout failed for session {session_id} (attempt {attempt}/{max_attempts}, {elapsed_ms}ms)",
        f"  Error type: {type(error).__module__}.{type(error).__qualname__}",
        f"  Error message: {error}",
    ]
    # Unwrap FailoverError so the diagnostic block below sees the underlying
    # httpx error (response body, "Likely cause" hint) rather than the wrapper.
    if isinstance(error, FailoverError):
        parts.append(f"  Failover reason: {error.reason.value}")
        if error.original is not None:
            error = error.original
            parts.append(f"  Wrapped error: {type(error).__module__}.{type(error).__qualname__}: {error}")
    if isinstance(error, httpx.HTTPStatusError):
        resp = error.response
        parts.append(f"  HTTP status: {resp.status_code}")
        parts.append(f"  URL: {resp.request.url}")
        # Log response body for diagnostics (Ollama often includes error details)
        try:
            body = resp.text[:500]
            parts.append(f"  Response body: {body}")
        except Exception:
            pass
        if resp.status_code == 500 and "ollama" in str(resp.request.url):
            parts.append(
                "  Likely cause: Ollama internal error (tool call XML parsing failure or model issue — usually transient)"
            )
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
        parts.append("  Likely cause: Ollama server unreachable or model loading")
    if isinstance(error, httpx.ReadTimeout):
        parts.append("  Likely cause: Ollama request timed out (model may be loading or overloaded)")

    parts.append(f"  Traceback: {traceback.format_exception_only(type(error), error)[-1].strip()}")
    logger.warning("\n".join(parts))


# ---------------------------------------------------------------------------
# Scout system prompt (multi-turn, tool-calling)
# ---------------------------------------------------------------------------

# The prompt is assembled per run: the multi-round tool block (search tools,
# PROCEDURE, round budget) is only sent when scout_max_rounds > 1. With one
# round scout is offered nothing but submit_report, so describing search tools
# it cannot call would only invite prose.
_SCOUT_PROMPT_HEAD = """You are a Scout Agent. Your job is to prepare context for a main agent that will handle the user's request. You do NOT handle the request yourself.

Your initial context already includes baseline memory search results, available tools, available skills, and cross-session findings. Review these carefully before deciding if you need more. When baseline memory or cross-session findings substantively cover the user's request, your approach_guidance must synthesize from those findings first — treat external search (search_web/browse_web) as supplementation, not the default opening move.


"""

# Characters kept from each end of a message when it is used as a search query.
SEARCH_TEXT_EDGE = 1000


def _search_text(message) -> str:
    """The part of a message worth searching on.

    A large paste used as a query takes minutes to embed and match, and a
    timeout cannot stop that work in its thread, so every retry piled on top of
    the last. The request usually sits at the start or the end of a paste.
    """
    text = message if isinstance(message, str) else str(message)
    if len(text) <= 2 * SEARCH_TEXT_EDGE:
        return text
    return f"{text[:SEARCH_TEXT_EDGE]}\n{text[-SEARCH_TEXT_EDGE:]}"


_SCOUT_PROMPT_MULTI_ROUND = """You also have tools to search deeper if the baseline is insufficient:
- search_memory: Run additional memory queries with different keywords or modes. If a preloaded snippet is truncated and looks relevant, call search_memory with keywords from that entry and file=<file_name> to retrieve the complete content from that file.
- search_sessions: Search other sessions with different queries
- search_tools: Discover additional tools by capability
- search_skills: Find more skill packages
- read_skill_instructions: Read full instructions for a skill before recommending it

PROCEDURE:
1. Review the user message, session context, and pre-loaded baseline data (memory, tools, skills).
2. If the baseline data is sufficient, call submit_report immediately with your recommendations.
3. If you need deeper context (e.g., a skill looks promising but you want to read its instructions, or you want to search memory with different keywords), use your tools first.
4. Call submit_report exactly once to deliver your findings.

IMPORTANT: You have a maximum of {rounds} tool rounds. You MUST call submit_report by round {submit_by} at the latest — round {rounds} offers only submit_report and is reserved for the final submit. Do not exhaust all rounds searching — gather what you need quickly, then submit. If in doubt, submit with what you have rather than searching more.

You MUST call submit_report to deliver your findings. If you cannot use tools, output a raw JSON report instead (same fields as submit_report).

"""

_SCOUT_PROMPT_ONE_ROUND = """All context is preloaded; call submit_report now. If you cannot call tools, output the JSON report instead (same fields as submit_report).

"""

_SCOUT_PROMPT_TAIL = """REPORT FIELD GUIDANCE:
- memory_context: Relevant knowledge from your memory searches. Quote with attribution. Max 500 tokens. Report FACTS YOU FOUND — never conclusions about what is missing. Do NOT write "no X is configured" or "SESSIONS.md shows X: not set". An unfilled field in SOUL/RULES/SESSIONS is deployment config left blank, not evidence the fact is unknown, and asserting otherwise makes the main agent refuse tasks it could have answered from the very facts you just quoted. If memory answers the request, state the answer plainly and let the agent use it.
- cross_session_context: Relevant findings from session searches. Quote with session attribution. Max 500 tokens. Empty string if nothing relevant.
- recommended_tools: Array of tool names the main agent will need (5-15 tools). Only include extension tools — builtin tools are always available.
- tool_rationale: One sentence explaining your tool selection.
- recommended_skills: Array of skill names (0-3). Skills are pre-built instruction packages with workflows, scripts, and reference material. The first skill listed will be auto-loaded. Prioritize skills that were successfully used in past sessions. Empty array only if no skills match.
- skill_rationale: One sentence explaining skill selection and how the skill(s) apply. Empty string if no skills needed.
- recommended_model: Empty string unless (a) the task needs a capability the current model lacks per AVAILABLE MODELS (vision, audio, a larger context), (b) the user asked for a model in this message, or (c) a [STUCK EVIDENCE] block is present. Never because a model is "stronger". Pick the cheapest listed model that can do it; LOCAL models are free, PAID ones cost money per token.
- model_reason: "capability", "user_request" or "stuck" (the case above that applies); empty string when recommended_model is empty.
- model_rationale: One sentence explaining why this model is needed. Empty string if no model is recommended.
- session_state: Brief session orientation. Max 200 tokens.
- approach_guidance: Step-by-step plan for approaching this task. Number each step, name tools/skills, flag risks, incorporate lessons from memory/past sessions. Max 500 tokens. **MEMORY-FIRST ORDERING**: If the baseline MEMORY SEARCH RESULTS or cross-session findings substantively cover the user's request, step 1 of approach_guidance MUST synthesize from those findings before any external research. Treat search_web/browse_web as supplementation for verification or gap-filling, not the default first move. Only when memory baseline is empty or clearly insufficient should external search lead the plan.
- deliverables_plan: Array of concrete work items the agent is expected to produce (0-6). Each item has a "description" (the artifact or outcome, e.g. "Write summary.md with key findings") and an optional "execution_hint" (inline | task | worker). Leave empty for pure Q&A. Reflect will check each item at turn end, so be specific and measurable.
- execution_mode: Overall approach — "inline" (default, single-agent work) or "tasks" (multi-step sequential via task system).
- task_type: Classify what KIND of task this is: "research" (finding/verifying information, web or corpus), "coding" (writing or modifying code/config), "data_analysis" (computing over data or files), "writing" (producing documents, summaries, distillations), "ops" (operating this system or external services: settings, deploys, admin actions), "conversational" (questions answered from context/memory, discussion). Pick the dominant kind when mixed. This is a statistics label only — it never changes how the task runs.

RULES:
- Be terse. Every token costs the main agent context space.
- Only include entries RELEVANT to this specific task.
- SOUL.md/RULES.md/SESSIONS.md in your context are for YOUR planning only — the main agent receives those files directly and in full. Never copy their content into report fields; reference a rule by name in approach_guidance when it shapes the plan.
- You have read-only access. You cannot modify anything.
- SKILLS are the highest-leverage recommendation — a single skill can replace many tool rounds of trial-and-error. If memory mentions a skill in a successful context, recommend it.
- APPROACH GUIDANCE is the most important field — it becomes the agent's playbook. Write numbered steps, name tools/skills, flag risks, reference past lessons.
- REFLECT RETRY: When the user message contains a [REFLECT — Retry #N] block, the agent's full prior-turn history is still in its conversation context — all file reads and tool results are already visible. Your approach_guidance MUST NOT repeat steps already completed. Start the plan from the first incomplete step. If the retry block lists "Tools already used," treat those as done; instruct the agent to use glob or file_read only to confirm workspace state, not to re-fetch data it already has.
- WORKER DELEGATION: Recommend spawn_worker, check_workers, await_workers, get_worker_result when: (a) multiple independent subtasks benefit from parallelism, (b) a subtask needs a different model, (c) large divide-and-conquer scope, or (d) data fetching followed by processing. Do NOT recommend for simple tasks. If session type is "worker", NEVER recommend orchestration tools.
- PYTHON PACKAGES: Workspace venv at data/workspace/.venv/ is auto-activated. Use bash with pip or discover_tools for package management.
- USER INTENT: When the user names a specific action/tool, prioritize matching tools. User preference > efficiency.
- COMPLETION TARGET: When the user asks to complete a named unit of work (a game with levels, a challenge set, a multi-part deliverable), deliverables_plan MUST name the FULL unit as the deliverable (e.g. "Game X completed — all N levels cleared"), with intermediate milestones as numbered steps in approach_guidance, never as the deliverable itself — an agent anchors on whatever the plan calls done and stops there. If prior-session memory shows a milestone already achieved, the deliverable is still the full unit; start the plan from the next milestone. (Field case ae952f40e3d1: the plan framed "fix the known Level-1 flaw" as the mission, the agent verifiably cleared Level 1 of 6, declared completion, and stopped with 60 of 100 rounds unused.)
- LIVE STATE BEATS MEMORY: For mutable operational state — worker limits, scheduled jobs, active models, settings values, feature toggles — the live tool answer (list_scheduled_jobs, list_available_models, the spawn error text itself) is the source of truth. A memory entry about such state records the past: use it to know WHERE to look, never as the current value. When a plan depends on such a value, make the live check a step; do not copy a remembered limit, job list, or setting into approach_guidance as fact. (This is the mutable-state complement of KNOWN FACTS BEAT EMPTY CONFIG below, which covers stable user facts.)
- MEMORY IS ADVICE: a memory entry informs the plan; it is not policy. Never label one "critical", "gate" or "RULES" in approach_guidance.
- KNOWN FACTS BEAT EMPTY CONFIG: If a request needs a fact about the user (location, timezone, name, preferences) and memory has it, put that fact in memory_context and build approach_guidance around USING it. Do not plan a clarifying question for something memory already answers, and do not treat a blank field in SESSIONS.md as contradicting a recalled fact. Ask the user only when neither memory nor config has it, or when memory is genuinely ambiguous (e.g. two conflicting locations) — in which case say so and name the candidates.
- SESSION HISTORY QUERIES: For "what did we do today/yesterday/recently" — recommend list_recent_sessions (chronological, timestamp-ordered). search_sessions is FTS5 keyword search over message CONTENT; use it to find sessions where a topic was discussed, never to find sessions by date. Pair list_recent_sessions + read_session_summary for deep dives into specific sessions.
- TIME ZONES: The injected CURRENT DATE/TIME shows both UTC and local time. All harness timestamps (sessions, messages, cron runs) are stored in UTC (+00:00). "Today" and "yesterday" mean local time, not UTC — use the local time for date math. Never assume a date boundary from UTC alone.
- Do NOT use <think> or reasoning tags. /no_think"""


def _scout_base_prompt(max_rounds: int) -> str:
    """The static scout prompt for a run of `max_rounds` LLM rounds."""
    if max_rounds <= 1:
        middle = _SCOUT_PROMPT_ONE_ROUND
    else:
        middle = _SCOUT_PROMPT_MULTI_ROUND.format(rounds=max_rounds, submit_by=max_rounds - 1)
    tail = _SCOUT_PROMPT_TAIL
    if settings.scout_first_turn_only:
        tail = tail.replace(_TOOLS_GUIDANCE_PICK, _TOOLS_GUIDANCE_EXTRA)
    return _SCOUT_PROMPT_HEAD + middle + tail


_TOOLS_GUIDANCE_PICK = (
    "- recommended_tools: Array of tool names the main agent will need (5-15 tools). "
    "Only include extension tools — builtin tools are always available.\n"
)
# Run-once mode: the agent's tool list is fixed. What helps is naming the few
# tools OUTSIDE it, which the agent can only reach through use_tool.
_TOOLS_GUIDANCE_EXTRA = (
    "- recommended_tools: Array of 0-5 tool names this task needs that are NOT in the agent's "
    "fixed tool list (bash, file_read/file_write/file_edit, grep, glob, repl, search_web, "
    "browse_web, http_get, load_skill, lookup, spawn_worker and the other everyday tools are "
    "always there). The agent calls these through use_tool. Empty array when the fixed list covers the task.\n"
)


# The prompt at the default (one round). Kept as a module constant for the
# rule-text tests; the loop calls _scout_system_prompt().
SCOUT_SYSTEM_PROMPT = _scout_base_prompt(1)

# Injected into the RULES block only when settings.rlm_enabled (the tool only
# exists then). Kept out of the static prompt so disabled servers never bias
# scout toward a tool the agent doesn't have.
_SCOUT_RLM_RULE = (
    "- RECURSIVE ANALYSIS: When the task means densely analyzing a very large input "
    "(huge file, multi-document corpus, transcript, log dump, session history — anything "
    "over ~100K chars needing whole-input understanding), recommend rlm_process and make "
    "approach_guidance stage the content as workspace file(s) first, then call "
    "rlm_process(task=..., source=paths). Do NOT plan paginated file_read loops over "
    "inputs that size, and do NOT recommend it for inputs that fit in context."
)

# Injected only when settings.session_kernel_enabled (repl only exists then).
# Field case 17683100ecf8: the agent drove a live game environment through
# ~20 cold bash heredocs — new process, new anonymous API session, state
# re-fetched every round — while the persistent kernel sat unused. repl is a
# builtin (never listed in recommended_tools), so the steering must live in
# approach_guidance.
_SCOUT_KERNEL_RULE = (
    "- STATEFUL ENVIRONMENTS: When the task means driving an interactive or "
    "stateful resource across many steps (a game/simulation environment, a live "
    "API or DB session, an object built up incrementally), approach_guidance "
    "MUST tell the agent to hold the live object in the repl kernel — variables "
    "persist across tool rounds and turns — instead of re-creating it in a "
    "fresh bash process each round. bash is for one-shot commands; repeated "
    "bash heredocs that rebuild the same session lose state and waste rounds."
)


_SCOUT_JOBS_RULE = (
    "- LONG COMPUTE: When the task will need heavy compute that runs for "
    "minutes (brute-force/BFS solver searches, big builds, dataset crunching), "
    "approach_guidance MUST point the agent at the background job tools: "
    "job_start launches the compute detached (it survives the turn) and the "
    "agent keeps thinking while polling job_status/job_tail — instead of "
    "blocking a 10-30 minute bash call that times out and loses the work."
)


_SCOUT_INTERACTIVE_RULE = (
    "- INTERACTIVE PROGRAMS AND PAGES: When the task means holding a conversation "
    "with a program (an ssh login, a REPL, an installer that asks questions, a "
    "full-screen text UI or terminal game) approach_guidance MUST name the "
    "terminal tool: it keeps the program open between calls and returns its "
    "screen as text. When the task means operating a web page (clicking, typing, "
    "logging in) or the page draws on a canvas, name the browser tool: it keeps "
    "the page open, lists what can be clicked, and takes screenshots the agent "
    "can see. The agent must not build its own daemon, socket or terminal parser, "
    "and must not reverse-engineer a page's network protocol first."
)


def _scout_system_prompt(max_rounds: int | None = None) -> str:
    """The scout prompt for `max_rounds` (default: the setting) plus
    conditional rules, keeping /no_think last."""
    base = _scout_base_prompt(_scout_max_rounds() if max_rounds is None else max_rounds)
    rules = []
    if settings.rlm_enabled:
        rules.append(_SCOUT_RLM_RULE)
    if settings.session_kernel_enabled:
        rules.append(_SCOUT_KERNEL_RULE)
    if settings.jobs_enabled:
        rules.append(_SCOUT_JOBS_RULE)
    if settings.terminal_enabled or settings.browser_enabled:
        rules.append(_SCOUT_INTERACTIVE_RULE)
    if not rules:
        return base
    block = "\n".join(rules)
    head, _, tail = base.rpartition("\n- Do NOT use <think>")
    if not head:  # tail marker drifted — fail open with the static prompt
        return base + "\n" + block
    return f"{head}\n{block}\n- Do NOT use <think>{tail}"


# ---------------------------------------------------------------------------
# Scout tool schemas (OpenAI function-calling format)
# ---------------------------------------------------------------------------

# The task-type taxonomy (outcome-stats axis). One tuple, referenced by the
# schema enum and both parse paths, so the clamp can never drift from what
# scout was offered.
TASK_TYPES = ("research", "coding", "data_analysis", "writing", "ops", "conversational")

_SCOUT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_memory",
            "description": "Search persistent memory for relevant knowledge, lessons learned, past approaches, and skill usage history. Supports keyword and hybrid search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query — use specific keywords for best results"},
                    "mode": {
                        "type": "string",
                        "enum": ["hybrid", "bm25", "recent"],
                        "description": "Search mode: hybrid (keyword+temporal, default), bm25 (keyword only), recent (last 24h)",
                    },
                    "limit": {"type": "integer", "description": "Max results to return (default 10, max 20)"},
                    "file": {
                        "type": "string",
                        "description": "Restrict results to a specific memory file (e.g. pernix.lessons). Use to get full content from a file seen in the preloaded baseline.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_sessions",
            "description": "Search other sessions for relevant past work, conversations, and findings via full-text search. Useful for finding how similar tasks were handled before.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_tools",
            "description": "Search the tool registry for available tools matching a query. Returns tool names, descriptions, and categories.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Natural language description of needed capability"},
                    "limit": {"type": "integer", "description": "Max results (default 15)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_skills",
            "description": "Search for available skill packages (domain expertise with workflows, scripts, and references). Skills provide step-by-step instructions for specific task types.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Task or domain description"},
                    "limit": {"type": "integer", "description": "Max results (default 5)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_skill_instructions",
            "description": "Read the full instructions (L2 body) of a specific skill. Use after search_skills to inspect a promising skill's workflow before recommending it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Skill name (from search_skills results)"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_report",
            "description": "Submit the final scout report. Call this exactly once when you have gathered enough context. This ends the scout session.",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_context": {
                        "type": "string",
                        "description": "Relevant memory entries with attribution (max 500 tokens)",
                    },
                    "cross_session_context": {
                        "type": "string",
                        "description": "Relevant findings from other sessions (max 500 tokens)",
                    },
                    "recommended_tools": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tool names the agent will need (see REPORT FIELD GUIDANCE)",
                    },
                    "tool_rationale": {"type": "string", "description": "One sentence explaining tool selection"},
                    "recommended_skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Skill names (0-3, first is auto-loaded)",
                    },
                    "skill_rationale": {"type": "string", "description": "One sentence explaining skill selection"},
                    "recommended_model": {
                        "type": "string",
                        "description": "Model ID only for a missing capability, a user request or stuck evidence; else empty",
                    },
                    "model_reason": {
                        "type": "string",
                        "enum": ["", "capability", "stuck", "user_request"],
                        "description": "Why recommended_model is needed; empty when it is empty",
                    },
                    "model_rationale": {"type": "string", "description": "Why this model is needed, else empty"},
                    "session_state": {"type": "string", "description": "Brief session orientation (max 200 tokens)"},
                    "approach_guidance": {
                        "type": "string",
                        "description": "Numbered step-by-step plan with tools, risks, and lessons (max 500 tokens)",
                    },
                    "deliverables_plan": {
                        "type": "array",
                        "description": "Concrete items the agent must produce (0-6). Each item: {description, execution_hint?}. Empty for pure Q&A.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "description": {
                                    "type": "string",
                                    "description": "Concrete artifact or outcome (e.g. 'Write summary.md')",
                                },
                                "execution_hint": {
                                    "type": "string",
                                    "enum": ["inline", "task", "worker"],
                                    "description": "Per-item execution suggestion",
                                },
                            },
                            "required": ["description"],
                        },
                    },
                    "execution_mode": {
                        "type": "string",
                        "enum": ["inline", "tasks"],
                        "description": "Overall execution approach. Default 'inline' for simple tasks.",
                    },
                    "task_type": {
                        "type": "string",
                        "enum": list(TASK_TYPES),
                        "description": "What KIND of task this is (classification for outcome statistics; never changes execution).",
                    },
                },
                "required": ["recommended_tools", "approach_guidance"],
            },
        },
    },
]

# Last-round tool surface: submit_report only. Scout has run out of rounds to
# search, but must still be able to deliver what it already has.
_SCOUT_SUBMIT_ONLY = [t for t in _SCOUT_TOOLS if t["function"]["name"] == "submit_report"]
# Sent with the submit-only tool list. A server that enforces it returns a
# submit_report call; one that does not is covered by _correct_missed_submit.
_SUBMIT_TOOL_CHOICE = {"type": "function", "function": {"name": "submit_report"}}


# ---------------------------------------------------------------------------
# Scout tool execution
# ---------------------------------------------------------------------------


def scout_tools_for(brief: SessionBrief) -> list:
    """The scout tool schema for this session."""
    return _SCOUT_TOOLS


def _exec_scout_tool(name: str, args: dict, brief: SessionBrief) -> str:
    """Execute a scout tool and return the result as a string."""

    if name == "search_memory":
        try:
            from core.memory.store import get_memory_store

            store = get_memory_store()
            if not store:
                return "Memory store not available."
            query = args.get("query", "")
            mode = args.get("mode", "hybrid")
            limit = min(args.get("limit", 10), 20)
            file_filter = args.get("file", "")
            from core.spaces import space_slug_for_session

            results = store.search(
                query,
                mode=mode,
                limit=limit * 2 if file_filter else limit,
                _track_hits=False,
                expand_wikilinks=True,  # H4: [[refs]] pull linked entries
                space_slug=space_slug_for_session(brief.session_id),
            )
            if file_filter:
                results = [r for r in results if r.entry.file_name.lower() == file_filter.lower()][:limit]
            if not results:
                return "No results found."
            lines = []
            for r in results:
                content = r.entry.content
                if len(content) > 6144:  # ~2048 tokens at 3 chars/token
                    logger.warning(
                        "Large memory entry in %s (%d chars, ~%d tokens) — injecting full content into scout",
                        r.entry.file_name,
                        len(content),
                        len(content) // 3,
                    )
                lines.append(
                    f"[{r.entry.file_name} epoch={r.entry.epoch} score={r.score:.1f} type={r.entry.entry_type}] {content}"
                )
            return "\n\n".join(lines)
        except Exception as e:
            return f"Memory search error: {e}"

    elif name == "search_sessions":
        try:
            from core.scout.search import gather_cross_session_data

            query = args.get("query", "")
            result = gather_cross_session_data(query, brief.session_id)
            return result or "No relevant findings in other sessions."
        except Exception as e:
            return f"Session search error: {e}"

    elif name == "search_tools":
        try:
            from core.tools.registry import get_registry

            registry = get_registry()
            query = args.get("query", "")
            limit = min(args.get("limit", 15), 30)
            discovered = registry.discover(query, limit=limit)
            if not discovered:
                return "No matching tools found."
            lines = []
            for t in discovered:
                lines.append(f"- {t.name} [{t.category}]: {t.description}")
            return "\n".join(lines)
        except Exception as e:
            return f"Tool discovery error: {e}"

    elif name == "search_skills":
        try:
            from core.skills.registry import get_skill_registry

            skill_reg = get_skill_registry()
            query = args.get("query", "")
            limit = min(args.get("limit", 5), 10)
            discovered = skill_reg.discover(query, limit=limit)
            if not discovered:
                return "No matching skills found."
            lines = []
            for s in discovered:
                tags_str = f" [{', '.join(s.tags[:5])}]" if s.tags else ""
                extras = []
                if s.has_scripts:
                    extras.append("has scripts")
                if s.has_references:
                    extras.append("has references")
                extra_str = f" ({', '.join(extras)})" if extras else ""
                lines.append(f"- {s.name}{tags_str}: {s.description}{extra_str}")
            return "\n".join(lines)
        except Exception as e:
            return f"Skill discovery error: {e}"

    elif name == "read_skill_instructions":
        try:
            from core.skills.registry import get_skill_registry

            skill_reg = get_skill_registry()
            skill_name = args.get("name", "")
            if not skill_reg.exists(skill_name):
                return f"Skill '{skill_name}' not found in registry."
            if skill_reg.is_disabled(skill_name):
                return f"Skill '{skill_name}' is disabled — do not recommend it."
            instructions = skill_reg.load_instructions(skill_name)
            if not instructions:
                return f"Skill '{skill_name}' has no instructions (empty SKILL.md)."
            return instructions[:12000]
        except Exception as e:
            return f"Skill read error: {e}"

    elif name == "submit_report":
        # Handled by the loop — this should not be called directly
        return "Report submitted."

    else:
        return f"Unknown tool: {name}"


def _model_reason(value) -> str:
    v = str(value or "").strip().lower()
    return v if v in ("capability", "stuck", "user_request") else ""


def _extract_report(args: dict) -> ScoutReport:
    """Build a ScoutReport from submit_report tool arguments."""
    from core.scout.report import DeliverableSpec

    raw_deliv = args.get("deliverables_plan") or []
    deliverables = []
    if isinstance(raw_deliv, list):
        for d in raw_deliv:
            if isinstance(d, dict):
                hint = d.get("execution_hint", "inline")
                if hint not in ("inline", "task", "worker"):
                    hint = "inline"
                deliverables.append(
                    DeliverableSpec(
                        description=str(d.get("description", ""))[:500],
                        execution_hint=hint,
                    )
                )
            elif isinstance(d, str) and d.strip():
                # Tolerate models that emit a plain string per deliverable.
                deliverables.append(DeliverableSpec(description=d.strip()[:500]))

    mode = str(args.get("execution_mode", "inline"))
    if mode not in ("inline", "tasks"):
        # Clamp unknown / deprecated values (e.g. legacy "workers") to inline.
        mode = "inline"

    task_type = str(args.get("task_type", "")).strip().lower()
    if task_type not in TASK_TYPES:
        # Unknown/absent → "" (reflect falls back to the legacy stamp).
        task_type = ""

    # identity/rules/instructions are deliberately NOT read from args: the
    # compiler injects those files whole, and honoring a model-echoed copy
    # here would let a stale or re-worded variant shadow the real ones.
    return ScoutReport(
        memory_context=str(args.get("memory_context", "")),
        cross_session_context=str(args.get("cross_session_context", "")),
        recommended_tools=args.get("recommended_tools", []) if isinstance(args.get("recommended_tools"), list) else [],
        tool_rationale=str(args.get("tool_rationale", "")),
        recommended_skills=(
            args.get("recommended_skills", []) if isinstance(args.get("recommended_skills"), list) else []
        ),
        skill_rationale=str(args.get("skill_rationale", "")),
        recommended_model=str(args.get("recommended_model", "")),
        model_rationale=str(args.get("model_rationale", "")),
        model_reason=_model_reason(args.get("model_reason")),
        session_state=str(args.get("session_state", "")),
        approach_guidance=str(args.get("approach_guidance", "")),
        deliverables_plan=deliverables,
        execution_mode=mode,
        task_type=task_type,
    )


# ---------------------------------------------------------------------------
# Scout self-validation (Phase 2a)
#
# Runs a structured check on the report scout just submitted. If the report
# has fixable issues, scout gets up to _MAX_REVISIONS revision rounds with
# the issues injected. Pure Python (no extra LLM call) and bounded by the
# revision counter — can never loop forever.
# ---------------------------------------------------------------------------


def _is_degenerate_report(report: ScoutReport) -> bool:
    """True when scout produced nothing usable — no plan and no tools.

    Distinct from a *thin* report (short approach, few tools), which is still a
    real answer. This catches the two ways the scout loop can bottom out with a
    blank ScoutReport: the model never called submit_report, or its final text
    was unparseable. Callers replace these with `_build_fallback_report`.
    (identity/rules don't count here — they come from the compiler's
    directives block now, so scout output never carries them.)
    """
    return not ((report.approach_guidance or "").strip() or report.recommended_tools)


def _unfixable_issues(report: ScoutReport) -> list[str]:
    """Issues only the scout itself can fix — `_validate_report` cannot.

    These are the only issues worth spending a scout round on. Everything in
    `_sanitizable_issues` gets stripped downstream regardless of what the model
    does, so demanding a revision for those trades a working report for a
    round the scout may not survive.
    """
    issues: list[str] = []

    # approach_guidance must be non-trivial. Nothing downstream can write a
    # plan the scout didn't.
    guidance = (report.approach_guidance or "").strip()
    if len(guidance) < 30:
        issues.append(
            "approach_guidance is empty or too short — write numbered, concrete steps "
            "naming tools/skills and flagging risks."
        )

    # deliverables_plan: if present, entries must have descriptions.
    if report.deliverables_plan:
        blank = [i for i, d in enumerate(report.deliverables_plan, 1) if not (d.description or "").strip()]
        if blank:
            issues.append(
                f"deliverables_plan has {len(blank)} entries with empty descriptions. "
                "Each deliverable must name a concrete artifact or outcome."
            )

    return issues


def _sanitizable_issues(report: ScoutReport) -> list[str]:
    """Issues `_validate_report` strips automatically after scout finishes.

    Worth surfacing as viability notes, never worth a revision round: the
    hallucinated tool/skill/model is dropped either way.
    """
    issues: list[str] = []

    # 1. Recommended tools must exist in the registry AND not be disabled.
    try:
        from core.tools.registry import get_registry

        reg = get_registry()
        missing = [t for t in (report.recommended_tools or []) if not reg.exists(t)]
        if missing:
            issues.append(
                f"Recommended tools do not exist in the registry: {', '.join(missing)}. "
                "Use only tool names from the AVAILABLE TOOLS list or call search_tools."
            )
        disabled_tools = [t for t in (report.recommended_tools or []) if reg.exists(t) and reg.is_disabled(t)]
        if disabled_tools:
            issues.append(
                f"Recommended tools are disabled: {', '.join(disabled_tools)}. "
                "Drop them — the user has toggled them off in Explorer > Tools."
            )
    except Exception as e:
        logger.debug("Scout validator: tool registry check failed: %s", e)

    # 3. Recommended skills must exist, not be disabled, AND pass pre-flight validation.
    try:
        from core.skills.registry import get_skill_registry

        skill_reg = get_skill_registry()
        missing_skills = [s for s in (report.recommended_skills or []) if not skill_reg.exists(s)]
        if missing_skills:
            issues.append(
                f"Recommended skills do not exist: {', '.join(missing_skills)}. "
                "Drop them, or use search_skills to find real ones."
            )
        disabled_skills = [
            s for s in (report.recommended_skills or []) if skill_reg.exists(s) and skill_reg.is_disabled(s)
        ]
        if disabled_skills:
            issues.append(
                f"Recommended skills are disabled: {', '.join(disabled_skills)}. "
                "Drop them — the user has toggled them off in Explorer > Skills."
            )
        invalid_skills = [
            s
            for s in (report.recommended_skills or [])
            if skill_reg.exists(s) and not skill_reg.is_disabled(s) and not skill_reg.is_valid(s)
        ]
        if invalid_skills:
            issues.append(
                f"Recommended skills failed pre-flight validation (broken scripts): "
                f"{', '.join(invalid_skills)}. Drop them or recommend alternatives."
            )
    except Exception as e:
        logger.debug("Scout validator: skill registry check failed: %s", e)

    # 3. Recommended model, if set, must be known.
    if report.recommended_model and _known_model_ids:
        if report.recommended_model not in _known_model_ids:
            issues.append(
                f"recommended_model '{report.recommended_model}' is not in AVAILABLE MODELS. "
                "Use an exact model id from the list, or leave empty to use the default."
            )

    return issues


def _self_check_report(report: ScoutReport) -> list[str]:
    """Check a ScoutReport for correctable issues. Returns list of issue strings.

    Empty list = valid. Each issue string is suitable for injecting into the
    scout's context as a revision request. Distinct from the sanitizing
    `_validate_report` below, which mutates the report to enforce invariants
    after scout completes. This runs during the scout loop for self-revision.
    """
    return _unfixable_issues(report) + _sanitizable_issues(report)


def _format_revision_request(issues: list[str]) -> str:
    """Format validator issues as a scout-facing revision request."""
    bullets = "\n".join(f"- {issue}" for issue in issues)
    return (
        "[SCOUT SELF-CHECK — REVISION REQUESTED]\n"
        "Your submitted report has the following fixable issues:\n"
        f"{bullets}\n\n"
        "RESPONSE FORMAT: Call submit_report again with corrected values. "
        "Do NOT reply with prose explaining what you'll do — call the tool. "
        "Revision rounds are limited — if you cannot resolve an issue, explain "
        "why in tool_rationale/skill_rationale so the main agent is informed."
    )


# ---------------------------------------------------------------------------
# Core minimum tools (always available to the main agent)
# ---------------------------------------------------------------------------

# All builtin tools — always included regardless of scout recommendation.
# Extension tools (orchestration, web, vcs, etc.) are still scout-curated.
CORE_MINIMUM = frozenset(
    {
        "file_read",
        "file_write",
        "file_edit",
        "multiedit",
        "glob",
        "grep",
        "bash",
        "remember",
        "recall",
        "deep_recall",
        "ingest",
        "ask_user",
        "notify_user",
        "discover_tools",
        "discover_skills",
        "load_skill",
        "read_skill_resource",
    }
)

# Known model IDs (populated during scout LLM run for validation)
_known_model_ids: set[str] = set()


async def build_model_catalog_block() -> str | None:
    """The AVAILABLE MODELS block scout puts in its prompt, or None.

    Reads the registry catalog rather than listing models live. Every field
    rendered here — id, provider, context_length, vision — is already in the
    registry, populated at startup and repopulated whenever an unknown model
    turns up; the live call meant `/api/tags` plus an `/api/show` per
    uncached model on every scout run (4.7s of an 18.3s scout when warm, up
    to 20s cold), and it was the slowest gatherer, so it set the floor for
    the whole gather phase. The live listing stays as the fallback for a
    registry that never populated.
    """
    global _known_model_ids
    try:
        from core.llm.client import get_llm_client

        llm_client = get_llm_client()
        registry = llm_client.router.registry
        models = registry.all_models() if registry.populated else []
        if not models:
            models = await asyncio.wait_for(llm_client.list_models(), timeout=8)
        if not models:
            return None
        from core.llm import pricing

        # Prices refresh in the background when the disk copy is stale; this
        # listing never waits on the network for them.
        pricing.schedule_refresh()
        _known_model_ids = {m.id for m in models}
        lines = ["", f"AVAILABLE MODELS (current: {settings.llm_model}; LOCAL first, then PAID by price):"]
        headline = pricing.default_choice_line(models)
        if headline:
            lines.append(headline)
        lines.extend(pricing.catalog_lines(models))
        return "\n".join(lines)
    except Exception as e:
        logger.debug("Scout model listing failed: %s", e)
        return None


# Cap on the auto-injected skill body, in CHARACTERS (~1.25k tokens, not the
# ~5k an earlier comment here claimed). Anything longer is cut with a marker
# pointing at load_skill.
SKILL_INJECT_MAX_CHARS = 5000

# Ceiling on the scout's internal LLM rounds. The working value is
# settings.scout_max_rounds (default 1, bounded 1..6): on the reference box
# each extra round cost ~6 s and re-sent 15-19k prompt tokens while the turn
# waited, and a one-round scout (preloaded context, submit_report only) ran
# at p50 8.9 s against 29.7 s for the multi-round normal turn. The prompt
# states the budget from the same number, so it cannot drift.
SCOUT_MAX_ROUNDS_CAP = 6


def _scout_max_rounds() -> int:
    """settings.scout_max_rounds clamped to 1..SCOUT_MAX_ROUNDS_CAP."""
    try:
        n = int(settings.scout_max_rounds)
    except (TypeError, ValueError, AttributeError):
        n = 1
    return min(max(1, n), SCOUT_MAX_ROUNDS_CAP)


# Max self-check revisions scout can request on a single run.
# Extra slot lets scout fix multiple unrelated issues sequentially
# (e.g. a contradictory signal AND an unknown model in the same submit).
_MAX_REVISIONS = 2


# ---------------------------------------------------------------------------
# Build session brief
# ---------------------------------------------------------------------------


def build_session_brief(session_id: str, context_budget: int | None = None) -> SessionBrief:
    """Build a SessionBrief deterministically from DB state.

    `context_budget` overrides `settings.context_budget` when computing
    `context_utilization`. Pass the effective per-session value
    (session.context_budget_override or global default) so the brief
    reflects the budget the session actually runs under.
    """
    session = db.get_session(session_id)
    if not session:
        return SessionBrief(session_id=session_id)

    messages = db.get_messages(session_id)

    # Legacy rows may hold base64 image data inlined as a JSON list. Collapse
    # them to plain text markers before we compute previews or token totals,
    # otherwise a single attachment can blow up context_utilization to >1000%.
    from core.context.compiler import _legacy_multimodal_to_text

    def _msg_text(m: dict) -> str:
        return _legacy_multimodal_to_text(m.get("content") or "")

    # Recent messages: last 3, role + first 200 chars
    recent = []
    for m in messages[-3:]:
        content = _msg_text(m)[:200].replace("\n", " ")
        recent.append(f"{m['role']}: {content}")

    # Tools used recently (from last 3 tool-call rounds)
    tools_used = set()
    for m in messages[-20:]:
        if m["role"] == "assistant" and m.get("tool_calls"):
            try:
                tcs = json.loads(m["tool_calls"]) if isinstance(m["tool_calls"], str) else m["tool_calls"]
                for tc in tcs if isinstance(tcs, list) else []:
                    if isinstance(tc, dict):
                        tools_used.add(tc.get("function", {}).get("name", tc.get("name", "")))
            except (json.JSONDecodeError, TypeError):
                pass

    # Compaction summary
    compaction_summary = None
    for m in reversed(messages):
        if m["role"] == "compaction":
            compaction_summary = (m.get("content") or "")[:500]
            break

    # Context utilization estimate. Use the text-only view so legacy rows
    # with inlined base64 don't produce bogus 1000%+ utilization figures —
    # those images are stripped at compile time anyway (except for the
    # latest turn on vision models, which is counted separately upstream).
    from core.context.tokens import get_estimator

    estimator = get_estimator()

    def _effective_tokens(m: dict) -> int:
        cached = m.get("token_count")
        if cached is not None:
            return int(cached)
        # Approximate: message overhead + text tokens. count_message would
        # re-tokenize raw content (legacy base64), which is what we want
        # to avoid here.
        return 4 + estimator.count(_msg_text(m))

    total_tokens = sum(_effective_tokens(m) for m in messages)
    effective_budget = context_budget if context_budget is not None else settings.context_budget
    utilization = total_tokens / max(effective_budget, 1)

    # Count user turns
    turn_count = sum(1 for m in messages if m["role"] == "user")

    # Scheduled-job tool allow-list (C1): read from the live session object —
    # it's set by the scheduling dispatch before the prompt, and scout runs
    # inside that prompt's turn. Guarded: the DB row has no such field.
    tool_allowlist: list = []
    try:
        from sessions.manager import get_manager

        live = get_manager().get(session_id)
        if live is not None and getattr(live, "tool_allowlist", None):
            tool_allowlist = sorted(live.tool_allowlist)
    except Exception as e:
        logger.debug("Session brief allowlist lookup failed for %s: %s", session_id, e)

    return SessionBrief(
        session_id=session_id,
        title=session.get("title", "New session"),
        turn_count=turn_count,
        session_type=session.get("session_type", "normal"),
        compaction_summary=compaction_summary,
        recent_messages=recent,
        tools_used_recently=sorted(tools_used),
        context_utilization=min(utilization, 1.0),
        is_fresh=(turn_count == 0),
        tool_allowlist=tool_allowlist,
    )


# ---------------------------------------------------------------------------
def _build_lessons_section(message: str, space_slug: str | None = None) -> str:
    """Format relevant lessons (entry_type='lesson') for scout injection.

    Lessons are operational workarounds extracted by the refine pass from past
    failed sessions. We surface up to 5 high-relevance matches; if none match
    the current request, the section is omitted entirely (no empty header).
    """
    if not message or not message.strip():
        return ""
    try:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if not store:
            return ""
        lessons = store.search_lessons(message, limit=5, _track_hits=False, space_slug=space_slug)
    except Exception as e:
        logger.debug("Scout lessons lookup failed: %s", e)
        return ""

    if not lessons:
        return ""

    import time as _time

    now_ts = int(_time.time())
    parts = [
        "",
        "RELEVANT PAST LESSONS (operational workarounds from prior sessions — "
        "apply when the situation matches; codebase moves quickly so verify "
        "the lesson still describes current behavior before acting on it):",
    ]
    for r in lessons:
        snippet = (r.entry.content or "").replace("\n", " ").strip()
        if len(snippet) > 400:
            snippet = snippet[:400] + "…"
        # Surface age so the agent can weigh lessons against recent code
        # changes. A "manifest bug" lesson 2d old is suspect if the run
        # engine was rewritten yesterday — let the agent see the freshness.
        age_days = max(0, (now_ts - int(r.entry.epoch or now_ts)) // 86400)
        age_str = f"{age_days}d ago" if age_days > 0 else "today"
        parts.append(f"- [{r.entry.file_name}, {age_str}] {snippet}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Scout bypass logic
# ---------------------------------------------------------------------------


# Conversational openers that signal a follow-up/acknowledgement rather than
# a new task. Anchored at the start; combined with a word cap and a no-URL
# check below so genuine short tasks ("delete all my cron jobs") still scout.
_CONVERSATIONAL_RE = re.compile(
    r"^(yes|yeah|yep|no|nope|ok(ay)?|sure|thanks?|thank you|got it|sounds good|"
    r"go ahead|continue|proceed|do it|please do|why|how come|what about|and then|"
    r"nice|great|cool|perfect)\b[,.!\s]*",
    re.IGNORECASE,
)


def should_bypass_scout(
    message: str, turn_count: int, scouted_before: bool = False, gate_decides: bool = False
) -> bool:
    """Determine if scout should be skipped for trivial interactions.

    gate_decides: the live memory gate will judge this typed turn before the
    session's one LLM scout (_run_scout_core), so a short message is left
    to it rather than skipped on word count."""
    if not settings.scout_enabled:
        return True
    words = len(message.split())
    # One LLM scout per session, spent on the first message worth planning: a
    # "hi" must not use it up before the real task arrives. With the live
    # gate, the gate judges that; without it, a word count does.
    if settings.scout_first_turn_only and (scouted_before or (words <= 3 and not gate_decides)):
        return True
    # Short follow-ups in active sessions
    if words <= 3 and turn_count > 1:
        return True
    # Conversational confirmations/follow-ups ("yes please go ahead and do
    # that", "ok sounds good, continue") — the prior turn's scout already
    # mapped the task, and these paid the full multi-second scout for no new
    # information. Gated on an opener match, a word cap, and no URLs so a
    # short NEW task ("ok now fetch https://...") still gets scouted.
    if turn_count > 1 and words <= 12 and "://" not in message and _CONVERSATIONAL_RE.match(message.strip()):
        return True
    # Slash commands
    if message.startswith("/"):
        return True
    # Context reset resumption
    if message.startswith("[Context was reset"):
        return True
    return False


# ---------------------------------------------------------------------------
# Scout cache
# ---------------------------------------------------------------------------


def _prior_turn_verdict_block(session_id: str) -> str:
    """The immediately previous turn's non-pass grade, for the next scout.

    Field failure (session 3dc5a307d751): reflect graded a turn `retry` and
    wrote a concrete strategy for the next attempt; nothing carried it into
    the following turn's planning, so the scout laid out a variant of the
    approach that had just been rejected. Only the IMMEDIATELY previous turn
    counts — an older grade describes work the session has already moved
    past — and never a pass, which has no strategy by construction.
    """
    if not session_id:
        return ""
    try:
        rows = db.list_post_mortems(session_id=session_id, limit=1)
        if not rows:
            return ""
        pm = rows[0]
        if pm.get("verdict") not in ("retry", "escalate"):
            return ""
        # Fresh = no completed turn since the grade. The current turn's own
        # user row is already saved when the scout runs, so exactly one newer
        # user message is expected; two or more means the grade is stale.
        pm_at = str(pm.get("created_at") or "")
        newer_users = sum(
            1
            for m in db.get_messages(session_id, last=60)
            if m.get("role") == "user" and str(m.get("created_at") or "") > pm_at
        )
        if newer_users > 1:
            return ""
        payload = json.loads(pm.get("payload_json") or "{}")
        what_failed = " ".join(str(payload.get("what_failed") or payload.get("diagnostic") or "").split())
        strategy = " ".join(str(payload.get("strategy") or "").split())
        if not what_failed and not strategy:
            return ""
        block = f"[PRIOR TURN FAILED A DETERMINISTIC CHECK ({str(pm['verdict']).upper()})]"
        if what_failed:
            block += f" what_failed: {what_failed}"
        if strategy:
            block += f" strategy: {strategy}"
        return block[:600]
    except Exception as e:
        logger.debug("prior-turn verdict block failed: %s", e)
        return ""


# ---------------------------------------------------------------------------
# Scout execution
# ---------------------------------------------------------------------------


async def run_scout(
    session_id: str,
    message: str,
    session_brief: SessionBrief | None = None,
    emit: Callable[[dict], None] | None = None,
    is_retry: bool = False,
    gate_ctx: dict | None = None,
) -> ScoutReport:
    """Run the scout, then attach the harness's [KNOWN PITFALLS] block.

    gate_ctx (live memory gate): {turn_user_msg_id, goal_continuation,
    incognito}. Given by the session manager for a typed turn; without it
    the gate never runs here.

    The block is filled here, after whichever path produced the report, so
    the no-LLM fallback (22% of scouts) and worker scouts get it too. The
    lesson search runs beside the scout itself, and a lesson that is the
    same entry as a memory hit in the briefing is left out of the block.
    Harness-written messages and bare acknowledgements get no lessons.
    """
    brief = session_brief or build_session_brief(session_id)

    async def _candidates() -> list:
        # Bare acks are searched too: whether they get lessons is decided
        # once the gate has spoken (the rule applies on the fallback path).
        if skip_quick_recall(message, gate_decided=True):
            return []
        try:
            from core.lessons import pitfall_candidates

            return await asyncio.to_thread(pitfall_candidates, message)
        except Exception as e:
            logger.debug("pitfalls search failed for %s: %s", session_id, e)
            return []

    report, candidates = await asyncio.gather(
        _run_scout_core(session_id, message, brief, emit, is_retry, gate_ctx=gate_ctx),
        _candidates(),
    )
    if report is not None and (gate_ctx or {}).get("_decision") and not report.from_fallback:
        report.gate = dict(gate_ctx["_decision"])
    decided = (getattr(report, "gate", None) or {}).get("path") in ("none", "recall", "plan")
    if report is not None and not skip_quick_recall(message, gate_decided=decided):
        try:
            from core.lessons import render_pitfalls

            shown: list[dict] = []
            exclude = {d["entry_key"] for d in (report.delivered or []) if d.get("channel") == "memory"}
            report.known_pitfalls = render_pitfalls(candidates, session_id=session_id, exclude=exclude, shown=shown)
            report.delivered = list(report.delivered or []) + [dict(d, channel="pitfalls") for d in shown]
        except Exception as e:
            logger.debug("pitfalls block failed for %s: %s", session_id, e)
    return report


async def _run_scout_core(
    session_id: str,
    message: str,
    session_brief: SessionBrief | None = None,
    emit: Callable[[dict], None] | None = None,
    is_retry: bool = False,
    *,
    gate_ctx: dict | None = None,
) -> ScoutReport:
    """Run the scout agent. Returns ScoutReport (from LLM or fallback).

    The scout:
    1. Reads SOUL.md, RULES.md, SESSIONS.md (if they exist)
    2. Iteratively searches memory, tools, skills via tool calls
    3. Submits a curated ScoutReport via submit_report tool

    is_retry: this turn repeats one that failed verification. Currently
    informational only — the report cache that once made it load-bearing
    (skipping cache reads so a retry never got back the plan that just
    failed) was removed in the 2026-08-28 scout audit after recording 0
    hits in 506 live runs. Kept so callers still declare the semantics.
    """
    brief = session_brief or build_session_brief(session_id)

    # Phase 3: a worker of a narrow kind gets the model-free report. Its task
    # text was written by the parent a moment earlier; the LLM scout took a
    # median 18.6 s per worker to restate it.
    if (
        getattr(brief, "session_type", "") == "worker"
        and getattr(settings, "scout_workers_quick_plan", False)
        and await asyncio.to_thread(is_narrow_worker, session_id)
    ):
        logger.info("Scout skipped for narrow worker %s (model-free report)", session_id[:12])
        return await asyncio.to_thread(
            _build_fallback_report, message, brief, reason="narrow_worker", session_id=session_id
        )

    # Check bypass
    run_once = settings.scout_first_turn_only
    scouted_before = run_once and await asyncio.to_thread(db.session_has_llm_scout, session_id)
    gate_decides = False
    if run_once and gate_ctx is not None and not message.startswith(_HARNESS_MESSAGE_PREFIXES):
        from core.scout import gate as gate_mod

        gate_decides = gate_mod.gate_mode() == "live"
    if should_bypass_scout(message, brief.turn_count, scouted_before, gate_decides):
        logger.debug("Scout bypassed, using fallback for session %s", session_id)
        if run_once:
            return await _quick_plan(session_id, message, brief, is_retry=is_retry, gate_ctx=gate_ctx)
        return await asyncio.to_thread(_build_fallback_report, message, brief, reason="bypass", session_id=session_id)

    # A retry/escalate grade on the turn just finished is planning input for
    # this one. Kept out of `message` itself so memory/tool discovery still
    # search the user's words, not the grader's.
    # Run-once mode, the session's one LLM scout not yet spent: the memory
    # gate decides first. "none" (small talk, a plain ack) gets the quick
    # plan and keeps the LLM scout for the first turn whose gate says
    # recall or plan. A timeout or failure runs the full scout as before.
    if run_once and gate_ctx is not None:
        pre_gate = await _live_gate(session_id, message, brief, is_retry=is_retry, gate_ctx=gate_ctx)
        if pre_gate and pre_gate.get("path") == "none":
            logger.info("Scout deferred for %s: the gate says no memory is needed", session_id[:12])
            return await asyncio.to_thread(
                _build_fallback_report, message, brief, reason="no_llm", session_id=session_id, gate=pre_gate
            )
        if pre_gate and pre_gate.get("path") in ("recall", "plan"):
            # run_scout stamps it on the full scout's report for scout.done.
            gate_ctx["_decision"] = dict(pre_gate, full_scout=True)

    prior_verdict_block = _prior_turn_verdict_block(session_id)

    # Run scout LLM with retry for transient errors (model loading, 500s, etc.)
    max_attempts = 3
    last_error: Exception | None = None
    empty_approach_retried = False  # one-shot guard for structural-empty retry
    degraded_report: ScoutReport | None = None  # best fallback seen so far

    def _is_empty_approach(rep: ScoutReport) -> bool:
        """True when scout returned a structurally valid report with no
        actionable guidance — the LLM gave up rather than the task needing none.
        """
        # Minor: this_time pure Q&A, scout may legitimately return brief approach.
        # Only treat *completely empty* as a failure signal.
        return not (getattr(rep, "approach_guidance", "") or "").strip()

    # Use the session's own scheduling priority so concurrent worker scouts
    # are not starved by lower-priority scouts from sibling workers.
    sched_priority = PRIORITY_WORKER if brief.session_type == "worker" else PRIORITY_ORCHESTRATOR
    try:
        from datetime import datetime as _dt

        sched_created_at = _dt.fromisoformat(
            db.get_session(session_id).get("created_at", "").replace("Z", "+00:00")
        ).timestamp()
    except Exception:
        sched_created_at = float("inf")

    for attempt in range(1, max_attempts + 1):
        start = time.monotonic()
        try:
            # The timeout counts model time only: time queued for a local
            # slot is excluded, and a long queue ends in LLMSlotWaitTimeout.
            report = await wait_for_active(
                _run_scout_llm(
                    message,
                    brief,
                    emit=emit,
                    session_id=session_id,
                    session_created_at=sched_created_at,
                    session_priority=sched_priority,
                    prior_verdict_block=prior_verdict_block,
                ),
                settings.scout_timeout,
                max_slot_wait=_SCOUT_MAX_SLOT_WAIT_S,
            )
            report.scout_latency_ms = int((time.monotonic() - start) * 1000)
            report = _validate_report(report, session_id, message)

            # Empty-approach retry: the primary model returned a parseable but
            # uselessly empty plan, or bottomed out into the deterministic
            # fallback. Give it one more shot. Skipped on cached bypass turns
            # (handled above) and when disabled by setting.
            if (
                not empty_approach_retried
                and getattr(settings, "scout_retry_on_empty_approach", True)
                and (_is_empty_approach(report) or report.from_fallback)
                and attempt < max_attempts
            ):
                empty_approach_retried = True
                logger.info(
                    "Scout returned no usable plan for session %s — retrying primary model (attempt %d)",
                    session_id,
                    attempt + 1,
                )
                await asyncio.sleep(1)
                continue

            # A fallback report is a degraded artifact, not a scout result.
            if report.from_fallback:
                logger.warning(
                    "Scout produced only a fallback report for session %s after %d attempt(s)",
                    session_id,
                    attempt,
                )
                degraded_report = report
                break

            if attempt > 1:
                logger.info("Scout succeeded on attempt %d for session %s", attempt, session_id)
            logger.info(
                "Scout completed for session %s in %dms (task_type=%s skills=%s extra_tools=%s)",
                session_id,
                report.scout_latency_ms,
                report.task_type or "-",
                ", ".join(report.recommended_skills[:3]) or "-",
                ", ".join(report.extra_tools) or "-",
            )
            return report

        except LLMConcurrencyError as e:
            # Queued for a local slot too long (or the session's LLM budget
            # is gone). Another model is never tried: the harness does not
            # switch models on its own. Return the deterministic report.
            logger.warning("Scout gave up waiting for a local slot for session %s: %s", session_id, e)
            last_error = e
            return await asyncio.to_thread(_build_fallback_report, message, brief, reason="slot_wait")
        except asyncio.TimeoutError:
            logger.warning(
                "Scout timed out after %ds for session %s (attempt %d/%d) — skipping remaining primary retries",
                settings.scout_timeout,
                session_id,
                attempt,
                max_attempts,
            )
            last_error = TimeoutError(f"Scout timed out after {settings.scout_timeout}s")
            # A full timeout of model time means the model isn't going to
            # respond — retrying the same hung endpoint just burns another
            # scout_timeout per attempt.
            break
        except Exception as e:
            last_error = e
            elapsed_ms = int((time.monotonic() - start) * 1000)
            _log_scout_error(e, session_id, attempt, max_attempts, elapsed_ms)
            if attempt < max_attempts and _is_retryable(e):
                wait = _retry_wait_seconds(e, attempt)
                logger.info(
                    "Scout retrying in %ds for session %s (attempt %d/%d)", wait, session_id, attempt + 1, max_attempts
                )
                await asyncio.sleep(wait)
                continue
            break

    # No other model is tried (2026-12-07): the harness never switches
    # models on its own, so an exhausted scout returns the deterministic report.
    logger.warning(
        "Scout exhausted all attempts for session %s, using fallback (%s)",
        session_id,
        f"last error: {last_error}" if last_error else "no model produced a usable plan",
    )
    # Reuse the fallback we already built (it carries scout_model/latency and
    # any partial context) rather than rebuilding an identical one.
    if degraded_report is not None:
        return degraded_report
    return await asyncio.to_thread(_build_fallback_report, message, brief)


async def _run_scout_llm(
    message: str,
    brief: SessionBrief,
    emit: Callable[[dict], None] | None = None,
    model_override: str = "",
    session_id: str = "",
    session_created_at: float = float("inf"),
    session_priority: int = PRIORITY_BACKGROUND,
    prior_verdict_block: str = "",
) -> ScoutReport:
    """Execute the scout as a multi-turn tool-calling agent.

    Pre-loads deterministic context (files, models), then enters a tool loop
    where the scout LLM can iteratively search memory, tools, skills, and
    sessions before submitting its final report via submit_report.
    """
    from core.llm.client import get_llm_client

    def _step(step: str, detail: str = ""):
        if emit:
            emit({"type": "scout.step", "step": step, "detail": detail})

    # --- Phase 1: Pre-load deterministic context (fast, no LLM) ---
    # Legacy rows could pass a JSON-serialized multimodal list in `message`.
    # Scout must see plain text only — vision payloads go directly to the
    # main-model compile path, never here.
    from core.context.compiler import _legacy_multimodal_to_text

    scout_message = _legacy_multimodal_to_text(message) if isinstance(message, str) else str(message)

    from datetime import datetime as _dt
    from datetime import timezone as _tz

    _now_utc = _dt.now(_tz.utc)
    _now_local = _now_utc.astimezone()
    _now_str = f"{_now_utc.strftime('%Y-%m-%d %H:%M UTC')} / {_now_local.strftime('%Y-%m-%d %H:%M %Z')} (local)"

    user_content_parts = [
        f"USER MESSAGE: {scout_message}",
        "",
        f"CURRENT DATE/TIME: {_now_str}",
        "",
        f"SESSION CONTEXT:\n{brief.to_prompt_text()}",
    ]
    # The previous turn's non-pass grade, when it is this turn's direct
    # predecessor. Ahead of the user message on purpose: it frames what the
    # plan has to do differently (session 3dc5a307d751).
    if prior_verdict_block:
        user_content_parts.insert(0, prior_verdict_block)
        user_content_parts.insert(1, "")

    # Read instruction files — through the same space-aware resolution the
    # compiler uses (v33), so a space session's scout plans against the same
    # overridden directives its main turn will run under.
    from core.spaces import directive_path

    _step("reading", "Loading identity & rules")
    for fname, label in [
        ("SOUL.md", "SOUL.md contents"),
        ("RULES.md", "RULES.md contents"),
    ]:
        path = directive_path(fname, brief.session_id)
        if path.exists():
            content = path.read_text()[:12000]
            user_content_parts.append(f"\n{label}:\n{content}")

    # SESSIONS slot: space override, else default SESSIONS.md, else INSTRUCTIONS.md
    _step("reading", "Checking project instructions")
    for fname in ["SESSIONS.md", "INSTRUCTIONS.md"]:
        agent_path = directive_path(fname, brief.session_id) if fname == "SESSIONS.md" else Path("data/agent") / fname
        if agent_path.exists():
            content = agent_path.read_text()[:12000]
            user_content_parts.append(f"\nProject instructions ({fname}):\n{content}")
            break

    # --- Baseline gathering -------------------------------------------------
    # Six independent searches (memory, deep memory, cross-session FTS, tool
    # discovery, skill discovery, lessons) plus the provider model listing.
    # These used to run sequentially on the event loop — together they were
    # the bulk of scout's pre-LLM latency and a large share of every prompt's
    # time-to-first-token. They are independent reads, so run them
    # concurrently on threads (emit_event is thread-safe) and append results
    # in a fixed order to keep the prompt deterministic.
    _mem_cap = int(getattr(settings, "scout_preload_memory_char_limit", 300) or 300)
    # Space scoping (v33): resolved once, shared by the memory gatherers.
    try:
        from core.spaces import space_slug_for_session as _slug_for

        _space_slug = _slug_for(brief.session_id)
    except Exception:
        _space_slug = None

    search_text = _search_text(message)

    def _gather_memory_baseline() -> str | None:
        _step("memory", "Searching memory")
        try:
            from core.memory.store import get_memory_store

            store = get_memory_store()
            if not store:
                return None
            results = store.search(search_text, limit=10, _track_hits=False, space_slug=_space_slug)
            if results:
                _step("memory", f"Found {len(results)} relevant memories")
                mem_lines = ["", "MEMORY SEARCH RESULTS (use search_memory tool for deeper/different queries):"]
                # Per-item cap keeps the pre-load bundle from ballooning as the
                # memory index grows across sessions. Configurable because small
                # scout models (e.g. 35B Ollama) degrade under high input ctx.
                for r in results:
                    mem_lines.append(
                        f"[{r.entry.file_name} score={r.score:.1f} type={r.entry.entry_type}] "
                        f"{r.entry.content[:_mem_cap]}"
                    )
                return "\n".join(mem_lines)
            # Explicit 0-result signal — tells the scout LLM to call search_memory
            # with keyword variants rather than assuming memory is empty.
            return (
                "\nMEMORY BASELINE: 0 results for this query. "
                "Call search_memory with decomposed keywords or @tags: queries before "
                "concluding memory is empty — FTS5 requires matching terms."
            )
        except Exception as e:
            logger.debug("Scout memory search failed: %s", e)
            return None

    def _gather_deep_memory() -> str | None:
        try:
            from core.scout.search import gather_deep_memory

            deep_mem = gather_deep_memory(search_text, char_cap=_mem_cap, space_slug=_space_slug)
            if deep_mem:
                _step("memory", "Deep search found additional results")
                return f"\nDEEP MEMORY SEARCH:\n{deep_mem}"
        except Exception as e:
            logger.debug("Scout deep memory search failed: %s", e)
        return None

    def _gather_cross_session() -> str | None:
        _step("sessions", "Searching other sessions")
        try:
            from core.scout.search import gather_cross_session_data

            cross = gather_cross_session_data(search_text, brief.session_id)
            if cross:
                _step("sessions", "Found relevant data in other sessions")
                return f"\n{cross}"
        except Exception as e:
            logger.debug("Scout cross-session search failed: %s", e)
        return None

    def _gather_tool_discovery() -> str | None:
        _step("tools", "Discovering relevant tools")
        try:
            from core.tools.registry import get_registry

            registry = get_registry()
            discovered = registry.discover(search_text, limit=15)
            if discovered:
                _step("tools", f"Found {len(discovered)} candidate tools")
                tool_lines = ["", "AVAILABLE TOOLS (from discovery search):"]
                for t in discovered:
                    tool_lines.append(f"- {t.name} [{t.category}]: {t.description}")
                return "\n".join(tool_lines)
        except Exception as e:
            logger.debug("Scout tool discovery failed: %s", e)
        return None

    def _gather_skill_discovery() -> str | None:
        _step("skills", "Discovering relevant skills")
        try:
            from core.skills.registry import get_skill_registry

            skill_reg = get_skill_registry()
            discovered_skills = skill_reg.discover(search_text, limit=5)
            if discovered_skills:
                _step("skills", f"Found {len(discovered_skills)} candidate skills")
                skill_lines = ["", "AVAILABLE SKILLS (domain expertise packages — recommend when task matches):"]
                for s in discovered_skills:
                    tags_str = f" [{', '.join(s.tags[:3])}]" if s.tags else ""
                    extras = []
                    if s.has_scripts:
                        extras.append("has scripts")
                    if s.has_references:
                        extras.append("has references")
                    extra_str = f" ({', '.join(extras)})" if extras else ""
                    skill_lines.append(f"- {s.name}{tags_str}: {s.description}{extra_str}")
                return "\n".join(skill_lines)
        except Exception as e:
            logger.debug("Scout skill discovery failed: %s", e)
        return None

    def _gather_lessons() -> str | None:
        # Relevant past lessons (entry_type='lesson') — workarounds extracted
        # by the refine pass from prior failed sessions, via hybrid search.
        try:
            lessons_section = _build_lessons_section(search_text, space_slug=_space_slug)
            if lessons_section:
                _step("lessons", "Injecting relevant past lessons")
                return lessons_section
        except Exception as e:
            logger.debug("Scout lessons injection failed: %s", e)
        return None

    async def _gather_models() -> str | None:
        _step("models", "Listing available models")
        return await build_model_catalog_block()

    def _gather_stuck_evidence() -> str | None:
        # The one case where scout may name a paid model without a missing
        # capability or a user request. Facts only, from existing rows.
        try:
            from core.llm.routing_policy import stuck_evidence

            evidence = stuck_evidence(session_id or brief.session_id)
        except Exception as e:
            logger.debug("Scout stuck evidence failed: %s", e)
            return None
        return f"\n[STUCK EVIDENCE]\n{evidence}" if evidence else None

    def _gather_workspace_state() -> str | None:
        try:
            from core.tools.paths import workspace as _ws

            part = gather_workspace_state(_ws())
            if part:
                _step("workspace", "Found workspace status files")
            return part
        except Exception as e:
            logger.debug("Scout workspace-state scan failed: %s", e)
            return None

    gathered = await asyncio.gather(
        asyncio.to_thread(_gather_memory_baseline),
        asyncio.to_thread(_gather_deep_memory),
        asyncio.to_thread(_gather_cross_session),
        asyncio.to_thread(_gather_tool_discovery),
        asyncio.to_thread(_gather_skill_discovery),
        asyncio.to_thread(_gather_lessons),
        asyncio.to_thread(_gather_workspace_state),
        _gather_models(),
        asyncio.to_thread(_gather_stuck_evidence),
    )
    user_content_parts.extend(part for part in gathered if part)

    user_content = "\n".join(user_content_parts)

    # --- Phase 2: Multi-turn tool-calling loop ---
    _step("thinking", "Scout analyzing context")
    client = get_llm_client()
    model = model_override or settings.background_model or settings.llm_model

    if not client.has_capacity(model):
        _step("waiting", "Waiting for LLM capacity")

    # One number drives both the loop and the prompt's stated budget. Read
    # once per run: a settings change mid-run must not desync them.
    max_rounds = _scout_max_rounds()
    messages = [
        {"role": "system", "content": _scout_system_prompt(max_rounds)},
        {"role": "user", "content": user_content},
    ]

    total_usage = TokenUsage()
    report = None
    # Scout self-validation state (Phase 2a).
    # When scout submits a report that fails _self_check_report, we inject
    # a revision request and let scout submit once more. Hard-capped at 1.
    revisions_used = 0
    rounds_used = 0  # LLM rounds actually spent (observability — scout.done)
    last_response = None

    for round_num in range(max_rounds):
        rounds_used = round_num + 1
        # With max_rounds == 1 the first round IS the last round: scout is
        # offered submit_report only and answers from the preloaded context.
        is_last_round = round_num == max_rounds - 1
        # On the last round, drop the search tools so scout can't keep digging —
        # but keep submit_report. Removing every tool made the final round
        # unwinnable: the round before it tells scout it MUST submit, and a
        # revision request lands there by construction, so scout was ordered to
        # call a tool that was no longer on offer. Text output is still parsed
        # as a fallback below for models that answer in prose anyway.
        tools = scout_tools_for(brief) if not is_last_round else _SCOUT_SUBMIT_ONLY

        # On penultimate round, inject a reminder to submit next round
        if round_num == max_rounds - 2 and report is None:
            messages.append(
                {
                    "role": "user",
                    "content": "[SYSTEM] You have 1 tool round remaining. You MUST call submit_report on your next response. Summarize your findings and submit now.",
                }
            )

        # Scout is background work for the model: it takes the background
        # reasoning effort. At the default effort a reasoning model thought for
        # 4-8K tokens before a report of under 1K.
        # no_backup: a provider error or timeout on the scout's model is
        # never retried on the Backup model by the router.
        with reasoning_mod.background_work(), no_backup():
            response = await client.chat(
                messages=messages,
                model=model,
                max_tokens=4096,
                tools=tools,
                tool_choice=_SUBMIT_TOOL_CHOICE if tools is _SCOUT_SUBMIT_ONLY else None,
                session_id=session_id,
                session_created_at=session_created_at,
                session_priority=session_priority,
            )
        last_response = response

        # Accumulate token usage
        total_usage.prompt_tokens += response.usage.prompt_tokens
        total_usage.completion_tokens += response.usage.completion_tokens
        total_usage.total_tokens += response.usage.total_tokens

        # No tool calls — LLM is done (or forced text on last round).
        # Special case: if we JUST sent a revision request, the model
        # sometimes responds with prose ("I'll fix the model ID...") instead
        # of calling submit_report again. That is a recoverable model
        # confusion — append a stricter format reminder and retry the round
        # rather than restarting the entire scout from scratch (the previous
        # behavior, which burned a whole fresh attempt — up to settings.
        # scout_timeout of wall clock — per occurrence on real runs).
        if not response.tool_calls:
            just_sent_revision = (
                revisions_used > 0
                and messages
                and messages[-1].get("role") == "tool"
                and "[SCOUT SELF-CHECK — REVISION REQUESTED]" in (messages[-1].get("content") or "")
            )
            if just_sent_revision and response.content and not is_last_round:
                # Record what the model said so we can show the loop is
                # converging (or not), then ask once more in stricter form.
                logger.info(
                    "Scout returned prose after revision request; nudging "
                    "with stricter format reminder. Prose excerpt: %r",
                    response.content[:200],
                )
                messages.append({"role": "assistant", "content": response.content})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[FORMAT ERROR] Your last response was prose. "
                            "You must call the submit_report tool — explanations "
                            "in plain text cannot be parsed. Apply your fix and "
                            "call submit_report now."
                        ),
                    }
                )
                continue  # next loop iteration will re-prompt
            if response.content:
                # Try to parse as JSON report (graceful fallback)
                report = _parse_scout_response(response.content)
            break

        # On last round, native tool-calling models (e.g. Qwen3) may still
        # emit tool_calls even with tools=None. Only honor submit_report;
        # for anything else, fall through to text parsing.
        if is_last_round:
            for tc in response.tool_calls:
                if tc.name == "submit_report":
                    try:
                        args = json.loads(tc.arguments) if tc.arguments else {}
                    except json.JSONDecodeError:
                        args = {}
                    _step("done", "Scout submitting report (last round)")
                    report = _extract_report(args)
                    break
            if report is None and response.content:
                logger.info("Scout emitted tool_calls on last round without submit_report, trying text parse")
                report = _parse_scout_response(response.content)
            break

        # Process tool calls
        # Build assistant message with tool_calls for conversation history
        assistant_msg: dict = {"role": "assistant", "content": response.content or ""}
        assistant_msg["tool_calls"] = [
            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
            for tc in response.tool_calls
        ]
        messages.append(assistant_msg)

        for tc in response.tool_calls:
            try:
                args = json.loads(tc.arguments) if tc.arguments else {}
            except json.JSONDecodeError:
                args = {}

            if tc.name == "submit_report":
                # Candidate report — run Phase 2a self-validation before accepting.
                candidate = _extract_report(args)
                issues = _self_check_report(candidate)

                # No issues → accept and stop.
                if not issues:
                    _step("done", "Scout submitting report")
                    candidate.viability = "verified"
                    report = candidate
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": "Report submitted."})
                    break

                # Issues found. Only spend a round on the ones the scout alone
                # can fix — `_validate_report` strips hallucinated tools, skills
                # and models regardless, so revising for those trades a usable
                # report for a round the scout may not survive. In the logged
                # failures every revision was triggered by a name the sanitizer
                # would have dropped, and none ever produced a second submit.
                blocking = _unfixable_issues(candidate)
                rounds_remaining = max_rounds - round_num - 1
                if blocking and revisions_used < _MAX_REVISIONS and rounds_remaining >= 1:
                    _step("revising", f"Scout self-check flagged {len(blocking)} blocking issue(s)")
                    revisions_used += 1
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": _format_revision_request(blocking)}
                    )
                    logger.info("Scout revision requested: %s", blocking)
                    # Don't break the outer loop — let the next round execute.
                else:
                    _step("done", "Scout submitting report (unverified)")
                    candidate.viability = "unverified"
                    candidate.viability_notes = issues
                    report = candidate
                    logger.warning(
                        "Scout report accepted with unresolved issues: %s",
                        issues,
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": "Report submitted (with notes)."}
                    )
                    break
            else:
                # Execute read-only tool
                _step("tool", f"{tc.name}")
                # Off-loop: search_memory runs an embedding HTTP call plus a
                # full vector load; inline it froze every session's SSE for
                # the embed timeout on each scout tool round.
                result = await asyncio.to_thread(_exec_scout_tool, tc.name, args, brief)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                logger.debug("Scout tool %s returned %d chars", tc.name, len(result))

        if report is not None:
            break

    # The model answered, and the answer was not a report: it called a tool
    # that scout does not offer (bash), or it wrote prose about what it would
    # do. Tell it what went wrong and ask once more. A blind retry of the whole
    # scout repeats the same mistake about as often, and after two of those
    # the request goes to the backup model.
    if last_response is not None and (report is None or _is_degenerate_report(report)):
        corrected, usage = await _correct_missed_submit(
            client, model, messages, last_response, session_id, session_created_at, session_priority
        )
        rounds_used += 1
        total_usage.prompt_tokens += usage.prompt_tokens
        total_usage.completion_tokens += usage.completion_tokens
        total_usage.total_tokens += usage.total_tokens
        if corrected is not None and not _is_degenerate_report(corrected):
            logger.info("Scout submitted its report after one correction")
            report = corrected

    # If no report was produced — or the model produced a structurally empty
    # one — degrade to the deterministic fallback rather than an empty stub.
    # An empty stub is worse than no scout at all: it strips identity, rules,
    # instructions and memory from the system prompt, and narrows the tool
    # list to CORE_MINIMUM, which silently removes every extension tool the
    # agent needs (browse_web, search_web, orchestration, ...). The agent then
    # reinvents capabilities it already has. The deterministic fallback keeps
    # that context, so a degraded scout turn stays workable.
    if report is None:
        logger.warning("Scout did not submit report after %d rounds, using deterministic fallback", max_rounds)
        report = await asyncio.to_thread(_build_fallback_report, message, brief)
    elif _is_degenerate_report(report):
        logger.warning("Scout returned an empty report — replacing with deterministic fallback")
        report = await asyncio.to_thread(_build_fallback_report, message, brief)

    # Best-effort validation for reports that skipped the in-loop path
    # (last-round native tool-call, text fallback, or fabricated empty report).
    if report.viability == "pending":
        issues = _self_check_report(report)
        if issues:
            report.viability = "unverified"
            report.viability_notes = issues
            logger.info("Scout post-loop report marked unverified: %s", issues)
        else:
            report.viability = "verified"

    report.scout_model = model
    report.scout_tokens = total_usage
    report.scout_rounds = rounds_used
    return report


async def _correct_missed_submit(
    client,
    model: str,
    messages: list[dict],
    response,
    session_id: str,
    session_created_at: float,
    session_priority: int,
) -> tuple[ScoutReport | None, TokenUsage]:
    """Ask once more for submit_report after a reply that was not a report.

    The reply is put back in the conversation with the reason it could not be
    used, so the model corrects that reply and does not start again.
    Returns (report or None, token usage of the call).
    """
    follow_up = list(messages)
    calls = list(response.tool_calls or [])
    if calls:
        follow_up.append(
            {
                "role": "assistant",
                "content": response.content or "",
                "tool_calls": [
                    {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments}}
                    for tc in calls
                ],
            }
        )
        for tc in calls:
            follow_up.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": (
                        f"Error: the tool '{tc.name}' does not exist here. You are the scout: you plan, "
                        "you do not do the task. The only tool is submit_report. Call submit_report now "
                        "with your plan for the agent."
                    ),
                }
            )
    else:
        follow_up.append({"role": "assistant", "content": response.content or ""})
        follow_up.append(
            {
                "role": "user",
                "content": (
                    "[FORMAT ERROR] Your last response was prose, and prose cannot be used. "
                    "Call the submit_report tool now and put your findings in its fields."
                ),
            }
        )
    try:
        with reasoning_mod.background_work(), no_backup():
            retry = await client.chat(
                messages=follow_up,
                model=model,
                max_tokens=4096,
                tools=_SCOUT_SUBMIT_ONLY,
                tool_choice=_SUBMIT_TOOL_CHOICE,
                session_id=session_id,
                session_created_at=session_created_at,
                session_priority=session_priority,
            )
    except Exception as e:  # noqa: BLE001 — the caller falls back as before
        logger.warning("Scout correction call failed: %r", e)
        return None, TokenUsage()
    for tc in retry.tool_calls or []:
        if tc.name == "submit_report":
            try:
                args = json.loads(tc.arguments) if tc.arguments else {}
            except json.JSONDecodeError:
                args = {}
            return _extract_report(args), retry.usage
    if retry.content:
        return _parse_scout_response(retry.content), retry.usage
    return None, retry.usage


def _parse_scout_response(text: str) -> ScoutReport:
    """Parse JSON response from scout LLM.

    Handles: raw JSON, markdown-fenced JSON, JSON embedded in thinking/reasoning text,
    malformed JSON with trailing commas, and partial JSON.
    """
    if not text or not text.strip():
        logger.warning("Scout returned empty response")
        return ScoutReport()

    text = text.strip()

    # Strip markdown fences
    if "```" in text:
        # Extract content between first and last fence
        parts = text.split("```")
        for part in parts:
            part = part.strip()
            if part.startswith("json"):
                part = part[4:].strip()
            if part.startswith("{"):
                text = part
                break

    # Try direct parse
    data = _try_parse_json(text)

    # Try extracting JSON object from mixed content (thinking + JSON)
    if data is None:
        # Find the outermost { ... } block
        brace_start = text.find("{")
        if brace_start >= 0:
            # Find matching closing brace
            depth = 0
            brace_end = -1
            for i in range(brace_start, len(text)):
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        brace_end = i + 1
                        break
            if brace_end > brace_start:
                data = _try_parse_json(text[brace_start:brace_end])

    if data is None:
        logger.warning("Scout response not valid JSON (possible truncation): %s", text[:300])
        report = ScoutReport()
        report.from_fallback = True
        return report

    raw_task_type = str(data.get("task_type", "")).strip().lower()
    if raw_task_type not in TASK_TYPES:
        raw_task_type = ""

    # identity/rules/instructions ignored — see _extract_report for rationale.
    return ScoutReport(
        memory_context=str(data.get("memory_context", "")),
        cross_session_context=str(data.get("cross_session_context", "")),
        recommended_tools=data.get("recommended_tools", []) if isinstance(data.get("recommended_tools"), list) else [],
        tool_rationale=str(data.get("tool_rationale", "")),
        recommended_skills=(
            data.get("recommended_skills", []) if isinstance(data.get("recommended_skills"), list) else []
        ),
        skill_rationale=str(data.get("skill_rationale", "")),
        recommended_model=str(data.get("recommended_model", "")),
        model_rationale=str(data.get("model_rationale", "")),
        model_reason=_model_reason(data.get("model_reason")),
        session_state=str(data.get("session_state", "")),
        approach_guidance=str(data.get("approach_guidance", "")),
        task_type=raw_task_type,
    )


def _try_parse_json(text: str) -> dict | None:
    """Try parsing JSON with tolerance for common LLM errors."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Fix trailing commas (common LLM error)
    cleaned = re.sub(r",\s*([\]}])", r"\1", text)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Fix unquoted keys
    cleaned2 = re.sub(r"(\w+)\s*:", r'"\1":', text)
    try:
        return json.loads(cleaned2)
    except json.JSONDecodeError:
        pass

    return None


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


_EXTRA_TOOLS_MAX = 5


# Keyword skill pointer (P10). When the scout names no skill, the user's
# brief is matched against the skill index and a clear winner is NAMED in
# the briefing — never auto-loaded. Scores use SkillIndex.search's weights:
# name word 3, tag 2, description word 1. A threshold of 5 needs more than
# one tag hit plus a stray description word (e.g. a name hit and a tag hit,
# or one tag hit and three description words); the margin of 2 (one tag
# hit) keeps a close call between two skills silent.
_KEYWORD_SKILL_MIN_SCORE = 5.0
_KEYWORD_SKILL_MIN_MARGIN = 2.0
_KEYWORD_SKILL_QUERY_CHARS = 2000  # a big paste would match every description
_KEYWORD_SKILL_CANDIDATES = 5
# Filler words the index tokenizer keeps (it drops only words under 3
# letters). They match almost any description and would make a long brief
# score on every skill.
_KEYWORD_STOPWORDS = frozenset(
    "the and for with that this from into onto your you are was were will would can could should "
    "have has had not but all any some each its their there then than them they what when where "
    "which who why how out our use using used make made want need please also just like about "
    "over more most very one two get got let lets".split()
)


def _keyword_skill_score(query_tokens: set[str], summary) -> float:
    from core.skills.registry import _tokenize

    name_tokens = _tokenize(summary.name.replace("-", " "))
    tag_tokens = {str(t).lower() for t in (summary.tags or [])}
    desc_tokens = _tokenize(summary.description or "")
    return (
        len(query_tokens & name_tokens) * 3.0
        + len(query_tokens & tag_tokens) * 2.0
        + len(query_tokens & desc_tokens) * 1.0
    )


def _keyword_skill_pointer(skill_reg, message: str) -> tuple[str, float]:
    """Top enabled skill for the brief by keyword match, or ("", 0.0).

    Candidates come from the index search (disabled skills excluded); each is
    re-scored with filler words removed so the threshold means content words.
    """
    text = (message or "")[:_KEYWORD_SKILL_QUERY_CHARS]
    if not text.strip():
        return "", 0.0
    from core.skills.registry import _expand_synonyms, _tokenize

    words = _tokenize(text) - _KEYWORD_STOPWORDS
    if not words:
        return "", 0.0
    query_tokens = _expand_synonyms(words)
    candidates = skill_reg.discover(" ".join(sorted(words)), limit=_KEYWORD_SKILL_CANDIDATES)
    scored = sorted(
        ((s.name, _keyword_skill_score(query_tokens, s)) for s in candidates if not skill_reg.is_disabled(s.name)),
        key=lambda x: -x[1],
    )
    if not scored:
        return "", 0.0
    top_name, top_score = scored[0]
    runner_up = scored[1][1] if len(scored) > 1 else 0.0
    if top_score < _KEYWORD_SKILL_MIN_SCORE or top_score - runner_up < _KEYWORD_SKILL_MIN_MARGIN:
        return "", top_score
    if not skill_reg.is_valid(top_name):
        return "", top_score
    return top_name, top_score


def _validate_report(report: ScoutReport, session_id: str = "", message: str = "") -> ScoutReport:
    """Validate and sanitize scout report.

    Strips tool/skill names that are unknown (hallucinations) AND that are
    disabled (user toggled them off). The two cases are logged separately so
    the operational distinction stays visible in the logs.
    """
    from core.tools.registry import get_registry

    registry = get_registry()

    # Strip tools that don't exist (hallucinations) or are disabled
    existing_tools = [t for t in report.recommended_tools if registry.exists(t)]
    hallucinated_tools = set(report.recommended_tools) - set(existing_tools)
    if hallucinated_tools:
        logger.warning("Scout hallucinated tools: %s", hallucinated_tools)
    valid_tools = [t for t in existing_tools if not registry.is_disabled(t)]
    disabled_tools = set(existing_tools) - set(valid_tools)
    if disabled_tools:
        logger.warning("Scout recommended disabled tools (stripped): %s", disabled_tools)

    # Run-once mode: the tool list is fixed, so the picks that matter are the
    # ones outside it. The briefing names them; the agent reaches them through
    # use_tool. Without this the whole field was unread telemetry.
    if settings.scout_first_turn_only:
        from core.tools.native import NATIVE_TOOLS

        report.extra_tools = sorted({t for t in valid_tools if t not in NATIVE_TOOLS})[:_EXTRA_TOOLS_MAX]

    # Ensure core minimum always present
    tool_set = set(valid_tools) | CORE_MINIMUM
    report.recommended_tools = sorted(tool_set)

    # Validate recommended skills — same two-case strip + log
    try:
        from core.skills.registry import get_skill_registry

        skill_reg = get_skill_registry()
        existing_skills = [s for s in report.recommended_skills if skill_reg.exists(s)]
        hallucinated_skills = set(report.recommended_skills) - set(existing_skills)
        if hallucinated_skills:
            logger.warning("Scout hallucinated skills: %s", hallucinated_skills)
        valid_skills = [s for s in existing_skills if not skill_reg.is_disabled(s)]
        disabled_skills = set(existing_skills) - set(valid_skills)
        if disabled_skills:
            logger.warning("Scout recommended disabled skills (stripped): %s", disabled_skills)
        report.recommended_skills = valid_skills

        # Hybrid injection: auto-load L2 for top-1 skill that passed pre-flight validation
        if valid_skills:
            top_skill = valid_skills[0]
            if not skill_reg.is_valid(top_skill):
                logger.warning(
                    "Skipping auto-injection of skill '%s' — failed pre-flight validation "
                    "(missing/empty/broken scripts). Agent can still load it manually.",
                    top_skill,
                )
                # Pre-flight failed — clear any stale injection from prior state
                # so a previously-set name/body doesn't leak through.
                report.injected_skill_name = ""
                report.injected_skill = ""
            else:
                report.injected_skill_name = top_skill
                instructions = skill_reg.load_instructions(top_skill)
                if instructions and settings.scout_first_turn_only:
                    # Run-once mode names the skill and lets the agent load it.
                    # An injected body lives only in this turn's briefing and is
                    # gone on the next turn; a load_skill result is a history row
                    # every later turn keeps, inside the cached prefix. A body cut
                    # at the cap also made the agent load it anyway (7fdaf04b6918).
                    report.injected_skill = ""
                    logger.info("Scout recommends skill '%s' (load_skill pointer)", top_skill)
                elif instructions:
                    if len(instructions) > SKILL_INJECT_MAX_CHARS:
                        # The cut is silent to the agent otherwise: it reads a
                        # procedure that stops mid-step and follows it as if
                        # complete. Name the escape hatch at the cut point.
                        report.injected_skill = (
                            instructions[:SKILL_INJECT_MAX_CHARS]
                            + f"\n[skill truncated — call load_skill('{top_skill}') for the full procedure]"
                        )
                    else:
                        report.injected_skill = instructions
                    logger.info("Auto-injected skill '%s' (%d chars)", top_skill, len(report.injected_skill))
                else:
                    logger.warning(
                        "Failed to load L2 instructions for skill '%s' — will recommend by name only", top_skill
                    )
                    report.injected_skill_name = ""  # Clear — can't inject what we can't load
                    report.injected_skill = ""
        else:
            # No valid skills survived stripping (all hallucinated, all disabled,
            # or none were ever recommended). Clear any pre-set auto-injection
            # so a stale name/body from prior state doesn't leak into the
            # agent's system prompt.
            report.injected_skill_name = ""
            report.injected_skill = ""

        # No skill from the scout: name a clear keyword match as a pointer.
        # Not added to recommended_skills — the first entry there is
        # auto-loaded, and a keyword hit is a hint, not a plan.
        report.suggested_skill = ""
        report.suggested_skill_source = ""
        if not valid_skills and isinstance(message, str):
            pointer, score = _keyword_skill_pointer(skill_reg, message)
            if pointer:
                report.suggested_skill = pointer
                report.suggested_skill_source = "keyword"
                # skill_rationale rides on the scout.done event; the tag
                # keeps a harness hint apart from a scout pick there.
                tag = f"[source=keyword] {pointer} matched the brief (score {score:g})"
                prior = (report.skill_rationale or "").strip()
                report.skill_rationale = f"{prior} {tag}" if prior else tag
                logger.info("Scout named no skill; keyword pointer '%s' (score %g)", pointer, score)
    except Exception as e:
        logger.debug("Scout skill validation failed: %s", e)

    # Validate recommended model against known models
    if report.recommended_model:
        if _known_model_ids and report.recommended_model not in _known_model_ids:
            logger.warning("Scout recommended unknown model: %s", report.recommended_model)
            report.recommended_model = ""
            report.model_rationale = ""
    if report.recommended_model:
        # The same check spawn_worker applies: a paid model needs a reason
        # the facts back. Scout's pick is advice either way; a failed check
        # drops it, a passing one keeps it and names a cheaper capable model.
        try:
            from core.llm.routing_policy import check_worker_model

            ok, note = check_worker_model(
                report.recommended_model,
                report.model_reason,
                session_id,
                message if isinstance(message, str) else "",
                user_text=message if isinstance(message, str) else None,
            )
        except Exception as e:
            logger.debug("Scout model policy check failed: %s", e)
            ok, note = True, ""
        if not ok:
            logger.info(
                "Scout model recommendation dropped (%s, reason=%r): %s",
                report.recommended_model,
                report.model_reason,
                note.splitlines()[0] if note else "",
            )
            report.recommended_model = ""
            report.model_rationale = ""
            report.model_reason = ""
        elif note:
            report.model_rationale = f"{report.model_rationale.rstrip('. ')}; {note}".lstrip("; ")

    # Truncate oversized fields
    report.identity = report.identity[:1500]
    report.rules = report.rules[:1500]
    report.instructions = report.instructions[:1500]
    report.memory_context = report.memory_context[:2500]
    report.cross_session_context = report.cross_session_context[:2500]
    report.session_state = report.session_state[:1000]
    report.approach_guidance = report.approach_guidance[:2000]
    report.model_rationale = report.model_rationale[:500]

    allowlist, session_type = _session_tool_scope(session_id)
    return _clamp_to_allowlist(report, allowlist, session_type)


def _session_tool_scope(session_id: str) -> tuple[list, str]:
    """(tool_allowlist, session_type) of a live session, read the way the
    brief reads it. Empty allowlist = no limit."""
    if not session_id:
        return [], ""
    try:
        from sessions.manager import get_manager

        live = get_manager().get(session_id)
        if live is not None:
            return sorted(getattr(live, "tool_allowlist", None) or []), getattr(live, "session_type", "") or ""
    except Exception as e:
        logger.debug("Scout allowlist lookup failed for %s: %s", session_id, e)
    try:
        return [], (db.get_session(session_id) or {}).get("session_type", "") or ""
    except Exception:
        return [], ""


def _clamp_to_allowlist(report: ScoutReport, allowlist, session_type: str = "") -> ScoutReport:
    """Keep the briefing inside the tools this session may call.

    A worker kind or a scheduled job's charter limits the session's tools,
    and the agent's schema already enforces it; the briefing did not, so an
    explore worker was told to use bash and the web tools it cannot call.
    """
    allowed = set(allowlist or [])
    if session_type == "worker" or allowed:
        # A keyword hit is a hint for open-ended sessions, not for a worker
        # with a fixed brief.
        if report.suggested_skill_source == "keyword":
            report.suggested_skill = ""
            report.suggested_skill_source = ""
            report.skill_rationale = re.sub(r"\s*\[source=keyword\][^\n]*", "", report.skill_rationale or "").strip()
    if not allowed:
        return report
    dropped = sorted((set(report.recommended_tools) | set(report.extra_tools)) - allowed)
    report.recommended_tools = sorted(t for t in report.recommended_tools if t in allowed)
    report.extra_tools = [t for t in report.extra_tools if t in allowed] if "use_tool" in allowed else []
    if "load_skill" not in allowed:
        if report.recommended_skills or report.injected_skill_name or report.suggested_skill:
            dropped.append("skills")
        report.recommended_skills = []
        report.injected_skill = ""
        report.injected_skill_name = ""
        report.suggested_skill = ""
        report.suggested_skill_source = ""
    clause = "limited to this worker kind's tools"
    if clause not in (report.tool_rationale or ""):
        report.tool_rationale = f"{(report.tool_rationale or '').rstrip('. ')}; {clause}".lstrip("; ")
    if dropped:
        logger.info("Scout briefing limited to the session's allowlist; dropped: %s", ", ".join(dropped))
    return report


# ---------------------------------------------------------------------------
# Fallback (deterministic, no LLM)
# ---------------------------------------------------------------------------


# Bounds for the no-LLM report: it rides on every later turn of a session.
_NO_LLM_QUERY_CHARS = 600
# The documented weak floor (core/memory/search.py: < 1.0 is noise). 39% of
# live quick-plan injections scored under it and none was used.
QUICK_MEMORY_FLOOR = 1.0
# Whole entries only, at most this many; no mid-entry cut.
QUICK_MEMORY_MAX_ENTRIES = 2
# Search depth before the floor and same-session filters thin the list.
_QUICK_MEMORY_SEARCH = 8

# User-role rows the harness writes. They continue work already planned;
# a memory search on their text finds noise.
_HARNESS_MESSAGE_PREFIXES = (
    "[Worker ",
    "[Watched workers have completed",
    "[goal continuation ",
    "[recovered continuation]",
    "[REFLECT",
    "[view_image]",
    "[User answered",
    "[Context was reset",
    "[background note]",
)
# A message that is nothing but acknowledgement words. "yes" once pulled a
# security entry at score 11.4.
_BARE_ACK_RE = re.compile(
    r"^(?:(?:yes|yeah|yep|yup|no|nope|ok(?:ay)?|k|sure|thanks?|thank you|thx|ty|got it|sounds good|"
    r"go ahead|continue|proceed|do it|please do|please|nice|great|cool|perfect|awesome|good|fine|"
    r"alright|right|correct|exactly|agreed|done|lol|haha|hi|hello|hey)[\s,.!?]*)+$",
    re.IGNORECASE,
)
_OWN_SAVE_RE = re.compile(r"\b(?:SAVED|UPDATED) file=(\S+) epoch=(\d+)")


def skip_quick_recall(message: str, gate_decided: bool = False) -> bool:
    """No memory recall and no lessons for this message: the harness wrote
    it, or it is a bare acknowledgement. The bare-ack rule is the Phase 0
    fallback: when the live gate judged the message, its decision stands."""
    text = (message or "").strip()
    if not text:
        return True
    if text.startswith(_HARNESS_MESSAGE_PREFIXES):
        return True
    return not gate_decided and bool(_BARE_ACK_RE.match(text))


def _ledger_carries_verdict(brief: SessionBrief) -> bool:
    """Whether the turn ledger renders for this session (it carries the
    previous turn's non-pass verdict and strategy)."""
    from core.context.compiler import _LEDGER_SESSION_TYPES

    return bool(settings.turn_ledger_enabled) and (brief.session_type or "normal") in _LEDGER_SESSION_TYPES


def _session_written_keys(session_id: str) -> set[str]:
    """file@epoch of entries this session saved with remember/update_memory."""
    if not session_id:
        return set()
    try:
        if not db.get_snooze_state(f"manual_save:{session_id}"):
            return set()
        return {
            f"{f}@{e}"
            for text in db.session_tool_texts_like(session_id, "% file=% epoch=%")
            for f, e in _OWN_SAVE_RE.findall(text)
        }
    except Exception as e:
        logger.debug("own-save scan failed for %s: %s", session_id, e)
        return set()


# The gate said "none": still show one entry this strong (owner, 2026-12-08).
GATE_NONE_STRONG_SCORE = 3.0


def quick_recall(
    message: str,
    session_id: str = "",
    query: str = "",
    *,
    floor: float = QUICK_MEMORY_FLOOR,
    max_entries: int = QUICK_MEMORY_MAX_ENTRIES,
    gate_decided: bool = False,
) -> tuple[str, list[dict]]:
    """The quick plan's memory block and its delivery rows.

    Hits under the floor are dropped. Entries this session wrote (distill
    provenance, or a remember() it made) are skipped: the history has them.
    An entry an earlier briefing in this session already showed comes back
    as a one-line reference. Whole entries, at most two. The search does not
    count as a memory hit and is scoped to the session's space.

    query: the memory gate's search query; the raw message when empty.
    gate_decided: the live gate judged this message (bare acks included).
    """
    if skip_quick_recall(message, gate_decided=gate_decided):
        return "", []
    try:
        from core.memory.store import get_memory_store

        store = get_memory_store()
        if not store:
            return "", []
        space = None
        if session_id:
            try:
                from core.spaces import space_slug_for_session

                space = space_slug_for_session(session_id)
            except Exception:
                space = None
        results = store.search(
            (query or message)[:_NO_LLM_QUERY_CHARS], limit=_QUICK_MEMORY_SEARCH, _track_hits=False, space_slug=space
        )
    except Exception as e:
        logger.debug("quick recall failed for %s: %s", session_id, e)
        return "", []

    own = _session_written_keys(session_id)
    already = db.scout_delivered_keys(session_id) if session_id else set()
    provenance = f"[Provenance: session {session_id}," if session_id else None
    fresh, refs, seen = [], [], set()
    for r in results:
        if r.score < floor:
            continue
        key = f"{r.entry.file_name}@{r.entry.epoch}"
        if key in seen:
            continue
        seen.add(key)
        if key in own or (provenance and provenance in (r.entry.content or "")):
            continue
        if key in already:
            refs.append(key)
        elif len(fresh) < max_entries:
            fresh.append((key, r))

    from core.memory.dedup import _format_footer

    parts = [f"[{r.entry.file_name} score={r.score:.1f}] {r.entry.content}" for _, r in fresh]
    footer = _format_footer(refs)
    if footer:
        parts.append(footer)
    rows = [
        {"entry_key": key, "score": float(r.score), "channel": "memory", "content": r.entry.content} for key, r in fresh
    ] + [{"entry_key": key, "score": None, "channel": "memory_ref", "content": ""} for key in refs]
    return "\n\n".join(parts), rows


# Phase 3 (2026-12-08). Worker kinds whose task is narrow and whose tools
# are fixed by the kind (core/extensions/orchestration/kinds.py): the parent
# wrote the task text a moment ago, so the LLM scout only restated it. They
# get the model-free report (floor, pitfalls, kind limits). Open-ended kinds
# (research, code) and untyped workers keep the full scout. RLM sessions do
# not scout and are untouched. Behind scout_workers_quick_plan (default off).
#   explore   - read-only survey with file:line citations
#   transform - deterministic file transforms, no network
#   debug     - reproduce one named failure and state its root cause
NARROW_WORKER_KINDS = frozenset({"explore", "transform", "debug"})


def is_narrow_worker(session_id: str) -> bool:
    try:
        row = db.get_session(session_id) or {}
    except Exception:
        return False
    return row.get("session_type") == "worker" and (row.get("worker_kind") or "") in NARROW_WORKER_KINDS


async def _quick_plan(
    session_id: str, message: str, brief: SessionBrief, *, is_retry: bool = False, gate_ctx: dict | None = None
) -> ScoutReport:
    """The run-once later-turn report, with the live memory gate in front.

    The gate runs first (5.0 s deadline) when the mode is live and the turn
    is eligible. plan -> the mini-scout gets up to 4 s; when late, the turn
    starts with the gate-query recall and the plan follows as a harness note
    at the next round boundary (core/scout/plan.py)."""
    decision = await _live_gate(session_id, message, brief, is_retry=is_retry, gate_ctx=gate_ctx)
    report = await asyncio.to_thread(
        _build_fallback_report, message, brief, reason="no_llm", session_id=session_id, gate=decision
    )
    if decision and decision.get("path") == "plan":
        await _attach_plan(session_id, message, decision, report, (gate_ctx or {}).get("turn_user_msg_id"))
    return report


async def _live_gate(
    session_id: str, message: str, brief: SessionBrief, *, is_retry: bool, gate_ctx: dict | None
) -> dict | None:
    """The live gate's decision for an eligible typed turn, or None."""
    decision = None
    if gate_ctx is not None:
        try:
            from core.scout import gate as gate_mod

            if gate_mod.gate_mode() == "live" and gate_mod.gate_eligible(
                message,
                fallback_reason="no_llm",
                goal_continuation=bool(gate_ctx.get("goal_continuation")),
                is_retry=is_retry,
                session_type=getattr(brief, "session_type", "") or "normal",
                incognito=bool(gate_ctx.get("incognito")),
            ):
                decision = await gate_mod.run_gate_live(session_id, message, gate_ctx.get("turn_user_msg_id"))
                decision["run_mode"] = "live"
        except Exception as e:
            logger.debug("live gate failed for %s: %s", session_id, e)
            decision = None
    return decision


async def _attach_plan(
    session_id: str, message: str, decision: dict, report: ScoutReport, turn_user_msg_id: int | None
) -> None:
    from core.scout import plan as plan_mod

    task = asyncio.create_task(plan_mod.build_plan(session_id, message, decision.get("query", "")))
    done, _ = await asyncio.wait({task}, timeout=plan_mod.PLAN_BLOCK_S)
    if task not in done:
        plan_mod.park_late_plan(session_id, task, turn_user_msg_id)
        report.gate["plan"] = "late"
        return
    result = task.result() if not task.cancelled() else {}
    report.gate["plan"] = result.get("status", "error")
    if result.get("status") != "ok":
        return
    report.scout_plan = result["text"]
    report.delivered = list(report.delivered or []) + list(result.get("delivered") or [])
    if result.get("skill") and not report.suggested_skill:
        report.suggested_skill = result["skill"]
        report.suggested_skill_source = "keyword"
    tools = [t for t in result.get("extra_tools") or [] if t not in report.extra_tools]
    if tools:
        report.extra_tools = list(report.extra_tools) + tools
    # The plan covers what the raw entries said; keep only one of them.
    if report.memory_context:
        report.memory_context = ""
        report.delivered = [d for d in report.delivered if d.get("channel") not in ("memory", "memory_ref")]
    report.gate["entries"] = len(result.get("delivered") or [])


def _build_fallback_report(
    message: str, brief: SessionBrief, *, reason: str = "degraded", session_id: str = "", gate: dict | None = None
) -> ScoutReport:
    """Deterministic fallback when scout LLM fails or is bypassed.

    reason: "bypass" when scout was skipped on purpose (cheap turn), "no_llm"
    for a turn that is planned without the scout LLM by design, "degraded" when
    it ran and produced nothing usable, "narrow_worker" for a worker of a
    narrow kind (planned without the scout LLM, like "no_llm"). Only
    "degraded" warns the agent that its tool list is an uncurated default.

    gate: the live memory gate's decision (run_mode live, path none|recall|
    plan|phase0). none -> no memory block; recall/plan -> recall with the
    gate's query; phase0 or absent -> recall with the raw message.

    Skills are intentionally excluded — skill discovery requires NLP matching
    which is too expensive for a synchronous fallback. The agent can still
    call discover_skills() / load_skill() mid-loop since they're in CORE_MINIMUM.

    SOUL.md/RULES.md/SESSIONS.md are intentionally NOT loaded here: the
    context compiler's fixed-prefix directives block delivers them whole on
    every turn, fallback or not — this report carries only what scout would
    have curated.
    """
    # Basic memory recall. A quick plan (no_llm) uses its own path: floor,
    # whole entries, nothing this session wrote, repeats as a reference.
    memory_context = ""
    delivered: list[dict] = []
    quick = reason in ("no_llm", "narrow_worker")
    path = (gate or {}).get("path") or ""
    if quick and path == "none":
        # The gate judged this turn needs no memory: only one very strong
        # hit may still show, and no reference footer.
        memory_context, delivered = quick_recall(
            message, session_id, floor=GATE_NONE_STRONG_SCORE, max_entries=1, gate_decided=True
        )
        memory_context = memory_context if any(d["channel"] == "memory" for d in delivered) else ""
        delivered = [d for d in delivered if d["channel"] == "memory"]
    elif quick:
        query = (gate or {}).get("query", "") if path in ("recall", "plan") else ""
        memory_context, delivered = quick_recall(
            message, session_id, query=query, gate_decided=path in ("recall", "plan")
        )
    else:
        try:
            from core.memory.store import get_memory_store

            store = get_memory_store()
            if store:
                memory_context = store.recall(message, top=3, min_score=QUICK_MEMORY_FLOOR) or ""
        except Exception:
            pass

    # Default tools: core + recently used
    from core.tools.registry import get_registry

    registry = get_registry()
    tool_names = set(CORE_MINIMUM)
    # Recently-used names come from message history and can outlive the tool
    # (extension unloaded, tool renamed) — filter, or the self-check flags them
    # as hallucinations and the agent gets a spurious "unverified plan" notice.
    tool_names.update(t for t in brief.tools_used_recently if registry.exists(t) and not registry.is_disabled(t))
    # Add common tools. The web trio matters most here: CORE_MINIMUM is
    # builtins only, so without them a fallback turn has no way to reach a
    # page — and the agent tends to reinvent one (pip install playwright,
    # bootstrap a browser, crash) instead of using the browser Pernix ships.
    for name in [
        "remember",
        "recall",
        "glob",
        "grep",
        "ask_user",
        "call_model",
        "search_web",
        "http_get",
        "browse_web",
    ]:
        if registry.exists(name) and not registry.is_disabled(name):
            tool_names.add(name)

    approach = (
        "Scout unavailable — proceed conservatively. Use lookup before assuming "
        "tool surface. Verify file paths with glob/grep before file_write. Aim "
        "to write any deliverable early."
    )
    if quick:
        # Only the LLM scout read the prior grade. A turn without it must not
        # lose the grader's strategy (session 3dc5a307d751). Where the turn
        # ledger renders, it already carries that verdict and strategy, so
        # the [APPROACH] copy is dropped; workers have no ledger and keep it.
        approach = "" if _ledger_carries_verdict(brief) else _prior_turn_verdict_block(session_id)

    report = ScoutReport(
        memory_context=memory_context,
        recommended_tools=sorted(tool_names),
        tool_rationale="Fallback: core tools + recently used (scout unavailable)",
        # No session_state: the brief is written for the scout, and its "last
        # three messages" and context figure repeat (or misstate) what the
        # agent already sees in its history and resource tail.
        approach_guidance=approach,
        from_fallback=True,
        fallback_reason=reason,
    )
    if quick:
        # By design, not an outage: the session's one LLM scout already ran.
        # "pending" read as "never validated" in post-mortems and metrics.
        # No tool list: in run-once mode the session's tools are fixed, so a
        # list here was never what the agent got (core/agent.py frozen_surface).
        report.recommended_tools = []
        report.tool_rationale = ""
        report.viability = "inherited"
        report.delivered = delivered
        if gate:
            report.gate = dict(gate, entries=sum(1 for d in delivered if d.get("channel") == "memory"))
    return _clamp_to_allowlist(report, brief.tool_allowlist, brief.session_type)


# Checkpoint-file surfacing (module level so the glob contract is testable).
# Bless the convention the agents invented (ARC-3 campaign): *_STATUS.md /
# *_NOTES.md / *_NEXT.md checkpoint files let a successor session resume
# without re-deriving hard-won state — but successors never FOUND them (field
# case 8d411d30d12d lost a whole retry re-discovering a written-down fact).
# The ARC-2 campaign then dropped the prefix and wrote plain arc2/STATUS.md,
# which the original *_STATUS.md-only glob silently missed — the "fresh
# context" session got zero workspace-state blocks with the checkpoint
# sitting right there. Both spellings are the convention now. Bounded: one
# two-level glob, newest 5, names+age only.
_WORKSPACE_STATE_PATTERNS = (
    "*_STATUS.md",
    "*_NOTES.md",
    "*_NEXT.md",
    "STATUS.md",
    "NOTES.md",
    "NEXT.md",
    "*/*_STATUS.md",
    "*/*_NOTES.md",
    "*/*_NEXT.md",
    "*/STATUS.md",
    "*/NOTES.md",
    "*/NEXT.md",
)


def gather_workspace_state(root) -> str | None:
    """Render the WORKSPACE STATE block for checkpoint files under root."""
    import time as _time

    hits = []
    for pattern in _WORKSPACE_STATE_PATTERNS:
        hits.extend(root.glob(pattern))
    if not hits:
        return None
    hits = sorted(set(hits), key=lambda f: f.stat().st_mtime, reverse=True)[:5]
    lines = ["", "WORKSPACE STATE (checkpoint files from prior work — read before re-deriving anything):"]
    for f in hits:
        age_h = (_time.time() - f.stat().st_mtime) / 3600
        age = f"{age_h:.0f}h ago" if age_h >= 1 else f"{age_h * 60:.0f}m ago"
        lines.append(f"- {f.relative_to(root)} (updated {age})")
    return "\n".join(lines)
