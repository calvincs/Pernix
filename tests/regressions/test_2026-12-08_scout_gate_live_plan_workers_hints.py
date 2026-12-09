"""2026-12-08 scout review, Phases 1B-4.

1B: the memory gate runs live before the later-turn briefing (5 s deadline,
    waits for a stream): none -> no memory block unless one hit is very
    strong; recall -> recall with the gate's query; timeout / parse failure
    -> the Phase 0 rules. Every call is logged with run mode, path, fallback.
2:  plan -> a mini-scout writes <=150 words of sourced facts and one
    approach line; late plans join at the next round boundary as an
    injected harness row. A greeting on turn 1 no longer spends the
    session's one LLM scout.
3:  narrow worker kinds get the model-free report (setting, default off).
4:  a tool call naming a host or command with an unseen lesson gets one
    hint line; large reads point to rlm_process; installs to a skill.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.memory.format import MemoryEntry
from core.memory.search import SearchResult
from core.scout import gate, hints, runner
from core.scout import plan as plan_mod
from core.scout.report import ScoutReport, SessionBrief
from db import models as db


def _hit(file_name, epoch, score, content, entry_type="fact"):
    e = MemoryEntry(file_name=file_name, content=content, epoch=epoch)
    try:
        e.entry_type = entry_type
    except Exception:
        pass
    return SearchResult(entry=e, score=score, source="bm25")


class _Store:
    def __init__(self, results=None):
        self.results = results or []
        self.queries: list[str] = []

    def search(self, query, limit=10, _track_hits=True, **kw):
        self.queries.append(query)
        return list(self.results)[:limit]

    def search_lessons(self, query, limit=5, _track_hits=True, **kw):
        return []


class _Client:
    def __init__(self, reply, free=True, delay=0.0):
        self.reply, self.free, self.delay = reply, free, delay
        self.calls: list[dict] = []

    def has_capacity(self, model=""):
        return self.free() if callable(self.free) else self.free

    async def chat(self, messages, **kw):
        from core.llm.router import _no_backup

        self.calls.append({"messages": messages, "no_backup": _no_backup.get(), **kw})
        if self.delay:
            await asyncio.sleep(self.delay)
        return SimpleNamespace(content=self.reply)


@pytest.fixture
def env(monkeypatch):
    store = _Store([_hit("pernix.infra", 1, 4.0, "Zephyr listens on port 7443."), _hit("pernix.misc", 2, 1.5, "x y")])
    client = _Client('{"mode": "recall", "query": "zephyr port", "why": "infra fact"}')
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: client)
    monkeypatch.setattr("core.llm.pricing.is_paid", lambda model, provider="": False)
    monkeypatch.setattr("config.settings.scout_first_turn_only", True)
    monkeypatch.setattr("config.settings.scout_gate_mode", "live")
    monkeypatch.setattr("config.settings.background_model", "")
    monkeypatch.setattr("config.settings.llm_model", "local-small")
    return SimpleNamespace(store=store, client=client)


def _session():
    sid = db.create_session()
    db.add_message(sid, "scout", '{"type": "scout.done", "from_fallback": false}')
    uid = db.add_message(sid, "user", "what port again?")
    return sid, uid


def _plan(sid, uid, message="what port again?"):
    brief = SessionBrief(session_id=sid, turn_count=3)
    return asyncio.run(runner._quick_plan(sid, message, brief, gate_ctx={"turn_user_msg_id": uid}))


# Phase 1 step B ------------------------------------------------------------


def test_recall_uses_the_gate_query_and_logs_a_live_row(env):
    sid, uid = _session()
    rep = _plan(sid, uid)
    assert env.store.queries[0] == "zephyr port"
    assert "7443" in rep.memory_context
    assert rep.gate["path"] == "recall" and rep.gate["query"] == "zephyr port" and rep.gate["entries"] == 2
    row = db.scout_gate_shadow_rows(sid)[-1]
    assert (row["run_mode"], row["path"], row["fallback"]) == ("live", "recall", "")
    assert env.client.calls[0]["no_backup"] is True
    assert env.client.calls[0]["messages"][0]["content"] == gate.GATE_SYSTEM_PROMPT


def test_none_drops_weak_memory_but_keeps_one_very_strong_hit(env):
    env.client.reply = '{"mode": "none", "query": "", "why": "small talk"}'
    sid, uid = _session()
    rep = _plan(sid, uid)
    assert "7443" in rep.memory_context and "x y" not in rep.memory_context  # 4.0 >= 3.0
    env.store.results = [_hit("pernix.misc", 3, 2.9, "weak")]
    sid2, uid2 = _session()
    assert _plan(sid2, uid2).memory_context == ""


def test_parse_failure_falls_back_to_phase0(env):
    env.client.reply = "no idea"
    sid, uid = _session()
    rep = _plan(sid, uid)
    assert env.store.queries[0] == "what port again?"
    assert rep.gate["path"] == "phase0" and rep.gate["fallback"] == "parse_error"
    assert db.scout_gate_shadow_rows(sid)[-1]["fallback"] == "parse_error"


def test_a_timeout_falls_back_to_phase0(env, monkeypatch):
    monkeypatch.setattr(gate, "GATE_LIVE_DEADLINE_S", 0.1)
    env.client.delay = 0.5
    sid, uid = _session()
    rep = _plan(sid, uid)
    assert rep.gate["fallback"] == "timeout" and env.store.queries[0] == "what port again?"


def test_a_busy_box_waits_for_a_stream_inside_the_deadline(env):
    n = {"c": 0}

    def free():
        n["c"] += 1
        return n["c"] > 15  # ~0.75 s of polling, past the old 0.5 s wait

    env.client.free = free
    sid, uid = _session()
    assert _plan(sid, uid).gate["path"] == "recall"


def test_the_shadow_task_does_not_start_in_live_mode(env, monkeypatch):
    from sessions.manager import SessionManager

    spawned = []
    mgr = SessionManager.__new__(SessionManager)
    mgr._spawn_detached = lambda coro, name: (spawned.append(name), coro.close())
    sess = SimpleNamespace(session_id=db.create_session(), current_turn_user_msg_id=None, main_call_started=None)
    rep = ScoutReport(from_fallback=True, fallback_reason="no_llm")
    mgr._maybe_start_gate_shadow(sess, "what port", rep, reused_prior=False, is_retry=False)
    assert spawned == []


def test_the_event_carries_the_gate_fields():
    from sessions.manager import _gate_event

    ev = _gate_event({"run_mode": "live", "path": "recall", "query": "q", "why": "w", "entries": 2, "x": 1})
    assert ev == {"run_mode": "live", "path": "recall", "query": "q", "why": "w", "entries": 2}
    assert _gate_event(None) == {}


def test_the_ui_says_it_in_plain_words():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "static/js/app.js").read_text()
    for words in ("no memory needed", "recalled ", "new plan"):
        assert words in src


# Phase 2 -------------------------------------------------------------------


def test_plan_mode_writes_a_capped_sourced_plan(env, monkeypatch):
    env.client.reply = '{"mode": "plan", "query": "zephyr deploy", "why": "new task"}'
    sid, uid = _session()
    replies = iter([None])

    async def fake_build(session_id, message, query):
        next(replies)
        return {
            "status": "ok",
            "text": "Zephyr uses 7443 [pernix.infra]\nApproach: check the port first.",
            "delivered": [{"entry_key": "pernix.infra@1", "score": 4.0, "channel": "plan", "content": "z"}],
            "skill": "",
            "extra_tools": ["ssh_exec"],
        }

    monkeypatch.setattr(plan_mod, "build_plan", fake_build)
    rep = _plan(sid, uid)
    assert rep.scout_plan.startswith("Zephyr uses 7443") and rep.memory_context == ""
    assert "ssh_exec" in rep.extra_tools and "[SCOUT PLAN" in rep.to_system_prompt_section()
    assert rep.gate["plan"] == "ok"
    assert [d["channel"] for d in rep.delivered] == ["plan"]


def test_a_late_plan_is_parked_then_delivered_as_an_injected_row(env, monkeypatch):
    env.client.reply = '{"mode": "plan", "query": "zephyr deploy", "why": "new task"}'
    monkeypatch.setattr(plan_mod, "PLAN_BLOCK_S", 0.05)
    sid, uid = _session()

    async def slow(session_id, message, query):
        await asyncio.sleep(0.2)
        return {"status": "ok", "text": "Fact [pernix.infra]\nApproach: go.", "delivered": []}

    monkeypatch.setattr(plan_mod, "build_plan", slow)

    async def main():
        rep = await runner._quick_plan(
            sid, "what port again?", SessionBrief(session_id=sid, turn_count=3), gate_ctx={"turn_user_msg_id": uid}
        )
        assert rep.gate["plan"] == "late" and "7443" in rep.memory_context
        assert plan_mod.deliver_late_plan(sid, uid) is False  # not ready yet
        await asyncio.sleep(0.3)
        return plan_mod.deliver_late_plan(sid, uid)

    assert asyncio.run(main()) is True
    row = db.get_messages(sid, last=1)[-1]
    meta = json.loads(row["metadata"])
    assert row["role"] == "user" and meta["injected"] is True and meta["parent_user_msg_id"] == uid
    assert row["content"].startswith(plan_mod.LATE_NOTE_PREFIX)
    assert row["content"].startswith(runner._HARNESS_MESSAGE_PREFIXES)


def test_a_late_plan_for_another_turn_is_dropped():
    async def main():
        t = asyncio.create_task(asyncio.sleep(0, result={"status": "ok", "text": "x"}))
        await t
        plan_mod.park_late_plan("s-late", t, 1)
        return plan_mod.take_late_plan("s-late", 2)

    assert asyncio.run(main()) is None


def test_cap_words_keeps_the_approach_line():
    text = " ".join(["w"] * 300) + "\nApproach: do it."
    out = plan_mod.cap_words(text)
    assert len(out.split()) <= plan_mod.PLAN_MAX_WORDS + 1 and out.endswith("Approach: do it.")


def test_the_plan_prompt_has_a_relevance_rule_and_no_category_filter(env):
    # Owner change: no health/finance ban; relevance decides.
    assert "only facts this message needs" in plan_mod.PLAN_SYSTEM_PROMPT
    assert "health" not in plan_mod.PLAN_SYSTEM_PROMPT.lower()
    env.store.results = [_hit("user.health", 5, 5.0, "MTHFR"), _hit("pernix.infra", 1, 4.0, "port 7443")]
    m = plan_mod.gather_material("s-x", "plan the deploy", "deploy")
    assert [h[1] for h in m["hits"]] == ["user.health", "pernix.infra"]


def _turn_one(env, monkeypatch, reply, message="hey, how are you doing today?"):
    """An unscouted session's typed turn: the gate decides before the LLM scout."""
    env.client.reply = reply
    called = []

    async def llm(*a, **k):
        called.append(1)
        return ScoutReport(approach_guidance="plan", scout_model="m")

    monkeypatch.setattr(runner, "_run_scout_llm", llm)
    monkeypatch.setattr(runner, "_validate_report", lambda r, *a, **k: r)
    monkeypatch.setattr("config.settings.scout_enabled", True)
    sid = db.create_session()
    uid = db.add_message(sid, "user", message)
    brief = SessionBrief(session_id=sid, turn_count=1)
    rep = asyncio.run(runner._run_scout_core(sid, message, brief, gate_ctx={"turn_user_msg_id": uid}))
    return sid, rep, called


def test_turn_one_small_talk_keeps_the_llm_scout_for_later(env, monkeypatch):
    sid, rep, called = _turn_one(env, monkeypatch, '{"mode": "none", "query": "", "why": "greeting"}')
    assert called == [] and rep.from_fallback and rep.fallback_reason == "no_llm"
    assert rep.gate["path"] == "none"
    assert not db.session_has_llm_scout(sid)
    row = db.scout_gate_shadow_rows(sid)[-1]
    assert (row["run_mode"], row["path"]) == ("live", "none")


@pytest.mark.parametrize(
    "reply", ['{"mode": "recall", "query": "deploy", "why": "task"}', '{"mode": "plan", "query": "x", "why": "w"}']
)
def test_a_real_task_runs_the_full_scout(env, monkeypatch, reply):
    _, rep, called = _turn_one(env, monkeypatch, reply, "deploy the zephyr service to the lab box")
    assert called and not rep.from_fallback


def test_a_gate_failure_on_turn_one_runs_the_full_scout(env, monkeypatch):
    sid, rep, called = _turn_one(env, monkeypatch, "not json")
    assert called and db.scout_gate_shadow_rows(sid)[-1]["fallback"] == "parse_error"


def test_the_small_talk_word_list_is_gone():
    assert not hasattr(runner, "is_small_talk")


# Phase 3 -------------------------------------------------------------------


def test_narrow_workers_get_the_model_free_report_only_when_enabled(env, monkeypatch):
    monkeypatch.setattr(runner, "is_narrow_worker", lambda sid: True)
    called = []

    async def llm(*a, **k):
        called.append(1)
        raise RuntimeError("no model in tests")

    monkeypatch.setattr(runner, "_run_scout_llm", llm)
    monkeypatch.setattr(runner, "should_bypass_scout", lambda *a, **k: False)
    brief = SessionBrief(session_id="w1", turn_count=0, session_type="worker")
    monkeypatch.setattr("config.settings.scout_workers_quick_plan", True)
    rep = asyncio.run(runner._run_scout_core("w1", "map the parser", brief))
    assert rep.fallback_reason == "narrow_worker" and called == []
    assert "[SCOUT STATUS]" not in rep.to_system_prompt_section()


def test_the_worker_setting_defaults_off():
    from config import Settings

    assert Settings().scout_workers_quick_plan is False
    assert runner.NARROW_WORKER_KINDS == {"explore", "transform", "debug"}


# Phase 4 -------------------------------------------------------------------


@pytest.fixture
def hint_env(monkeypatch):
    lesson = _hit("pernix.lessons", 1700000000, 2.0, "`jq` is not installed; use python -m json.tool", "lesson")
    store = SimpleNamespace(
        get_entry=lambda fn, ep: lesson.entry if (fn, ep) == ("pernix.lessons", 1700000000) else None
    )
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    from core import lessons

    lessons.index_lesson("pernix.lessons", 1700000000, lesson.entry.content)
    monkeypatch.setattr(lessons, "_shown_before", lambda *a: False)
    return lesson


def test_a_command_with_an_unseen_lesson_gets_one_hint_once(hint_env):
    sid = db.create_session()
    first = hints.tool_hint(sid, "bash", {"command": "cat x.json | jq .a"}, "ok")
    assert first.startswith("[harness hint] past lesson on jq")
    assert hints.tool_hint(sid, "bash", {"command": "jq .b y.json"}, "ok") == ""
    rows = db.scout_delivered_keys(sid, ("hint",))
    assert rows == {"pernix.lessons@1700000000"}


def test_a_large_read_points_to_rlm(monkeypatch):
    monkeypatch.setattr("config.settings.rlm_enabled", True)
    reg = SimpleNamespace(exists=lambda n: True, is_disabled=lambda n: False)
    monkeypatch.setattr("core.tools.registry.get_registry", lambda: reg)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: None)
    sid = db.create_session()
    line = hints.tool_hint(sid, "file_read", {"path": "big.log"}, "x" * (hints.LARGE_READ_CHARS + 1))
    assert "rlm_process" in line
    assert hints.tool_hint(sid, "file_read", {"path": "b2"}, "x" * (hints.LARGE_READ_CHARS + 1)) == ""


def test_an_install_points_to_a_matching_skill(monkeypatch):
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: None)
    monkeypatch.setattr(runner, "_keyword_skill_pointer", lambda reg, text: ("python-env", 9.0))
    monkeypatch.setattr("core.skills.registry.get_skill_registry", lambda: object())
    sid = db.create_session()
    assert 'load_skill("python-env")' in hints.tool_hint(sid, "bash", {"command": "pip install numpy"}, "ok")
    assert hints.tool_hint(sid, "bash", {"command": "ls"}, "ok") == ""


def test_the_agent_appends_the_hint_after_the_error_hint():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "core/agent.py").read_text()
    assert src.index("_lessons.error_hint,") < src.index("_scout_hints.tool_hint,")
    assert "_scout_plan.deliver_late_plan" in src


# Owner follow-up: the gate judges short messages too ------------------------


def test_a_short_turn_one_message_reaches_the_gate(env, monkeypatch):
    sid, rep, called = _turn_one(env, monkeypatch, '{"mode": "none", "query": "", "why": "greeting"}', "hi")
    assert called == [] and len(env.client.calls) == 1 and rep.gate["path"] == "none"


def test_without_the_live_gate_a_short_turn_one_is_still_skipped(monkeypatch):
    monkeypatch.setattr("config.settings.scout_enabled", True)
    monkeypatch.setattr("config.settings.scout_first_turn_only", True)
    assert runner.should_bypass_scout("hi", 1, False)
    assert not runner.should_bypass_scout("hi", 1, False, True)


@pytest.mark.parametrize("msg", ["yes", "thanks", "ship today?"])
def test_short_later_turns_go_to_the_gate_and_its_recall_stands(env, msg):
    sid, uid = _session()
    rep = _plan(sid, uid, msg)
    assert len(env.client.calls) == 1
    assert env.store.queries == ["zephyr port"] and "7443" in rep.memory_context


def test_the_bare_ack_rule_applies_only_on_the_fallback_path(env):
    env.client.reply = "garbage"
    sid, uid = _session()
    rep = _plan(sid, uid, "yes")
    assert rep.gate["path"] == "phase0" and env.store.queries == [] and rep.memory_context == ""


def test_a_full_scout_after_a_gate_decision_carries_the_gate_fields(env, monkeypatch):
    env.client.reply = '{"mode": "recall", "query": "deploy", "why": "task"}'

    async def llm(*a, **k):
        return ScoutReport(approach_guidance="plan", scout_model="m")

    monkeypatch.setattr(runner, "_run_scout_llm", llm)
    monkeypatch.setattr(runner, "_validate_report", lambda r, *a, **k: r)
    monkeypatch.setattr("config.settings.scout_enabled", True)
    sid = db.create_session()
    uid = db.add_message(sid, "user", "deploy it")
    rep = asyncio.run(
        runner.run_scout(
            sid, "deploy it", SessionBrief(session_id=sid, turn_count=1), gate_ctx={"turn_user_msg_id": uid}
        )
    )
    assert not rep.from_fallback
    assert rep.gate["full_scout"] is True and rep.gate["path"] == "recall" and rep.gate["why"] == "task"
    from sessions.manager import _gate_event

    assert _gate_event(rep.gate)["full_scout"] is True
