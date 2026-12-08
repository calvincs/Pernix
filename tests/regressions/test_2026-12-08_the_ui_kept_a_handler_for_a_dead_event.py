"""The client kept a handler for an event nothing sends.

stream.budget_exhausted was emitted only when the session clock cut a turn
short. With the clock removed nothing on the server emits it, so the SSE
event list and app.js no longer name it. A goal budget that runs out ends the
turn as budget_exhausted through goal.budget_exceeded, which stays.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _py_sources():
    for top in ("core", "sessions", "api"):
        yield from (ROOT / top).rglob("*.py")


def test_no_server_code_emits_the_event():
    hits = [str(p.relative_to(ROOT)) for p in _py_sources() if "stream.budget_exhausted" in p.read_text("utf-8")]
    assert hits == []


def test_the_client_does_not_listen_for_it():
    for rel in ("static/js/sse.js", "static/js/app.js"):
        assert "'stream.budget_exhausted'" not in (ROOT / rel).read_text("utf-8")


def test_the_goal_budget_event_is_still_emitted_and_heard():
    agent = (ROOT / "core/agent.py").read_text("utf-8")
    assert '"goal.budget_exceeded"' in agent
    assert "'goal.budget_exceeded'" in (ROOT / "static/js/sse.js").read_text("utf-8")


def test_the_termination_reason_names_goal_budgets():
    from sessions import state_v2 as sv2

    assert sv2.TerminationReason.BUDGET_EXHAUSTED.value == "budget_exhausted"
    line = next(
        ln for ln in (ROOT / "sessions/state_v2.py").read_text("utf-8").splitlines() if "BUDGET_EXHAUSTED =" in ln
    )
    assert "goal budget" in line and "session" not in line
