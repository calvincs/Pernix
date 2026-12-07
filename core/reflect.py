"""Pernix — turn verification primitives.

The LLM reflect grade was removed in the reflect overhaul (2026-12): a turn's
outcome now comes from deterministic checks (core/turn_close.py). What stays
here is shared by those checks:

  * ReflectResult / Deliverable — the outcome shape the post-mortem writer
    stores (the name survives because post_mortems and its readers use it);
  * _grounding_check — the mechanical grounding flags the worker checks
    record;
  * _effective_workspace / _messages_since_attempt_start — turn scoping.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from config import settings
from core.turn_close import write_post_mortem as _write_post_mortem  # noqa: F401


@dataclass
class Deliverable:
    """One item from the session's deliverables list.

    Used by the post-mortem artifact so downstream consumers (eval harness,
    snooze) can check completion without re-reading the transcript.
    """

    description: str = ""
    status: str = "unknown"  # met | partial | unmet | unknown
    evidence_ref: str = ""  # path, task_id, worker_id, or free-form pointer


# Valid values for ReflectResult.failure_cause.
# Kept as a frozen set so callers can check membership without importing Literal.
FAILURE_CAUSES: frozenset = frozenset(
    {
        "none",  # no failure — verdict was pass
        "scout",  # scout's plan was wrong or incomplete
        "agent",  # agent executed the plan poorly
        "skill",  # a recommended skill was broken/outdated
        "task",  # task was ambiguous or impossible as stated
        "env",  # environmental issue (network, permissions, missing files, rate limit)
    }
)


# Valid values for ReflectResult.verification — the channel that answers "was
# the deliverable actually checked?", which `verdict` (a retry disposition)
# cannot. "" means the grade never said, and every consumer treats that as the
# pre-H11 status quo rather than inventing an answer for it.
VERIFICATION_STATES: frozenset = frozenset({"verified", "partial", "unknown"})


@dataclass
class ReflectResult:
    """Result from Reflect verification.

    Schema extended with structured-attribution fields (failure_cause,
    confidence, deliverables, artifact_id) as groundwork for the feedback
    loop (Phase 2c writes these into post_mortems; Phase 3 snooze consumes).
    Older consumers continue reading verdict/reasoning/lessons as before.
    """

    verdict: str = "pass"  # pass | retry | escalate
    reasoning: str = ""
    diagnostic: str = ""  # root cause: approach vs environmental problem
    what_worked: str = ""  # carry forward on retry
    what_failed: str = ""  # avoid on retry
    strategy: str = ""  # retry instruction
    missing: str = ""  # escalate: what's needed from user
    reflect_model: str = ""
    reflect_latency_ms: int = 0

    # Structured attribution (populated from reflect output; defaults are safe).
    failure_kind: str = ""
    failure_evidence: list = field(default_factory=list)
    correction_rejected: str = ""
    failure_cause: str = "none"
    confidence: float = 0.0  # 0.0–1.0

    # Verification state — SEPARATE from the verdict on purpose (H11).
    #
    # `verdict` is a retry disposition: it answers "should this turn run
    # again?". `verification` answers "was the deliverable actually checked?".
    # They came apart the moment the materiality floor started downgrading a
    # low-confidence non-pass to pass: "no retry is warranted, and I could not
    # see the evidence" is a sensible control-flow decision and a terrible
    # certification, and with one field it was recorded as the latter.
    #
    #   "verified" — the grader (or a deterministic check) saw the evidence
    #   "partial"  — some of it; something named is unchecked or unavailable
    #   "unknown"  — nothing here establishes the deliverable is correct
    #   ""         — the grade predates this field; consumers read it as
    #                "unstated" and behave exactly as they did before.
    verification: str = ""
    verification_reason: str = ""
    deliverables: list = field(default_factory=list)  # list[Deliverable]
    artifact_id: str = ""  # set by post_mortems writer

    # Turn digest — structured record of what happened during the attempt.
    # Populated when verdict in {"retry","escalate"} so the next scout can
    # plan around what was tried; optional on "pass" (controlled by
    # turn close). Empty dict when absent.
    # Schema documented in REFLECT_PROMPT.
    turn_digest: dict = field(default_factory=dict)

    # Mechanical lesson effector (audit P1f): tools reflect wants disabled on
    # the retry attempt. Advisory-prose lessons demonstrably don't stop the
    # agent from repeating a tool misuse (field case 2072ab68cfd4: ten retries,
    # each spawning workers against explicit instructions); this is enforced by
    # the executor and the active-tool filter instead.
    retry_without_tools: list = field(default_factory=list)

    # Experience read — the intangibles of the interaction (sentiment,
    # friction, per-turn user observations). Emitted on EVERY verdict: pass
    # turns are exactly where no other signal captures how the exchange went.
    # Schema documented in REFLECT_PROMPT; sanitized by _sanitize_experience.
    experience: dict = field(default_factory=dict)

    # Mechanical grounding flags (advisory): identifiers the final response
    # cites that no tool result this attempt contains, and table rows pairing
    # identifiers no single tool result shows together. Computed in Python
    # from the transcript, never by the model — see _grounding_check. Field
    # case dce9a6de7f81: a 5-row id→policy table with every cell real and
    # every pairing invented passed at 0.95 because nothing checked pairings.
    grounding: dict = field(default_factory=dict)

    # Debrief mode only: the observed outcome and the lessons extracted.
    outcome: str = ""
    lessons: list = field(default_factory=list)


_GROUNDING_ID_PATTERNS = (
    re.compile(r"#\d{2,}"),  # proposal / issue / message numbers
    re.compile(r"\bab-[0-9a-f]{12}\b"),  # adaptive batch ids (pre-3.2 rows still cite them)
    re.compile(r"(?<![\w-])[0-9a-f]{12}(?![\w-])"),  # session / hypothesis ids (not a batch id's tail)
)


_GROUNDING_SLUG_PATTERN = re.compile(r"`([^`\n]{6,80})`")  # backticked names


_GROUNDING_MAX_LISTED = 12


def _grounding_tokens(text: str) -> tuple[list[str], list[str]]:
    """(id-like tokens, slug-like tokens) cited in `text`, first-seen order, deduped."""
    ids: list[str] = []
    slugs: list[str] = []
    seen: set[str] = set()
    for pat in _GROUNDING_ID_PATTERNS:
        for m in pat.finditer(text):
            tok = m.group(0)
            if tok not in seen:
                seen.add(tok)
                ids.append(tok)
    for m in _GROUNDING_SLUG_PATTERN.finditer(text):
        tok = m.group(1).strip()
        # Names, paths, slugs — not code snippets or prose in backticks.
        if " " in tok or not re.search(r"[-_./]", tok) or tok in seen:
            continue
        seen.add(tok)
        slugs.append(tok)
    return ids, slugs


def _token_positions(tok: str, haystack: str) -> list[int]:
    if tok.startswith("#"):
        return [m.start() for m in re.finditer(rf"(?<![\w.]){re.escape(tok[1:])}(?![\w.])", haystack)]
    return [m.start() for m in re.finditer(re.escape(tok), haystack)]


def _token_in(tok: str, haystack: str) -> bool:
    return bool(_token_positions(tok, haystack))


# How close two identifiers must sit inside ONE tool result to count as
# "shown together". A proposal row in the API JSON spans a few hundred chars;
# a 16K-char file dump that happens to contain "189" in one paragraph and a
# policy name in another is not evidence they belong in the same table row
# (on the live replay that coincidence hid one of five invented rows).
_GROUNDING_PAIR_WINDOW = 1500


def _pair_in(a: str, b: str, haystack: str) -> bool:
    pa = _token_positions(a, haystack)
    if not pa:
        return False
    pb = _token_positions(b, haystack)
    return any(abs(x - y) <= _GROUNDING_PAIR_WINDOW for x in pa for y in pb)


def _grounding_check(final_assistant: str, attempt_msgs: list[dict], user_request: str) -> dict:
    """Mechanical grounding flags for the final response. Advisory by design.

    Two checks, both against what this attempt's tools actually returned
    (plus the user's own message, which is a legitimate source):

    * ``ungrounded`` — identifiers the response cites that appear in no
      source at all (an invented batch id, a file that was never listed).
    * ``unverified_rows`` — markdown table rows pairing an identifier with a
      name/other identifier that no SINGLE source contains together (within
      ``_GROUNDING_PAIR_WINDOW`` chars of each other). This
      is the shape of the live failure: every token real, every pairing
      reconstructed (#189 ↔ `hard-stop-after-write`, when #189 was a memory
      correction the agent never fetched).

    Returns {"checked": n, "ungrounded": [...], "unverified_rows": [...]}.
    The rubric decides what the flags mean; a model cannot be overruled by
    a regex, only informed by it.
    """
    if not final_assistant:
        return {"checked": 0, "ungrounded": [], "unverified_rows": []}
    # Tool results and the user's own message are evidence. The scout's plan
    # is not — it routinely repeats the ids it was asked about ("enumerate
    # #189-#194"), which would ground exactly the rows the check exists for.
    sources: list[str] = [user_request or ""]
    for m in attempt_msgs:
        if m.get("role") == "tool":
            sources.append(m.get("content") or "")
    everything = "\n".join(sources)

    ids, slugs = _grounding_tokens(final_assistant)
    ungrounded = [t for t in ids + slugs if not _token_in(t, everything)]

    unverified_rows: list[str] = []
    for line in final_assistant.splitlines():
        if not line.lstrip().startswith("|") or line.count("|") < 3:
            continue
        if re.fullmatch(r"[\s|:\-]+", line):
            continue  # header separator
        row_ids, row_slugs = _grounding_tokens(line)
        tokens = row_ids + row_slugs
        if len(tokens) < 2:
            continue
        # The row's claim is its first pairing: the id and the name beside
        # it. Secondary tokens in a description cell (`file_write`, a path)
        # co-occur with ids everywhere and must not vouch for the row.
        anchor, partner = tokens[0], tokens[1]
        if any(_pair_in(anchor, partner, src) for src in sources):
            continue
        unverified_rows.append(f"{anchor} ↔ {partner}")
    return {
        "checked": len(ids) + len(slugs),
        "ungrounded": ungrounded[:_GROUNDING_MAX_LISTED],
        "unverified_rows": unverified_rows[:_GROUNDING_MAX_LISTED],
    }


def _effective_workspace(session_id: str) -> tuple[str, bool]:
    """(workspace_root, is_override) for a session. workspace_override is an
    in-memory AgentSession field (job test-runs, canary sandboxes) — never a
    DB column — so it must come from the live session object; a missing or
    ended session falls back to the shared workspace."""
    try:
        from sessions.manager import get_manager

        live = get_manager().get(session_id)
        override = getattr(live, "workspace_override", None) if live else None
        if override:
            return str(override), True
    except Exception:
        pass
    return settings.workspace_dir, False


def _messages_since_attempt_start(messages: list[dict], turn_user_msg_id: int | None = None) -> list[dict]:
    """Slice messages to the current attempt's transcript.

    Walks the message list end→start to find the most recent ``scout`` role
    marker (written when scout finishes for an attempt — see
    ``sessions/manager.py``). Returns everything from that marker forward.

    Fallbacks, in order:
    - No scout marker found → slice from ``turn_user_msg_id`` forward.
    - Neither marker available → return all messages unchanged.

    The scout marker is the natural per-attempt boundary: on a retry, scout-N
    runs first and writes a new scout message, so the slice from "latest scout"
    captures exactly what happened during attempt N.
    """
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "scout":
            return messages[i:]

    if turn_user_msg_id is not None:
        for i, msg in enumerate(messages):
            if msg.get("id") == turn_user_msg_id and msg.get("role") == "user":
                return messages[i:]

    return list(messages)
