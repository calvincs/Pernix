"""Pernix — LLM type definitions shared across providers."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class StreamEventType(Enum):
    TOKEN = "token"
    # A slice of the model's reasoning, carried apart from the answer: vLLM
    # (and OpenRouter, and Ollama with think=true) return it in its own field,
    # and nothing that reads TOKEN content may ever see it.
    REASONING = "reasoning"
    TOOL_CALL = "tool_call"
    USAGE = "usage"
    DONE = "done"
    ERROR = "error"


@dataclass
class ToolCall:
    """Normalized tool call from any provider."""

    id: str
    name: str
    arguments: str  # always JSON string


@dataclass
class TokenUsage:
    """Token counts from provider response."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    extra: dict = field(default_factory=dict)


@dataclass
class ChatResponse:
    """Normalized non-streaming response."""

    content: str
    tool_calls: list[ToolCall] | None
    usage: TokenUsage
    model: str
    provider: str
    finish_reason: str  # stop | tool_calls | length
    # The model's reasoning for this response, when the provider returned
    # it separately. Never part of `content`.
    reasoning: str = ""
    # Set by LLMClient.chat once it has booked this call to token_usage, so
    # a caller that records usage itself (compaction) does not book it twice.
    usage_recorded: bool = False


@dataclass
class StreamEvent:
    """Normalized streaming event."""

    type: StreamEventType
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    usage: TokenUsage | None = None
    error: str | None = None
    finish_reason: str | None = None  # populated on DONE: stop | tool_calls | length | None
    reasoning: str | None = None  # populated on REASONING


@dataclass
class ModelInfo:
    """Model capabilities and metadata."""

    id: str
    provider: str
    context_length: int
    supports_vision: bool = False
    supports_audio: bool = False
    supports_tools: bool = True
    max_output_tokens: int | None = None
    # USD per 1M tokens from the provider catalog; None = not known here
    # (core/llm/pricing.py has the full lookup, overrides included).
    price_in: float | None = None
    price_out: float | None = None
    # Runs off this machine's own servers (core/llm/pricing.is_paid).
    paid: bool = False


@dataclass
class ProviderConfig:
    """Configuration for a single LLM provider."""

    name: str
    base_url: str
    api_key: str = ""
    max_concurrent: int = 2
    timeout: float = 600.0
    connect_timeout: float = 30.0
    max_connections: int = 10
    max_keepalive: int = 5


@dataclass
class HealthStatus:
    """Provider health check result."""

    healthy: bool
    latency_ms: int = 0
    error: str | None = None
    models_available: int = 0


# Marker key stamped by the agent's admission gate onto a tool call it refused
# to execute. The refused call is still persisted on the assistant row, so its
# rejection tool-role row has a parent and survives orphan filtering into the
# next request; readers that count executed work skip it by this key.
REJECTED_CALL_KEY = "_rejected"


def is_rejected_call(tc) -> bool:
    """True if the admission gate refused this persisted call (it never ran)."""
    return isinstance(tc, dict) and bool(tc.get(REJECTED_CALL_KEY))


def extract_tool_call_fields(tc: dict) -> tuple[str, str, str]:
    """Extract (id, name, arguments) from either flat or nested tool call format.

    Flat:   {"id": "...", "name": "...", "arguments": "..."}
    Nested: {"id": "...", "type": "function", "function": {"name": "...", "arguments": "..."}}
    """
    tc_id = tc.get("id", "")
    func = tc.get("function", {}) if isinstance(tc.get("function"), dict) else {}
    name = func.get("name") or tc.get("name", "")
    arguments = func.get("arguments") or tc.get("arguments", "{}")
    return tc_id, name, arguments
