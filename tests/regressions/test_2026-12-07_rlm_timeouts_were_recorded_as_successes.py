"""Regression — 2026-12-07, RLM timeouts and failures were booked as successes.

A run that timed out but salvaged a partial answer returned
"[RLM run <id>: timeout, ...] (best-effort answer ...)" with metadata that
stated no outcome. The executor then fell back to the "Error:" prefix test,
so was_error was False and the task record counted the call with zero
failures. Seven of 31 runs in one session timed out and none showed.

rlm_process now declares OUTCOME_KEY: True for timeout, failed and
budget_exhausted, False for completed, and nothing for a cancel. The text,
partial answer and continue_from hint are unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from config import settings
from core.agent import record_tool_outcome
from core.extensions.rlm import register
from core.extensions.rlm.types import RLMRunResult
from core.tools.executor import execute_tool_round
from core.tools.registry import ToolRegistry


@pytest.fixture
def registry(monkeypatch, mock_llm_client):
    monkeypatch.setattr(settings, "rlm_enabled", True)
    reg = ToolRegistry()
    register(reg)
    return reg


def _with_result(monkeypatch, result):
    monkeypatch.setattr("core.extensions.rlm.engine.RLMEngine.run", lambda self: result)


async def _run(registry):
    calls = [{"name": "rlm_process", "arguments": {"task": "q?", "source": "inline text body"}}]
    return (await execute_tool_round(calls, {"session_id": ""}, registry))[0]


def _turn():
    return SimpleNamespace(tool_summary={}, tool_summary_attempts=[], reflect_count=0)


@pytest.mark.parametrize("status", ["timeout", "failed", "budget_exhausted"])
async def test_partial_run_is_a_tool_error(monkeypatch, registry, status):
    _with_result(
        monkeypatch,
        RLMRunResult(answer="partial findings", status=status, iterations=3, subcalls=4, duration=9.0, partial=True),
    )
    r = await _run(registry)
    assert r.was_error is True
    assert r.metadata["rlm_status"] == status
    assert f": {status}," in r.content and "partial findings" in r.content
    turn = _turn()
    record_tool_outcome(turn, r)
    stats = turn.tool_summary["rlm_process"]
    assert stats["calls"] == 1 and stats["failures"] == 1
    assert status in " ".join(str(e) for e in stats.get("errors", []))


async def test_completed_run_is_not_an_error_even_if_it_starts_with_error(monkeypatch, registry):
    _with_result(
        monkeypatch,
        RLMRunResult(answer="Error rates fell by half", status="completed", iterations=1, subcalls=0, duration=1.0),
    )
    r = await _run(registry)
    assert r.was_error is False
    turn = _turn()
    record_tool_outcome(turn, r)
    assert turn.tool_summary["rlm_process"]["failures"] == 0


async def test_cancelled_run_is_undeclared(monkeypatch, registry):
    _with_result(
        monkeypatch,
        RLMRunResult(answer="half done", status="cancelled", iterations=1, subcalls=0, duration=1.0, partial=True),
    )
    r = await _run(registry)
    assert r.metadata["rlm_status"] == "cancelled"
    assert r.was_error is False
