"""The RLM queue credit is capped at an hour.

The run clock credited queue time up to twice the budget, so a 3,600 s run
could last three hours, and the tool's dispatch timeout and description
each computed that figure on their own. The credit is now
min(budget * 2, 3,600 s): a 900 s run still gets 1,800 s of credit, a
3,600 s run gets 3,600 s (two hours in all). One function gives the
ceiling to the engine, the dispatch timeout and the description.
"""

import pytest

from config import settings
from core.extensions.rlm import engine
from core.extensions.rlm.engine import RunClock, hard_ceiling_seconds
from core.tools.registry import ToolRegistry


@pytest.fixture
def clock(monkeypatch):
    t = {"t": 1_000.0}
    monkeypatch.setattr(engine.time, "monotonic", lambda: t["t"])
    return t


def test_a_short_budget_is_not_bound_by_the_cap():
    assert hard_ceiling_seconds(900) == 900 + 1800


def test_a_one_hour_budget_lasts_two_hours_at_most(clock):
    assert hard_ceiling_seconds(3600) == 7200
    run = RunClock(3600.0)
    run.start()
    m = run.new_meter()
    run.track(m)
    m.begin()
    clock["t"] += 50_000  # queued far past any credit
    assert run.deadline() == run.hard_deadline() == pytest.approx(1_000.0 + 7_200.0)


def test_the_cap_is_read_at_call_time(monkeypatch):
    monkeypatch.setattr(engine, "_SLOT_CREDIT_MAX_S", 100.0)
    assert hard_ceiling_seconds(3600) == 3700


def test_dispatch_timeout_and_description_use_the_same_ceiling(monkeypatch):
    from core.extensions.rlm import register

    monkeypatch.setattr(settings, "rlm_enabled", True)
    monkeypatch.setattr(settings, "rlm_timeout_seconds", 3600)
    reg = ToolRegistry()
    register(reg)
    tool = reg.get("rlm_process")
    assert tool.current_timeout() == 7200 + 60
    assert "up to 7200s in all" in tool.description
