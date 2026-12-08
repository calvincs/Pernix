"""Regression 2026-12-07: a tool call cut off by the output cap was reported
to the model as bad JSON ("Please provide valid JSON arguments"), so it retried
the same oversized call. The stream's finish_reason now reaches the gate, and a
parse failure under finish_reason="length" says the output limit cut the call
and asks for smaller parts."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from core.agent import StuckDetector, _ToolCallGate
from core.llm.providers.openai import OpenAIProvider
from core.llm.types import ProviderConfig, StreamEventType
from core.tools.registry import ToolRegistry

CUT = '{"path": "a.md", "content": "abc'


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        "file_write",
        lambda path, content: path,
        "write a file",
        {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    )
    return reg


async def _admit(finish_reason):
    saved: list[str] = []

    async def _save(role, content, **kwargs):
        saved.append(content)

    gate = _ToolCallGate(
        registry=_registry(),
        session=SimpleNamespace(emit_event=lambda e: None),
        save_turn_msg=_save,
        stuck=StuckDetector(),
        tool_failures={},
    )
    parsed, _ = await gate.admit(
        [{"id": "c1", "name": "file_write", "arguments": CUT}], ["file_write"], finish_reason=finish_reason, model="m"
    )
    await gate.flush_rejections()
    assert parsed == []
    return " ".join(saved)


async def test_length_finish_names_the_output_limit():
    text = await _admit("length")
    assert "output limit" in text and "smaller parts" in text
    assert "valid JSON" not in text


async def test_other_finish_keeps_the_json_message():
    text = await _admit("tool_calls")
    assert "Please provide valid JSON arguments" in text


@pytest.mark.asyncio
async def test_openai_stream_reports_length_with_the_cut_arguments():
    chunks = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "file_write"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": CUT}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "length"}]},
    ]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    p = OpenAIProvider(ProviderConfig(name="openai", base_url="http://llm.example.internal:8000/v1", api_key=""))
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body.encode())))
    events = [e async for e in p.chat_stream([{"role": "user", "content": "x"}], model="m")]
    calls = [tc for e in events if e.type == StreamEventType.TOOL_CALL for tc in e.tool_calls]
    assert [c.arguments for c in calls] == [CUT]
    assert events[-1].type == StreamEventType.DONE and events[-1].finish_reason == "length"
