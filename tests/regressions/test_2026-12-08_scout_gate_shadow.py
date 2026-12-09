"""2026-12-08 scout review, Phase 1 step A: the memory gate in shadow mode.

A small separate call on the scout model decides none|recall|plan for a
typed later-turn message and writes the search query. In shadow mode it
starts only after the main call has, never touches the session's prompt,
and logs its decision with the top hits for its query and for the raw
message, so the two can be compared offline.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.memory.format import MemoryEntry
from core.memory.search import SearchResult
from core.scout import gate
from db import models as db


class _Client:
    def __init__(self, reply='{"mode": "recall", "query": "deploy port", "why": "needs infra facts"}', free=True):
        self.reply = reply
        self.free = free
        self.calls: list[dict] = []

    def has_capacity(self, model=""):
        return self.free

    async def chat(self, messages, **kw):
        from core.llm import reasoning
        from core.llm.router import _no_backup

        self.calls.append(
            {"messages": messages, "no_backup": _no_backup.get(), "effort": reasoning.effort_for(kw["model"]), **kw}
        )
        return SimpleNamespace(content=self.reply)


class _Store:
    def __init__(self):
        self.calls = []

    def search(self, query, limit=10, _track_hits=True, **kw):
        self.calls.append({"query": query, "_track_hits": _track_hits})
        return [
            SearchResult(
                entry=MemoryEntry(file_name="pernix.infra", content=query, epoch=i), score=3.0 - i, source="bm25"
            )
            for i in range(5)
        ]


@pytest.fixture
def env(monkeypatch):
    client = _Client()
    store = _Store()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": False)
    # One local model for every role, as on the reference box. (A separate
    # Background model takes reasoning_effort_background instead.)
    monkeypatch.setattr("config.settings.background_model", "")
    monkeypatch.setattr("config.settings.llm_model", "local-small")
    return SimpleNamespace(client=client, store=store)


@pytest.mark.parametrize(
    "text,mode,query",
    [
        ('{"mode": "none", "query": "x", "why": "chat"}', "none", ""),
        ('```json\n{"mode": "recall", "query": "a b", "why": "w"}\n```', "recall", "a b"),
        ('Sure: {"mode": "plan", "query": "new task", "why": "w"} done', "plan", "new task"),
        ('{"need_memory": true, "query": "q", "why": "w"}', "recall", "q"),
        ('{"need_memory": false, "query": "", "why": "w"}', "none", ""),
    ],
)
def test_the_reply_parse_is_tolerant(text, mode, query):
    parsed = gate.parse_gate_reply(text)
    assert parsed["mode"] == mode and parsed["query"] == query


@pytest.mark.parametrize("text", ["", "no json here", '{"mode": "maybe"}', "[1, 2]"])
def test_an_unusable_reply_parses_to_none(text):
    assert gate.parse_gate_reply(text) is None


def test_only_typed_later_turns_are_gated(monkeypatch):
    ok = dict(fallback_reason="no_llm")
    assert gate.gate_eligible("what port does it use", **ok)
    assert not gate.gate_eligible("[Worker ab notification]\nx", **ok)
    assert not gate.gate_eligible("[goal continuation 1/3] go", **ok)
    assert not gate.gate_eligible("q", fallback_reason="no_llm", goal_continuation=True)
    assert not gate.gate_eligible("q", fallback_reason="no_llm", reused_prior=True)
    assert not gate.gate_eligible("q", fallback_reason="no_llm", is_retry=True)
    assert not gate.gate_eligible("q", fallback_reason="no_llm", session_type="worker")
    assert not gate.gate_eligible("q", fallback_reason="no_llm", incognito=True)
    assert not gate.gate_eligible("q", fallback_reason=None)  # the turn-1 LLM scout
    monkeypatch.setattr("config.settings.scout_gate_mode", "off")
    assert not gate.gate_eligible("what port", **ok)


def test_the_mode_setting_defaults_to_live(monkeypatch):
    # Default moved shadow -> live with the live gate (2026-12-08).
    from config import Settings

    assert Settings().scout_gate_mode == "live"
    monkeypatch.setattr("config.settings.scout_gate_mode", "shadow")
    assert gate.gate_mode() == "shadow"
    monkeypatch.setattr("config.settings.scout_gate_mode", "bogus")
    assert gate.gate_mode() == "live"


def test_the_gate_waits_for_the_main_call_then_logs_both_hit_lists(env):
    sid = db.create_session()
    db.add_message(sid, "user", "earlier question")
    db.add_message(sid, "assistant", "earlier answer")
    uid = db.add_message(sid, "user", "and the port?")

    async def main():
        started = asyncio.Event()
        task = asyncio.create_task(gate.run_gate_shadow(sid, "and the port?", uid, started))
        await asyncio.sleep(0.05)
        assert env.client.calls == []  # nothing before the main call starts
        started.set()
        return await task

    row = asyncio.run(main())
    assert row["status"] == "ok" and row["mode"] == "recall" and row["query"] == "deploy port"
    call = env.client.calls[0]
    assert call["no_backup"] is True
    assert call["temperature"] == 1.0
    assert call["effort"] == "low"
    assert call["model"] == "local-small"
    assert call["messages"][0]["content"] == gate.GATE_SYSTEM_PROMPT
    assert "earlier answer" in call["messages"][1]["content"]
    assert all(c["_track_hits"] is False for c in env.store.calls)
    logged = db.scout_gate_shadow_rows(sid)
    assert len(logged) == 1
    import json

    assert len(json.loads(logged[0]["gate_hits"])) == 3
    assert len(json.loads(logged[0]["raw_hits"])) == 3
    assert json.loads(logged[0]["raw_hits"])[0]["key"] == "pernix.infra@0"


def test_no_free_stream_logs_skipped_busy(env):
    env.client.free = False
    sid = db.create_session()
    started = asyncio.Event()
    started.set()
    row = asyncio.run(gate.run_gate_shadow(sid, "q", None, started))
    assert row["status"] == "skipped: busy"
    assert env.client.calls == []
    assert db.scout_gate_shadow_rows(sid)[0]["status"] == "skipped: busy"


def test_a_paid_scout_model_is_never_called(env, monkeypatch):
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": True)
    sid = db.create_session()
    started = asyncio.Event()
    started.set()
    row = asyncio.run(gate.run_gate_shadow(sid, "q", None, started))
    assert row["status"] == "skipped: paid model"
    assert env.client.calls == []


def test_a_fenced_reply_is_logged_and_none_runs_no_query_search(env):
    env.client.reply = '```json\n{"mode": "none", "query": "", "why": "small talk"}\n```'
    sid = db.create_session()
    started = asyncio.Event()
    started.set()
    row = asyncio.run(gate.run_gate_shadow(sid, "how are you", None, started))
    assert row["mode"] == "none" and row["gate_hits"] == []
    assert len(row["raw_hits"]) == 3


def test_the_agent_marks_the_main_call_started():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "core/agent.py").read_text()
    i = src.index('_main_started = getattr(session, "main_call_started", None)')
    j = src.index("outcome = await _stream_unless_corrected(")
    assert i < j


def test_the_setting_is_validated_as_an_enum():
    from api.routers.health import _SETTING_ENUMS

    assert _SETTING_ENUMS["scout_gate_mode"] == ("off", "shadow", "live")
