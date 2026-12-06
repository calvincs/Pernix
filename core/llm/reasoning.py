"""Pernix — reasoning (thinking) tokens: effort, output headroom, echo-back.

A reasoning model served by vLLM (Inkling 2 Mini, 2026-11) returns its
reasoning in a field of its own (`reasoning`, older servers
`reasoning_content`) and expects it back on the assistant turn it belongs to,
tool-call loops included: its chat template re-renders a prior turn's
reasoning only when the client sends it. Sending it anywhere else is a
different matter. api.openai.com and OpenRouter define no such request field,
and a fallback to another model must not choke on one, so the echo is narrow:
the self-hosted OpenAI-compatible provider, and only reasoning produced by the
model being called.

Compiled messages carry two extra keys on assistant entries that have stored
reasoning: REASONING_KEY (the text) and REASONING_MODEL_KEY (the model that
produced it). Every provider passes its messages through `wire_messages()` or
`strip_reasoning()` before they leave the process, so neither key reaches a
server that has not been checked for it.
"""

from __future__ import annotations

import contextvars
import logging
from contextlib import contextmanager

from config import settings

logger = logging.getLogger("pernix.llm.reasoning")

REASONING_KEY = "reasoning"
REASONING_MODEL_KEY = "reasoning_model"

# The values Inkling (and vLLM's top-level `reasoning_effort`) accept. ""
# means "omit the field", which leaves the model's own default in force
# (Inkling: high).
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

# Output tokens added on top of what a caller asked for, because max_tokens is
# shared between reasoning and the answer. Taken from the model card's
# minimum-output guidance (>= 8K for none..medium, >= 16K for high, >= 32K
# for xhigh/max); measured reasoning use is 0.3-3K typically, ~6K on code at
# xhigh and ~17K on hard planning at xhigh. Adding it, rather than flooring
# the request at it, keeps a caller's answer budget intact: a scout call that
# asks for 1,500 tokens of JSON still gets 1,500 tokens after the model has
# thought.
_HEADROOM_BY_EFFORT = {
    "none": 8_192,
    "minimal": 8_192,
    "low": 8_192,
    "medium": 8_192,
    "high": 16_384,
    "xhigh": 32_768,
    "max": 32_768,
}
_DEFAULT_EFFORT = "high"  # what the model runs at when the field is omitted

_warned_invalid: set[str] = set()


def is_self_hosted_openai(base_url: str | None) -> bool:
    """True for an OpenAI-compatible server that is not api.openai.com."""
    base = (base_url or "").strip()
    return bool(base) and "api.openai.com" not in base


def _valid(value: str, setting: str) -> str:
    value = (value or "").strip().lower()
    if not value or value in REASONING_EFFORTS:
        return value
    # settings.json is hand-editable; a typo here would 400 every request.
    if setting not in _warned_invalid:
        _warned_invalid.add(setting)
        logger.warning(
            "Setting %s=%r is not one of %s — omitting reasoning_effort", setting, value, ", ".join(REASONING_EFFORTS)
        )
    return ""


# Set while background work runs (the snooze cycle, distill, titles). With one
# model for both roles the model name cannot tell a merge job from an agent
# turn, so the caller says which it is.
_BACKGROUND_WORK: contextvars.ContextVar[bool] = contextvars.ContextVar("pernix_background_llm_work", default=False)


@contextmanager
def background_work():
    """Mark the LLM calls made inside the block as background work.

    They then take reasoning_effort_background. A task or thread started
    inside the block inherits the mark.
    """
    token = _BACKGROUND_WORK.set(True)
    try:
        yield
    finally:
        _BACKGROUND_WORK.reset(token)


# The effort the user picked for the session whose turn is running, or None.
# Set at the start of every agent turn. A task or thread started inside the
# turn inherits it, as with the background mark.
_SESSION_EFFORT: contextvars.ContextVar[str | None] = contextvars.ContextVar("pernix_session_effort", default=None)


def set_session_effort(value: str | None) -> None:
    """Record the running session's own reasoning effort (None = no choice).

    Called once per agent turn, always, so a worker turn started from inside
    a parent's turn does not keep the parent's value.
    """
    _SESSION_EFFORT.set(_valid(value or "", "session reasoning_effort") or None)


# Set once the turn is past its first round, when reasoning_effort_tool_rounds
# is in force. One-way within a turn: the chat template writes the effort at
# the very start of the prompt, so every change makes the server read the whole
# conversation again. Round 1 (reading the ask, planning) runs at the normal
# effort; every later round (read a result, call the next tool) at the lower
# one, and the turn never steps back up. Reset at the start of every turn.
_TOOL_ROUNDS: contextvars.ContextVar[bool] = contextvars.ContextVar("pernix_tool_rounds", default=False)

# A one-call override (the retry after a reasoning-cap reply). Ranks above
# everything but background work, and is undone by resetting its token, so the
# round's own effort (session, tool-round or Primary) comes back unchanged.
_CALL_EFFORT: contextvars.ContextVar[str | None] = contextvars.ContextVar("pernix_call_effort", default=None)


def reset_tool_rounds() -> None:
    """Start of a turn: round 1 runs at the normal effort."""
    _TOOL_ROUNDS.set(False)


def enter_tool_rounds() -> None:
    """The turn is past round 1. Stays set until the next turn starts."""
    _TOOL_ROUNDS.set(True)


def in_tool_rounds() -> bool:
    return _TOOL_ROUNDS.get()


@contextmanager
def call_effort(value: str):
    """Run the calls inside the block at `value`, then restore what was there."""
    token = _CALL_EFFORT.set(_valid(value, "call reasoning_effort") or None)
    try:
        yield
    finally:
        _CALL_EFFORT.reset(token)


def effort_for(model: str) -> str:
    """The reasoning_effort to send for `model`, or "" to omit the field.

    The Background setting applies to a call made inside background_work(),
    and, as for the Ollama think switch, to a call whose model is
    settings.background_model and not also the Primary. Backup follows
    Primary.

    Before background_work() existed, a setup with one model for both roles
    had no way to lower the effort of background calls. A memory merge then
    ran at the model's default (high) and spent its whole output on
    reasoning: the reply came back empty and the merge was thrown away.
    """
    background = (settings.background_model or "").strip()
    primary = (settings.llm_model or "").strip()
    if _BACKGROUND_WORK.get() or (model and model == background and model != primary):
        return _valid(getattr(settings, "reasoning_effort_background", ""), "reasoning_effort_background")
    # The session's own choice comes before the Primary setting, and after
    # the background rule: a title or a memory merge made during the turn
    # must stay cheap whatever the user picked for the chat.
    call_effort_value = _CALL_EFFORT.get()
    if call_effort_value:
        return call_effort_value
    session_effort = _SESSION_EFFORT.get()
    if session_effort:
        return session_effort
    # Past round 1 of a turn, the tool-round setting replaces the Primary one
    # ("" = off). It ranks below the session's own choice: a user who picked
    # an effort for this chat gets it on every round.
    if _TOOL_ROUNDS.get():
        tool_rounds = _valid(getattr(settings, "reasoning_effort_tool_rounds", ""), "reasoning_effort_tool_rounds")
        if tool_rounds:
            return tool_rounds
    return _valid(getattr(settings, "reasoning_effort", ""), "reasoning_effort")


def output_headroom(effort: str) -> int:
    """Extra output tokens to request so reasoning cannot eat the answer."""
    return _HEADROOM_BY_EFFORT.get(effort or _DEFAULT_EFFORT, _HEADROOM_BY_EFFORT[_DEFAULT_EFFORT])


def echo_enabled(model: str) -> bool:
    """Whether stored reasoning should ride along on requests to `model`.

    Asked by the compiler, so that the reasoning it attaches is also the
    reasoning it counts against the budget. The provider applies the same
    rule again at dispatch (wire_messages), which is what actually decides.
    """
    if not model:
        return False
    try:
        from core.llm.client import get_llm_client

        if get_llm_client().resolve_provider(model) != "openai":
            return False
    except Exception:
        return False
    return is_self_hosted_openai(settings.openai_base_url)


def strip_reasoning(messages: list[dict]) -> list[dict]:
    """Messages without either reasoning key, for servers that define neither."""
    if not any(isinstance(m, dict) and (REASONING_KEY in m or REASONING_MODEL_KEY in m) for m in messages):
        return messages
    out = []
    for m in messages:
        if isinstance(m, dict) and (REASONING_KEY in m or REASONING_MODEL_KEY in m):
            m = {k: v for k, v in m.items() if k not in (REASONING_KEY, REASONING_MODEL_KEY)}
        out.append(m)
    return out


def wire_messages(messages: list[dict], model: str) -> list[dict]:
    """Messages for a self-hosted server that renders prior reasoning.

    Keeps `reasoning` on an assistant message only when the same model
    produced it — another model's chain of thought is not this model's
    context, and replaying it as if it were reads as the model's own words —
    and always drops the provenance key, which no server knows.
    """
    if not any(isinstance(m, dict) and (REASONING_KEY in m or REASONING_MODEL_KEY in m) for m in messages):
        return messages
    out = []
    for m in messages:
        if not isinstance(m, dict) or (REASONING_KEY not in m and REASONING_MODEL_KEY not in m):
            out.append(m)
            continue
        text = m.get(REASONING_KEY)
        source = m.get(REASONING_MODEL_KEY)
        clean = {k: v for k, v in m.items() if k not in (REASONING_KEY, REASONING_MODEL_KEY)}
        if m.get("role") == "assistant" and isinstance(text, str) and text and source == model:
            clean[REASONING_KEY] = text
        out.append(clean)
    return out
