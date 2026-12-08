"""Regression — 2026-12-07, a scout queued for a slot fell back to the Backup model.

asyncio.wait_for(_run_scout_llm(...), timeout=scout_timeout) started its
clock before the local slot was granted. With every slot busy, the scout
"timed out" without the model ever running, and the timeout branch ran the
scout again on settings.fallback_model — a paid model the owner never chose.

Now scout_timeout counts model time only, a long queue returns the
deterministic report (fallback_reason "slot_wait"), and the Backup-model
attempt is gone entirely: the harness never switches models on its own,
not even after a real hang.
"""

from __future__ import annotations

import asyncio

import pytest

from core.llm.semaphore import PRIORITY_WORKER, SessionAwareLLMScheduler
from core.scout import runner
from core.scout.report import ScoutReport
from db import models as db

BACKUP = "backup/paid-model"


@pytest.fixture
def scout_env(monkeypatch):
    monkeypatch.setattr("config.settings.scout_enabled", True)
    monkeypatch.setattr("config.settings.scout_first_turn_only", False)
    monkeypatch.setattr("config.settings.scout_retry_on_empty_approach", False)
    monkeypatch.setattr("config.settings.scout_timeout", 0.3)
    monkeypatch.setattr("config.settings.fallback_model", BACKUP)
    monkeypatch.setattr("config.settings.auto_backup_failover", True)
    monkeypatch.setattr("config.settings.background_model", "local/primary")
    monkeypatch.setattr(runner, "should_bypass_scout", lambda *a, **k: False)
    monkeypatch.setattr(runner, "_validate_report", lambda report, sid, msg: report)
    sem = SessionAwareLLMScheduler(max_concurrent=1)
    calls: list[str] = []
    state = {"model_s": 0.05}

    async def fake_llm(message, brief, **kwargs):
        calls.append(kwargs.get("model_override") or "primary")
        await sem.acquire(session_id="scout", session_created_at=1.0, priority=PRIORITY_WORKER)
        try:
            await asyncio.sleep(state["model_s"])
        finally:
            sem.release()
        return ScoutReport(approach_guidance="read the file, then answer")

    monkeypatch.setattr(runner, "_run_scout_llm", fake_llm)
    sid = db.create_session(title="scout slot wait")
    return sid, sem, calls, state


async def _hold(sem, seconds):
    await sem.acquire(session_id="other", session_created_at=0.0, priority=PRIORITY_WORKER)
    await asyncio.sleep(seconds)
    sem.release()


async def test_queue_time_longer_than_scout_timeout_still_completes(scout_env):
    sid, sem, calls, _ = scout_env
    holder = asyncio.create_task(_hold(sem, 0.6))  # scout_timeout + more
    await asyncio.sleep(0)
    report = await runner._run_scout_core(sid, "summarise the design notes in the project folder")
    await holder
    assert not report.from_fallback
    assert report.approach_guidance
    assert calls == ["primary"]


async def test_slot_never_granted_returns_deterministic_report(scout_env, monkeypatch):
    sid, sem, calls, _ = scout_env
    monkeypatch.setattr(runner, "_SCOUT_MAX_SLOT_WAIT_S", 0.3)
    await sem.acquire(session_id="other", session_created_at=0.0)
    report = await runner._run_scout_core(sid, "summarise the design notes in the project folder")
    sem.release()
    assert report.from_fallback
    assert report.fallback_reason == "slot_wait"
    assert BACKUP not in calls
    assert calls == ["primary"]


async def test_real_model_hang_does_not_call_the_backup_model(scout_env):
    sid, sem, calls, state = scout_env
    state["model_s"] = 5.0
    report = await runner._run_scout_core(sid, "summarise the design notes in the project folder")
    assert report.from_fallback
    assert BACKUP not in calls
    assert calls == ["primary"]
