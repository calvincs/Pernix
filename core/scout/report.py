"""Pernix — Scout dataclasses: ScoutReport and SessionBrief."""

from __future__ import annotations

from dataclasses import dataclass, field

from core.llm.types import TokenUsage


@dataclass
class DeliverableSpec:
    """A single item scout expects the agent to produce.

    Used for the agent's work-completion contract: reflect checks these
    against actual outcomes to grade the turn, without re-reading the
    full transcript.
    """

    description: str = ""
    # Suggested execution hint for this specific item: inline | task | worker.
    # Overall `execution_mode` on the report applies to the plan as a whole;
    # per-item hints are used when the plan mixes modes.
    execution_hint: str = "inline"


@dataclass
class SessionBrief:
    """Compact session state for scout consumption. ~200-400 tokens.

    Built deterministically from structured state — no conversation content.
    """

    session_id: str
    title: str = "New session"
    turn_count: int = 0
    session_type: str = "normal"
    phase: str | None = None
    compaction_summary: str | None = None  # max 500 chars
    recent_messages: list[str] = field(default_factory=list)  # last 3: "role: first 200 chars"
    tools_used_recently: list[str] = field(default_factory=list)
    feature_state: dict | None = None
    context_utilization: float = 0.0
    is_fresh: bool = True
    # Scheduled-job tool allow-list (C1): when the dispatching job constrains
    # the session (AgentSession.tool_allowlist), scout must plan within it —
    # the schema builder enforces the same set, so recommending outside it
    # produces a plan the agent mechanically cannot follow.
    tool_allowlist: list = field(default_factory=list)

    def to_prompt_text(self) -> str:
        """Format as text for the scout's input."""
        lines = [f"Session: {self.title} (type={self.session_type})"]
        if self.is_fresh:
            lines.append("Status: Fresh session (first turn)")
        else:
            lines.append(f"Status: Turn {self.turn_count}, context {self.context_utilization:.0%} used")

        if self.recent_messages:
            lines.append("Recent messages:")
            for m in self.recent_messages[-3:]:
                lines.append(f"  {m}")

        if self.tools_used_recently:
            lines.append(f"Tools used recently: {', '.join(self.tools_used_recently)}")

        if self.feature_state:
            passed = sum(1 for v in self.feature_state.values() if v == "passed")
            total = len(self.feature_state)
            lines.append(f"Features: {passed}/{total} passed")

        if self.compaction_summary:
            lines.append(f"Previous summary: {self.compaction_summary[:500]}")

        if self.tool_allowlist:
            lines.append(
                "CONSTRAINED SESSION — the dispatching job's tool schema contains EXACTLY these "
                f"tools and nothing else: {', '.join(sorted(self.tool_allowlist))}. "
                "recommended_tools MUST be a subset of this list (the usual 5-15 guidance does "
                "not apply), and approach_guidance must not name any tool outside it — the "
                "schema mechanically refuses everything else, builtins included."
            )

        return "\n".join(lines)


def _model_note(model: str, reason: str, rationale: str) -> str:
    """Advice, never an order: the agent decides whether to use the model."""
    why = rationale or reason or "a capability the task needs"
    try:
        from core.llm import pricing

        paid = pricing.is_paid(model)
        price = pricing.price_text(pricing.price_for(model))
    except Exception:
        paid, price = True, "price unknown"
    if not paid:
        return f"[MODEL NOTE]\n{model} could help here ({why}). It is a local model."
    return (
        f"[MODEL NOTE]\n{model} could help here ({why}). It is a PAID external model ({price}). "
        "Stay on the local model unless you are stuck or the user asked. If you use it, use it for the "
        "one subtask that needs it."
    )


@dataclass
class ScoutReport:
    """Structured output from scout agent. Budget: ~1,800 tokens max."""

    # Legacy fields — no longer requested from scout or rendered. SOUL.md/
    # RULES.md/SESSIONS.md are delivered whole by the context compiler's
    # fixed-prefix directives block. Kept so older callers/tests constructing
    # reports with them keep working; nothing populates or reads them.
    identity: str = ""
    rules: str = ""
    instructions: str = ""

    # Curated context sections
    memory_context: str = ""  # Relevant memory entries, max ~500 tokens
    # Harness-filled after every scout run — LLM, fallback, bypass, worker —
    # never by the scout model, so a lesson is quoted, not paraphrased
    # (core/lessons.py pitfalls_block). Rendered in the per-turn section only.
    known_pitfalls: str = ""
    memory_queries_used: list[str] = field(default_factory=list)
    cross_session_context: str = ""  # Findings from other sessions, max ~500 tokens

    # Tool selection
    recommended_tools: list[str] = field(default_factory=list)
    tool_rationale: str = ""
    # Run-once mode: scout picks outside the fixed tool list, reached via use_tool.
    extra_tools: list[str] = field(default_factory=list)

    # Skill selection
    recommended_skills: list[str] = field(default_factory=list)
    skill_rationale: str = ""
    injected_skill: str = ""  # L2 body of top-1 skill (auto-injected by scout)
    injected_skill_name: str = ""  # Name of the auto-injected skill
    # Harness-filled when the scout named no skill: the top keyword match of
    # the user's brief against the skill index. A pointer only — named in
    # the briefing, never auto-loaded (the agent decides). Source is
    # "keyword" when set, so events and audits can tell it from a scout pick.
    suggested_skill: str = ""
    suggested_skill_source: str = ""

    # Model recommendation (for tasks needing special capabilities)
    recommended_model: str = ""
    model_rationale: str = ""
    # Why a model is named: "" | capability | stuck | user_request. Checked
    # against the facts by core.llm.routing_policy before the note renders.
    model_reason: str = ""

    # Session orientation
    session_state: str = ""  # Max ~200 tokens
    approach_guidance: str = ""  # Max ~500 tokens

    # Corrective signal for a retry attempt (reflect lessons, failing eval
    # feedback), stamped by the session manager onto whatever report this turn
    # ended up with. It deliberately does NOT come from the scout LLM: every
    # path that skips scout — bypass, timeout, deterministic fallback, cache
    # hit — used to drop the signal, and the retry then re-ran a byte-identical
    # turn. Riding on the report means the agent sees it on all of them.
    retry_directive: str = ""

    # Deliverables plan (new in Phase 2d — the agent's work contract).
    # Reflect and the eval harness read this to check completion without
    # re-parsing the transcript. Empty list is legitimate for pure Q&A.
    deliverables_plan: list = field(default_factory=list)  # list[DeliverableSpec]
    # Overall execution mode suggestion: inline | tasks.
    # Defaults to "inline" — over-decomposing trivial requests is expensive,
    # and snooze will learn from outcomes when "tasks" actually helps.
    # Note: "workers" was removed (unfulfilled — agent never auto-spawned workers
    # from this directive). Deferred until properly implemented.
    execution_mode: str = "inline"

    # Task-type classification (the outcome-stats axis): research | coding |
    # data_analysis | writing | ops | conversational, or "" when scout didn't
    # classify. Purely an ANALYSIS label — nothing routes, switches models,
    # or changes execution on it. Reflect stamps it into the post-mortem as
    # task_category for per-type outcome stats.
    task_type: str = ""

    # Viability flag set by scout self-validation (Phase 2a).
    # "verified": passed the validator on first or second submit.
    # "unverified": submitted with outstanding issues — agent proceeds with caution.
    # "pending": default before validation runs.
    viability: str = "pending"
    viability_notes: list = field(default_factory=list)  # validator issue strings (if any)

    # Metadata
    scout_model: str = ""
    scout_latency_ms: int = 0
    scout_tokens: TokenUsage = field(default_factory=TokenUsage)
    # LLM rounds the scout loop actually spent (1 = submitted immediately;
    # >1 = searched first or needed a revision). Observability only.
    scout_rounds: int = 0
    from_cache: bool = False
    from_fallback: bool = False
    # Why the deterministic fallback was used: "bypass" (cheap turn, scout
    # skipped on purpose) or "degraded" (scout ran and produced nothing usable).
    # Only the latter is worth warning the agent about.
    fallback_reason: str = ""
    # Entries this briefing showed, for the delivery log (one dict each:
    # entry_key, score, channel, content). Never rendered.
    delivered: list = field(default_factory=list)
    # The memory gate's decision for this turn (live mode): run_mode, path
    # (none|recall|plan|phase0), query, why, fallback, latency_ms, entries.
    # Rides on scout.done; never rendered.
    gate: dict = field(default_factory=dict)
    # Plan mode (gate said a new task started): the mini-scout's sourced
    # facts and one approach line, at most 150 words.
    scout_plan: str = ""

    def to_system_prompt_section(self) -> str:
        """Format as text for injection into the main agent's system prompt.

        Deliberately does NOT render identity/rules/instructions: those are
        session-invariant files delivered whole by the context compiler's
        fixed-prefix directives block (`_build_agent_directives_block`).
        Rendering them here would duplicate that content and re-break the
        prompt-prefix cache the compiler ordering exists to protect.
        """
        parts = []

        if self.retry_directive:
            # First block: this turn is a repeat of one that failed
            # verification, and the agent has to know that before it reads a
            # plan that may itself be the plan that failed.
            parts.append(
                "[RETRY — PREVIOUS ATTEMPT FAILED VERIFICATION]\n"
                "This turn repeats work that was already judged incomplete. Do not "
                "reproduce the previous attempt — address the findings below.\n\n"
                f"{self.retry_directive}"
            )
        if self.known_pitfalls:
            parts.append(self.known_pitfalls)
        if self.scout_plan:
            parts.append(f"[SCOUT PLAN — new task, from memory]\n{self.scout_plan}")
        if self.memory_context:
            parts.append(f"[RELEVANT MEMORY]\n{self.memory_context}")
        if self.cross_session_context:
            parts.append(f"[CROSS-SESSION CONTEXT]\n{self.cross_session_context}")
        if self.session_state:
            parts.append(f"[SESSION STATE]\n{self.session_state}")
        if self.recommended_model:
            parts.append(_model_note(self.recommended_model, self.model_reason, self.model_rationale))
        # Skill injection (hybrid: top-1 auto-injected, others by name)
        if self.injected_skill:
            parts.append(
                f"[ACTIVE SKILL: {self.injected_skill_name}]\n"
                f"The following skill has been loaded for this task. Follow its instructions:\n\n"
                f"{self.injected_skill}"
            )
        elif self.injected_skill_name:
            # Run-once mode: a pointer, not the body (see scout runner).
            parts.append(
                f"[SKILL FOR THIS TASK: {self.injected_skill_name}]\n"
                f'Call load_skill("{self.injected_skill_name}") before you start, then follow it.'
            )
        remaining_skills = [s for s in self.recommended_skills if s != self.injected_skill_name]
        if remaining_skills:
            skill_list = ", ".join(remaining_skills)
            parts.append(
                f"[AVAILABLE SKILLS]\n"
                f"Additional relevant skills: {skill_list}\n"
                f"Use load_skill(name) to get full instructions if needed."
            )
        if (
            self.suggested_skill
            and self.suggested_skill not in self.recommended_skills
            and self.suggested_skill != self.injected_skill_name
        ):
            parts.append(
                "[POSSIBLY RELEVANT SKILL]\n"
                f"Possibly relevant skill ({self.suggested_skill_source or 'keyword'} match): "
                f'{self.suggested_skill} — load it with load_skill("{self.suggested_skill}") if it fits.'
            )
        if self.extra_tools:
            parts.append(
                "[TOOLS OUTSIDE YOUR LIST]\n"
                f"{', '.join(self.extra_tools)} fit this task. Call them through use_tool; "
                "lookup gives each one's schema."
            )

        if self.approach_guidance:
            parts.append(f"[APPROACH]\n{self.approach_guidance}")

        if self.deliverables_plan:
            mode = self.execution_mode or "inline"
            deliv_lines = [f"[DELIVERABLES — execution_mode: {mode}]"]
            for i, d in enumerate(self.deliverables_plan, 1):
                hint = f" ({d.execution_hint})" if d.execution_hint and d.execution_hint != mode else ""
                deliv_lines.append(f"  {i}. {d.description}{hint}")
            deliv_lines.append(
                "Reflect will check each item at turn end. Produce concrete evidence "
                "(file path, task completion, worker summary) so reflect can verify."
            )
            parts.append("\n".join(deliv_lines))

        if self.viability == "unverified" and self.viability_notes:
            parts.append(
                "[SCOUT NOTICE]\n"
                "Scout's plan was submitted without full self-validation. "
                "Outstanding concerns:\n- "
                + "\n- ".join(self.viability_notes)
                + "\nProceed with extra care and call lookup if recommendations look off."
            )

        if self.from_fallback and self.fallback_reason not in ("bypass", "no_llm", "narrow_worker"):
            # Render whenever scout degraded, not only when identity/rules are
            # also missing. The deterministic fallback fills those in from
            # SOUL.md/RULES.md, so gating on them hid the notice exactly when
            # the agent most needed it: the tool list is core-only, and without
            # this the agent assumes the missing capabilities don't exist and
            # starts building its own.
            parts.append(
                "[SCOUT STATUS]\n"
                "Scout planning was unavailable for this turn — the tool list "
                "below is a conservative default, not a curated one. Before "
                "concluding a capability is missing, call lookup to check "
                "what this deployment already provides."
            )

        return "\n\n".join(parts)

    def get_tool_names(self) -> list[str]:
        """Get validated tool names (caller should filter against registry)."""
        return list(self.recommended_tools)
