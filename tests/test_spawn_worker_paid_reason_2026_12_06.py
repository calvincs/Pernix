"""spawn_worker on a paid model needs a reason the routing policy accepts.

A parent spent real money by spawning workers on a paid model with no reason
beyond "stronger". Now a paid model needs model_reason, checked by
core.llm.routing_policy.check_worker_model before any session exists. The
check is skipped for a local model, with the setting off, and when the policy
module is not installed.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

import core.extensions.orchestration as orch
import core.llm
from config import settings
from db import models as db
from sessions import state_v2 as sv2
from sessions.manager import SessionManager
from sessions.state_v2 import _set_state

PAID = "vendor/big-model"


@pytest.fixture
def mgr(monkeypatch):
    fresh = SessionManager()
    monkeypatch.setattr("sessions.manager._manager", fresh)
    monkeypatch.setattr("sessions.manager.get_manager", lambda: fresh)
    monkeypatch.setattr(settings, "goals_enabled", False)

    async def run_agent_safe(session, message, system_prompt, **kwargs):
        return None

    fresh._run_agent_safe = run_agent_safe
    fresh.set_agent_runner(run_agent_safe)
    return fresh


@pytest.fixture
def policy(monkeypatch):
    """A fake routing policy that accepts only reason 'capability'."""
    calls: list[tuple] = []

    def check_worker_model(model, reason, parent_session_id, task_text):
        calls.append((model, reason, parent_session_id, task_text))
        if reason == "capability":
            return True, ""
        return False, "Paid models need a reason. Cheapest capable: vendor/small ($0.10 in / $0.40 out per 1M)."

    fake = types.ModuleType("core.llm.routing_policy")
    fake.check_worker_model = check_worker_model
    monkeypatch.setitem(sys.modules, "core.llm.routing_policy", fake)
    # `from core.llm import routing_policy` reads the package attribute once
    # the real module is loaded, so swap that too.
    monkeypatch.setattr(core.llm, "routing_policy", fake, raising=False)
    monkeypatch.setattr(orch, "_worker_model_is_paid", lambda model: model == PAID)
    return calls


def _parent(mgr) -> str:
    pid = mgr.create_session(title="P")
    _set_state(mgr.get(pid), sv2.S.PROCESSING)
    return pid


def _children(parent_id: str) -> list[str]:
    return list(db.worker_child_ids(parent_id))


async def _spawn(parent_id: str, **kwargs) -> str:
    ctx = {"session_id": parent_id, "_loop": asyncio.get_running_loop()}
    return await asyncio.to_thread(orch.spawn_worker, "read the chart", _context=ctx, **kwargs)


async def test_paid_model_without_reason_is_refused_before_any_session(mgr, policy):
    pid = _parent(mgr)
    out = await _spawn(pid, model=PAID)
    assert out.startswith("Error: worker not spawned."), out
    assert "Cheapest capable: vendor/small" in out
    assert _children(pid) == []
    assert policy and policy[0][0] == PAID and policy[0][1] == ""


async def test_paid_model_with_an_accepted_reason_spawns(mgr, policy):
    pid = _parent(mgr)
    out = await _spawn(pid, model=PAID, model_reason="capability")
    assert out.startswith("Worker spawned:"), out
    assert f"on {PAID}" in out
    assert len(_children(pid)) == 1
    assert policy[0][1:] == ("capability", pid, "read the chart")


async def test_local_model_is_not_checked(mgr, policy):
    pid = _parent(mgr)
    out = await _spawn(pid, model="local/model")
    assert out.startswith("Worker spawned:"), out
    assert policy == []


async def test_setting_off_skips_the_check(mgr, policy, monkeypatch):
    monkeypatch.setattr(settings, "paid_worker_requires_reason", False, raising=False)
    pid = _parent(mgr)
    out = await _spawn(pid, model=PAID)
    assert out.startswith("Worker spawned:"), out
    assert policy == []


async def test_missing_policy_module_skips_the_check(mgr, monkeypatch):
    monkeypatch.setitem(sys.modules, "core.llm.routing_policy", None)  # import raises ImportError
    monkeypatch.delattr(core.llm, "routing_policy", raising=False)
    monkeypatch.setattr(orch, "_worker_model_is_paid", lambda model: True)
    pid = _parent(mgr)
    out = await _spawn(pid, model=PAID)
    assert out.startswith("Worker spawned:"), out


async def test_the_spawn_line_carries_the_price_when_known(mgr, policy, monkeypatch):
    fake = types.ModuleType("core.llm.pricing")
    fake.price_for = lambda model: {"in": 3.0, "out": 15.0}
    monkeypatch.setitem(sys.modules, "core.llm.pricing", fake)
    pid = _parent(mgr)
    out = await _spawn(pid, model=PAID, model_reason="capability")
    assert f"on {PAID} ($3.00 in / $15.00 out per 1M tokens)" in out, out


def test_the_schema_offers_model_reason():
    seen = {}

    class _Reg:
        def register(self, **kw):
            seen[kw["name"]] = kw

    orch.register(_Reg())
    props = seen["spawn_worker"]["parameters"]["properties"]
    assert props["model_reason"]["enum"] == ["", "capability", "stuck", "user_request"]


def test_paid_status_is_none_for_a_model_nothing_knows(monkeypatch):
    from core.llm import pricing

    monkeypatch.setattr(pricing, "_known_info", lambda m: None)
    monkeypatch.setattr(pricing, "_tags_entry", lambda m: {})
    assert pricing.paid_status("qwen3:test") is None
    assert orch._worker_model_is_paid("qwen3:test") is False
