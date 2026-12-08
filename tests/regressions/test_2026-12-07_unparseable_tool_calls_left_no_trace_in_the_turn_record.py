"""Regression 2026-12-07: a tool call the gate refused (bad JSON, unknown
tool) never reached turn.tool_summary, so the turn record showed no trace of
it. Each refusal is now booked as `rejected` with a preview; `calls` and
`failures` stay 0 because the tool never ran. Dedup stubs add nothing."""

from __future__ import annotations

from types import SimpleNamespace

from core.agent import StuckDetector, _ToolCallGate
from core.tools.registry import ToolRegistry
from sessions.state import TurnState


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        "file_read",
        lambda path: path,
        "read a file",
        {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    )
    return reg


async def _gate():
    turn = TurnState()

    async def _save(role, content, **kwargs):
        pass

    gate = _ToolCallGate(
        registry=_registry(),
        session=SimpleNamespace(emit_event=lambda e: None, turn=turn),
        save_turn_msg=_save,
        stuck=StuckDetector(),
        tool_failures={},
    )
    return gate, turn


async def test_rejected_calls_are_booked_without_counting_as_runs():
    gate, turn = await _gate()
    calls = [
        {"id": "c1", "name": "file_read", "arguments": '{"path": "a.md'},
        {"id": "c2", "name": "no_such_tool", "arguments": "{}"},
    ]
    parsed, _ = await gate.admit(calls, ["file_read"])
    assert parsed == []
    for name in ("file_read", "no_such_tool"):
        entry = turn.tool_summary[name]
        assert entry["rejected"] == 1
        assert entry["rejected_errors"] and len(entry["rejected_errors"][0]) <= 300
        assert entry["calls"] == 0 and entry["failures"] == 0
        assert turn.tool_summary_attempts[0][name]["rejected"] == 1


async def test_a_duplicate_stub_is_not_booked():
    gate, turn = await _gate()
    call = {"id": "c1", "name": "file_read", "arguments": '{"path": "a.md"}'}
    parsed, _ = await gate.admit([call, {**call, "id": "c2"}], ["file_read"])
    assert len(parsed) == 1
    assert "rejected" not in turn.tool_summary.get("file_read", {})
