"""The tool list and system prompt the model sees are the same on turn 1 and turn 2.

A burn-in read "17 tools, then 21" as the tool surface growing between turns.
Those counts were the stored scout row's own tool list (CORE_MINIMUM on turn
1, the no-LLM fallback report after it). In run-once mode the model is given
frozen_surface() on every turn whatever the scout picked, so the schema and
the system prompt stay byte-stable and the provider's prefix cache holds.
The one known per-turn change is the turn briefing, placed right after the
turn's own user message.
"""

import json
from types import SimpleNamespace

import pytest

from core.agent import _resolve_tool_surface
from core.scout.report import ScoutReport
from core.scout.runner import CORE_MINIMUM


@pytest.fixture
def run_once(monkeypatch):
    monkeypatch.setattr("config.settings.scout_first_turn_only", True)


def _session(report):
    return SimpleNamespace(
        last_scout_report=report,
        tool_allowlist=None,
        turn=SimpleNamespace(retry_excluded_tools=set()),
    )


def test_surface_ignores_which_report_the_scout_wrote(run_once, tool_registry):
    llm_report = ScoutReport(recommended_tools=sorted(CORE_MINIMUM))
    fallback = ScoutReport(
        recommended_tools=sorted(CORE_MINIMUM | {"call_model", "search_web", "http_get", "browse_web"})
    )
    surfaces = [
        _resolve_tool_surface(_session(r), "sid", tool_registry, prior_tool_names=set())[1]
        for r in (llm_report, fallback, None)
    ]
    assert surfaces[0] == surfaces[1] == surfaces[2]
    assert surfaces[0]


def test_turn_two_keeps_tools_and_system_prompt_byte_equal(run_once, tool_registry):
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session(title="prefix")
    tools = _resolve_tool_surface(_session(None), sid, tool_registry, prior_tool_names=set())[1]
    schemas = tool_registry.get_schemas(tools)

    turn1 = db.add_message(sid, "user", "first question")
    first = compile_context(
        sid, tool_schemas=schemas, scout_report_text="[PLAN]\nturn one plan", turn_user_msg_id=turn1
    )
    db.add_message(sid, "assistant", "first answer", metadata=json.dumps({"parent_user_msg_id": turn1}))

    turn2 = db.add_message(sid, "user", "second question")
    tools2 = _resolve_tool_surface(
        _session(ScoutReport(recommended_tools=["bash", "call_model"])), sid, tool_registry, prior_tool_names=set()
    )[1]
    second = compile_context(
        sid,
        tool_schemas=tool_registry.get_schemas(tools2),
        scout_report_text="[PLAN]\nturn two plan",
        turn_user_msg_id=turn2,
    )

    assert json.dumps(first.tools, sort_keys=False) == json.dumps(second.tools, sort_keys=False)
    assert first.messages[0] == second.messages[0]

    # The first difference is the turn briefing that followed turn 1's ask.
    diff = next(i for i, (a, b) in enumerate(zip(first.messages, second.messages)) if a != b)
    assert diff >= 1
    assert first.messages[diff]["content"].startswith("[TURN BRIEFING")
    assert all(a == b for a, b in zip(first.messages[:diff], second.messages[:diff]))
