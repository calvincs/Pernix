"""Tests for scout agent pattern."""

from config import settings
from core.scout.report import ScoutReport, SessionBrief
from core.scout.runner import (
    _build_fallback_report,
    _is_degenerate_report,
    _parse_scout_response,
    _validate_report,
    should_bypass_scout,
)


def test_session_brief():
    brief = SessionBrief(
        session_id="abc123",
        title="Test Session",
        turn_count=3,
        tools_used_recently=["bash", "file_write"],
    )
    text = brief.to_prompt_text()
    assert "Test Session" in text
    assert "bash" in text


def test_scout_report_to_prompt():
    report = ScoutReport(
        identity="Be helpful",
        rules="Test code",
        memory_context="Found: FTS5 works",
        recommended_tools=["bash", "file_write"],
        approach_guidance="Start with research",
    )
    section = report.to_system_prompt_section()
    # identity/rules render via the compiler's directives block now — never here.
    assert "[IDENTITY]" not in section
    assert "[RULES]" not in section
    assert "[RELEVANT MEMORY]" in section
    assert "[APPROACH]" in section


def test_bypass_logic():
    assert should_bypass_scout("ok", turn_count=5) is True
    assert should_bypass_scout("/help", turn_count=0) is True
    # An eval retry no longer re-prompts with "## Evaluation Feedback" as the
    # message — the feedback rides the retry directive on the scout report, so
    # the bypass branch that matched that prefix was removed with the design.
    assert should_bypass_scout("## Evaluation Feedback", turn_count=0) is False
    assert should_bypass_scout("[Context was reset...", turn_count=0) is True
    assert should_bypass_scout("Build me a todo app", turn_count=0) is False
    assert should_bypass_scout("Search the web for Python docs", turn_count=0) is False


def test_bypass_conversational_followups():
    """Conversational confirmations in active sessions skip scout — the
    prior turn's scout already mapped the task."""
    assert should_bypass_scout("yes please go ahead and do that", turn_count=3) is True
    assert should_bypass_scout("ok sounds good, continue", turn_count=2) is True
    assert should_bypass_scout("thanks, that looks perfect", turn_count=4) is True
    # First turn never gets the conversational bypass
    assert should_bypass_scout("yes please go ahead and do that", turn_count=0) is False
    # A URL means new work even with a conversational opener
    assert should_bypass_scout("ok now fetch https://example.com/data", turn_count=3) is False
    # Non-conversational short tasks still scout
    assert should_bypass_scout("delete all my cron jobs now", turn_count=3) is False


def test_parse_valid_json():
    report = _parse_scout_response('{"recommended_tools": ["bash"], "approach_guidance": "test"}')
    assert "bash" in report.recommended_tools
    assert report.approach_guidance == "test"


def test_parse_json_with_fences():
    text = '```json\n{"recommended_tools": ["file_write"]}\n```'
    report = _parse_scout_response(text)
    assert "file_write" in report.recommended_tools


def test_parse_json_embedded_in_reasoning():
    text = """Thinking about what tools are needed...
After analysis, here is my response:
{"recommended_tools": ["bash", "file_read"], "tool_rationale": "needs shell access"}
That should cover it."""
    report = _parse_scout_response(text)
    assert "bash" in report.recommended_tools


def test_parse_json_with_trailing_comma():
    text = '{"recommended_tools": ["bash", "file_read",], "rules": "test",}'
    report = _parse_scout_response(text)
    assert len(report.recommended_tools) == 2


def test_parse_empty_response():
    report = _parse_scout_response("")
    assert report.recommended_tools == []


def test_validate_strips_hallucinated_tools():
    from core.tools.builtin import load_builtin_tools
    from core.tools.registry import get_registry

    reg = get_registry()
    load_builtin_tools(reg)
    reg.rebuild_index()

    report = ScoutReport(recommended_tools=["bash", "file_read", "NONEXISTENT_TOOL", "fake_tool"])
    validated = _validate_report(report)
    assert "NONEXISTENT_TOOL" not in validated.recommended_tools
    assert "fake_tool" not in validated.recommended_tools
    assert "bash" in validated.recommended_tools
    # Core minimum always present
    assert "discover_tools" in validated.recommended_tools
    assert "recall" in validated.recommended_tools


def test_fallback_report():
    brief = SessionBrief(
        session_id="test",
        tools_used_recently=["bash", "file_read"],
    )
    report = _build_fallback_report("Build something", brief)
    assert report.from_fallback is True
    assert len(report.recommended_tools) >= 6
    # Recently used tools should be included
    assert "bash" in report.recommended_tools


def test_fallback_includes_grep():
    brief = SessionBrief(session_id="test")
    report = _build_fallback_report("Search files for config", brief)
    assert "grep" in report.recommended_tools


def test_fallback_drops_stale_recent_tools():
    """Recently-used names read back from history may no longer be registered."""
    brief = SessionBrief(session_id="test", tools_used_recently=["bash", "tool_that_was_removed"])
    report = _build_fallback_report("Do the thing", brief)
    assert "tool_that_was_removed" not in report.recommended_tools
    assert "bash" in report.recommended_tools


def test_fallback_offers_registered_web_tools():
    """A degraded turn must still be able to reach a page with the built-in
    browser — otherwise the agent concludes it has none and bootstraps its own.
    """
    from core.tools.registry import get_registry

    reg = get_registry()
    reg.register(
        name="browse_web",
        func=lambda url: "",
        description="stub",
        parameters={"type": "object", "properties": {}},
        category="web",
        source="extension",
    )
    reg.rebuild_index()
    try:
        report = _build_fallback_report("Open the page and check it", SessionBrief(session_id="test"))
        assert "browse_web" in report.recommended_tools
    finally:
        reg._tools.pop("browse_web", None)
        reg.rebuild_index()


def test_degenerate_report_detection():
    assert _is_degenerate_report(ScoutReport()) is True
    # from_fallback alone does not make a report degenerate — the deterministic
    # fallback carries real context.
    assert _is_degenerate_report(ScoutReport(approach_guidance="1. Read the file", from_fallback=True)) is False
    # A thin-but-real report is not degenerate either.
    assert _is_degenerate_report(ScoutReport(recommended_tools=["bash"])) is False
    # identity no longer counts as usable scout output — the compiler's
    # directives block delivers it, so scout output never carries it.
    assert _is_degenerate_report(ScoutReport(identity="You are Pernix")) is True


def test_submit_report_schema_dropped_directive_fields():
    """Scout is no longer asked to echo SOUL/RULES/SESSIONS — the compiler
    injects the files whole. 14 fields → 11 for the structured output."""
    from core.scout.runner import _SCOUT_TOOLS

    submit = next(t for t in _SCOUT_TOOLS if t["function"]["name"] == "submit_report")
    props = submit["function"]["parameters"]["properties"]
    for gone in ("identity", "rules", "instructions"):
        assert gone not in props
    assert "approach_guidance" in props and "recommended_tools" in props


def test_extract_report_ignores_echoed_directives():
    """A model that still emits the old fields must not shadow the real files."""
    from core.scout.runner import _extract_report

    report = _extract_report(
        {
            "identity": "I am a re-worded identity",
            "rules": "stale rules",
            "approach_guidance": "1. Do the thing.",
            "recommended_tools": ["bash"],
        }
    )
    assert report.identity == ""
    assert report.rules == ""
    assert report.approach_guidance == "1. Do the thing."


def test_fallback_report_leaves_directives_to_compiler(tmp_path, monkeypatch):
    """Even with the files present, the fallback no longer copies them —
    the compiler delivers them on every turn, fallback or not."""
    monkeypatch.chdir(tmp_path)
    agent_dir = tmp_path / "data" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "SOUL.md").write_text("# Identity\nBe helpful.")
    (agent_dir / "RULES.md").write_text("# Rules\nTest everything.")

    report = _build_fallback_report("Do something", SessionBrief(session_id="test"))
    assert report.identity == ""
    assert report.rules == ""
    assert report.instructions == ""


def test_fallback_report_carries_context_not_a_blank_stub():
    """Regression: an empty ScoutReport strips identity/rules/approach and
    narrows tools to CORE_MINIMUM. The fallback must be strictly richer.
    """
    report = _build_fallback_report("Play the game and debug it", SessionBrief(session_id="test"))
    assert report.approach_guidance.strip()
    assert len(report.recommended_tools) > 0
    assert not _is_degenerate_report(report)


def test_fallback_report_announces_degraded_scout():
    """The agent must be told the tool list is a default, not a curated plan."""
    report = _build_fallback_report("Build something", SessionBrief(session_id="test"))
    section = report.to_system_prompt_section()
    assert "[SCOUT STATUS]" in section
    assert "lookup" in section


def test_bypass_fallback_stays_quiet():
    """A deliberately bypassed turn is not a degradation — no warning."""
    report = _build_fallback_report("thanks", SessionBrief(session_id="test"), reason="bypass")
    assert report.from_fallback is True
    assert "[SCOUT STATUS]" not in report.to_system_prompt_section()


def test_extract_report_ignores_a_stray_used_hints_key():
    """used_hints was retired with the adaptive layer (3.2); a model that
    still emits it must not break report extraction."""
    from core.scout.runner import _extract_report

    report = _extract_report(
        {"recommended_tools": ["bash"], "approach_guidance": "do the thing", "used_hints": ["[old-hint]"]}
    )
    assert report.approach_guidance == "do the thing"
    assert not hasattr(report, "used_hints")


# ---------------------------------------------------------------------------
# 2026-08-28 scout audit fixes
# ---------------------------------------------------------------------------


def test_scout_schema_has_no_adaptive_surface():
    """search_adaptive and the used_hints echo went with the adaptive layer."""
    from core.scout.runner import _SCOUT_TOOLS, SCOUT_SYSTEM_PROMPT

    names = {t["function"]["name"] for t in _SCOUT_TOOLS}
    assert "search_adaptive" not in names
    schema = [t for t in _SCOUT_TOOLS if t["function"]["name"] == "submit_report"][0]
    assert "used_hints" not in schema["function"]["parameters"]["properties"]
    assert schema["function"]["parameters"]["required"] == ["recommended_tools", "approach_guidance"]
    assert "ADAPTIVE" not in SCOUT_SYSTEM_PROMPT and "used_hints" not in SCOUT_SYSTEM_PROMPT


def test_scout_report_carries_rounds_field():
    from core.scout.report import ScoutReport

    assert ScoutReport().scout_rounds == 0
    assert ScoutReport(scout_rounds=3).scout_rounds == 3


def test_cache_is_gone():
    """0 hits in 506 live runs — the report cache was removed outright. This
    pins that no resurrected cache path can hand a retry its failed plan."""
    import core.scout.runner as runner

    for name in ("_cache", "_get_cached", "_put_cache", "_cache_key", "CACHE_TTL"):
        assert not hasattr(runner, name), name


# ---------------------------------------------------------------------------
# Scout structural-gate rule (moved from test_fetch_reliability.py)
# ---------------------------------------------------------------------------


def test_scout_prompt_has_no_gate_rule():
    from core.scout.runner import _scout_system_prompt

    prompt = _scout_system_prompt()
    assert "STRUCTURAL SPECS" not in prompt and "add_gate" not in prompt


def test_scout_prompt_has_live_state_rule():
    # Static rule (always on): stale memories about mutable operational state
    # (worker limits, cron jobs) produced phantom friction in session
    # 1e2806e0d2ea — live tools are the source of truth for such state.
    from core.scout.runner import SCOUT_SYSTEM_PROMPT

    idx = SCOUT_SYSTEM_PROMPT.index("LIVE STATE BEATS MEMORY")
    assert idx < SCOUT_SYSTEM_PROMPT.index("KNOWN FACTS BEAT EMPTY CONFIG")


def test_scout_prompt_stacks_conditional_rules(monkeypatch):
    from core.scout.runner import _scout_system_prompt

    monkeypatch.setattr(settings, "rlm_enabled", True)
    prompt = _scout_system_prompt()
    assert "RECURSIVE ANALYSIS" in prompt
    assert prompt.rstrip().endswith("/no_think")


# ---------------------------------------------------------------------------
# scout_max_rounds (2026-10 surface prune): one planning round by default
# ---------------------------------------------------------------------------

_GOOD_REPORT = {
    "recommended_tools": [],
    "approach_guidance": "1. Read the file.\n2. Count the errors.\n3. Report the count to the user.",
    "task_type": "data_analysis",
}


def _scout_env(monkeypatch, responses, rounds):
    """Drive the real _run_scout_llm loop against scripted LLM responses."""
    from unittest.mock import MagicMock

    from tests.conftest import FakeLLMClient

    fake = FakeLLMClient(responses=responses)
    fake.has_capacity = MagicMock(return_value=True)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: None)
    monkeypatch.setattr("db.models.search_messages_fts", lambda *a, **kw: [])
    monkeypatch.setattr(settings, "background_model", "")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(settings, "scout_max_rounds", rounds)
    return fake


def _resp(content="", tool_calls=None):
    from core.llm.types import ChatResponse, TokenUsage

    return ChatResponse(
        content=content,
        tool_calls=tool_calls,
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="test-model",
        provider="fake",
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def _call(name, args, cid="c1"):
    import json

    from core.llm.types import ToolCall

    return ToolCall(id=cid, name=name, arguments=json.dumps(args))


def _tool_names(tools):
    return [t["function"]["name"] for t in tools or []]


async def test_one_round_offers_only_submit_report_and_returns_a_valid_report(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("submit_report", _GOOD_REPORT)])], rounds=1)

    report = await _run_scout_llm("count the errors in log.txt", SessionBrief(session_id="s", is_fresh=True))

    assert len(fake.calls) == 1
    assert _tool_names(fake.calls[0]["tools"]) == ["submit_report"]
    system = fake.calls[0]["messages"][0]["content"]
    assert "call submit_report now" in system
    assert "PROCEDURE" not in system and "search_post_mortems" not in system
    assert report.scout_rounds == 1
    assert report.from_fallback is False
    assert report.approach_guidance.startswith("1. Read the file.")
    assert report.task_type == "data_analysis"
    assert report.viability == "verified"  # the post-loop self-check ran


async def test_one_round_parses_a_json_text_answer(monkeypatch):
    import json

    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(content=json.dumps(_GOOD_REPORT))], rounds=1)
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert len(fake.calls) == 1
    assert report.from_fallback is False and report.scout_rounds == 1
    assert report.approach_guidance.startswith("1. Read the file.")


async def test_one_round_that_calls_a_search_tool_degrades_instead_of_looping(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("search_memory", {"query": "x"})])], rounds=1)
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    # One round plus one correction (2026-11-23), then the fallback. No loop.
    assert len(fake.calls) == 2
    assert report.from_fallback is True and report.fallback_reason == "degraded"


# --- 2026-11-23: a reply that is not a report gets one correction -------------
# A reasoning model given the one-round scout prompt acted as the agent: it
# called bash, which scout does not offer, or wrote prose about its plan. Each
# miss cost a second full scout and then a call to the backup model.


async def test_submit_only_round_asks_for_the_submit_tool_by_name(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("submit_report", _GOOD_REPORT)])], rounds=1)
    await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert fake.calls[0]["tool_choice"] == {"type": "function", "function": {"name": "submit_report"}}


async def test_search_rounds_do_not_force_a_tool(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("submit_report", _GOOD_REPORT)])], rounds=6)
    await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert fake.calls[0]["tool_choice"] is None


async def test_a_call_to_a_tool_scout_does_not_have_is_corrected_once(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(
        monkeypatch,
        [
            _resp(tool_calls=[_call("bash", {"command": "ls"}, "c1")]),
            _resp(tool_calls=[_call("submit_report", _GOOD_REPORT, "c2")]),
        ],
        rounds=1,
    )
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert len(fake.calls) == 2
    assert report.from_fallback is False
    second = fake.calls[1]["messages"]
    assert second[-2]["tool_calls"][0]["function"]["name"] == "bash"
    assert second[-1]["role"] == "tool" and "submit_report" in second[-1]["content"]
    assert _tool_names(fake.calls[1]["tools"]) == ["submit_report"]


async def test_a_prose_reply_is_corrected_once(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(
        monkeypatch,
        [
            _resp(content="I have enough context. I will submit the report now."),
            _resp(tool_calls=[_call("submit_report", _GOOD_REPORT, "c2")]),
        ],
        rounds=1,
    )
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert len(fake.calls) == 2
    assert report.from_fallback is False
    assert "FORMAT ERROR" in fake.calls[1]["messages"][-1]["content"]


async def test_scout_runs_at_the_background_reasoning_effort(monkeypatch):
    from core.llm import reasoning
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("submit_report", _GOOD_REPORT)])], rounds=1)
    monkeypatch.setattr(settings, "reasoning_effort", "high")
    monkeypatch.setattr(settings, "reasoning_effort_background", "low")
    seen = []
    real = fake.chat

    async def chat(*a, **k):
        seen.append(reasoning.effort_for("test-model"))
        return await real(*a, **k)

    fake.chat = chat
    await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    assert seen == ["low"]


async def test_six_rounds_keep_the_search_tools_and_the_round_budget(monkeypatch):
    """scout_max_rounds=6 is the pre-3.2 behaviour: search first, then submit."""
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(
        monkeypatch,
        [
            _resp(tool_calls=[_call("search_skills", {"query": "logs"}, "c1")]),
            _resp(tool_calls=[_call("submit_report", _GOOD_REPORT, "c2")]),
        ],
        rounds=6,
    )
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))

    assert len(fake.calls) == 2
    first = _tool_names(fake.calls[0]["tools"])
    assert "search_skills" in first and "submit_report" in first
    system = fake.calls[0]["messages"][0]["content"]
    assert "PROCEDURE" in system and "maximum of 6 tool rounds" in system
    assert "by round 5 at the latest" in system
    assert report.scout_rounds == 2 and report.viability == "verified"


async def test_six_rounds_offer_submit_only_on_the_last_round(monkeypatch):
    from core.scout.runner import _run_scout_llm

    fake = _scout_env(monkeypatch, [_resp(tool_calls=[_call("search_skills", {"query": "x"})])], rounds=6)
    report = await _run_scout_llm("count the errors", SessionBrief(session_id="s", is_fresh=True))
    # Six rounds, then one correction (2026-11-23) that also offers submit only.
    assert len(fake.calls) == 7
    assert all("search_skills" in _tool_names(c["tools"]) for c in fake.calls[:5])
    assert _tool_names(fake.calls[5]["tools"]) == ["submit_report"]
    assert _tool_names(fake.calls[6]["tools"]) == ["submit_report"]
    assert report.from_fallback is True and report.scout_rounds == 7


def test_scout_max_rounds_is_clamped_and_bounded(monkeypatch):
    from api.routers.health import _SETTING_BOUNDS
    from core.scout.runner import SCOUT_MAX_ROUNDS_CAP, _scout_max_rounds

    assert settings.__class__().scout_max_rounds == 1
    assert _SETTING_BOUNDS["scout_max_rounds"] == (1, SCOUT_MAX_ROUNDS_CAP)
    for value, expected in ((0, 1), (1, 1), (3, 3), (6, 6), (99, 6), ("x", 1)):
        monkeypatch.setattr(settings, "scout_max_rounds", value)
        assert _scout_max_rounds() == expected, value


def test_scout_prompt_states_the_configured_round_budget():
    from core.scout.runner import SCOUT_SYSTEM_PROMPT, _scout_system_prompt

    assert "call submit_report now" in SCOUT_SYSTEM_PROMPT
    assert "search_memory" not in SCOUT_SYSTEM_PROMPT.split("REPORT FIELD GUIDANCE")[0]
    three = _scout_system_prompt(3)
    assert "maximum of 3 tool rounds" in three and "by round 2 at the latest" in three
    for prompt in (SCOUT_SYSTEM_PROMPT, three):
        assert "REPORT FIELD GUIDANCE" in prompt and prompt.rstrip().endswith("/no_think")


async def test_scout_done_event_carries_fallback_reason(monkeypatch):
    import json

    from db import models as db
    from sessions import state_v2 as sv2
    from sessions.manager import SessionManager

    async def _runner(session_id, message, session, pre_saved=False, is_retry=False):
        return None

    reasons = []
    for report in (
        ScoutReport(approach_guidance="1. a\n2. b\n3. c"),
        ScoutReport(approach_guidance="plan", from_fallback=True, fallback_reason="bypass"),
        ScoutReport(approach_guidance="plan", from_fallback=True),
    ):

        async def _fake_run_scout(session_id, message, brief=None, emit=None, is_retry=False, _r=report, gate_ctx=None):
            return _r

        monkeypatch.setattr("core.scout.runner.run_scout", _fake_run_scout)
        mgr = SessionManager()
        mgr.set_agent_runner(_runner)
        sid = mgr.create_session(title="scout event")
        session = mgr.get(sid)
        sv2.transition(session, sv2.SessionStateV2.SCOUTING, "prompt-arrived")
        await mgr._run_scout_and_process(session, "go")
        rows = [m for m in db.get_messages(sid) if m["role"] == "scout"]
        reasons.append(json.loads(rows[-1]["content"])["fallback_reason"])

    assert reasons == [None, "bypass", "degraded"]


def test_fallback_report_carries_no_session_state():
    """The quick plan does not repeat the history back to the agent (2026-12-08)."""
    from core.scout.report import SessionBrief
    from core.scout.runner import _build_fallback_report

    brief = SessionBrief(session_id="s", title="t", session_type="normal", is_fresh=False, turn_count=5)
    report = _build_fallback_report("hello", brief, reason="no_llm")
    assert report.session_state == ""
    assert "[SESSION STATE]" not in report.to_system_prompt_section()
