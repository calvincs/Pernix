"""Model prices, the paid-model policy, and the paid-model notice.

Prices come from OpenRouter's catalog (cached on disk), with a manual
override on top and self-hosted models free. The policy lets a paid model in
only for a missing capability, a stuck local model, or a user request, and
the harness never substitutes a model. An ordinary session hears once when a
paid external model works for it.
"""

from __future__ import annotations

import json

import pytest

from core.llm import pricing, routing_policy
from core.llm.types import ModelInfo

LOCAL = "local-model"
CHEAP = "vendor/cheap-vision"
MID = "vendor/mid"
BIG = "vendor/big"

CATALOG = [
    {"id": CHEAP, "pricing": {"prompt": "0.0000002", "completion": "0.0000008"}},
    {"id": MID, "pricing": {"prompt": "0.000002", "completion": "0.000008"}},
    {
        "id": BIG,
        "pricing": {
            "prompt": "0.000003",
            "completion": "0.000015",
            "input_cache_read": "0.0000003",
            "input_cache_write": "0.00000375",
        },
    },
    {"id": "router/auto", "pricing": {"prompt": "-1", "completion": "-1"}},
]


class _Registry:
    def __init__(self, models):
        self._m = {m.id: m for m in models}
        self.populated = True

    def get_model_info(self, model):
        return self._m.get(model)

    def all_models(self):
        return list(self._m.values())


class _Router:
    def __init__(self, models):
        self.registry = _Registry(models)
        self._providers = {}

    def is_self_hosted(self, model):
        info = self.registry.get_model_info(model)
        return bool(info and info.provider == "ollama")


def _models(local_vision=False):
    return [
        ModelInfo(id=LOCAL, provider="ollama", context_length=200_000, supports_vision=local_vision),
        ModelInfo(id=CHEAP, provider="openrouter", context_length=100_000, supports_vision=True),
        ModelInfo(id=MID, provider="openrouter", context_length=400_000),
        ModelInfo(id=BIG, provider="openrouter", context_length=1_000_000, supports_vision=True),
    ]


@pytest.fixture
def catalog(monkeypatch):
    def install(local_vision=False):
        router = _Router(_models(local_vision))
        monkeypatch.setattr(pricing, "_router", lambda: router)
        return router

    pricing._catalog.clear()
    pricing.record_catalog(CATALOG)
    monkeypatch.setattr("config.settings.llm_model", LOCAL)
    install()
    yield install
    pricing._catalog.clear()


# 1. prices ---------------------------------------------------------------


def test_catalog_prices_are_per_million_and_override_wins(catalog, monkeypatch):
    p = pricing.price_for(BIG)
    assert p["in"] == pytest.approx(3.0) and p["out"] == pytest.approx(15.0)
    assert p["cache_read"] == pytest.approx(0.3) and p["cache_write"] == pytest.approx(3.75)
    assert pricing.price_for("router/auto") is None  # -1 = not a fixed price

    monkeypatch.setattr("config.settings.model_prices", {BIG: {"in": 1.0, "out": 2.0}})
    assert pricing.price_for(BIG) == {"in": 1.0, "out": 2.0}


def test_disk_copy_answers_when_memory_is_empty_and_a_failed_fetch_keeps_it(catalog):
    from core.llm.providers.openrouter import OpenRouterProvider

    saved = json.loads(pricing.cache_path().read_text())
    assert BIG in saved["prices"] and saved["fetched_at"] > 0

    pricing._catalog.clear()
    assert pricing.price_for(MID)["in"] == pytest.approx(2.0)

    class _Failing:
        is_closed = False

        async def get(self, *a, **k):
            raise RuntimeError("network down")

    provider = OpenRouterProvider()
    provider._quick_client = _Failing()
    import asyncio

    assert asyncio.run(provider.refresh_catalog()) is False
    assert json.loads(pricing.cache_path().read_text())["prices"] == saved["prices"]
    assert pricing.price_for(MID)["in"] == pytest.approx(2.0)


def test_self_hosted_is_free_and_unknown_hosted_is_none(catalog):
    assert pricing.price_for(LOCAL) == pricing.FREE
    assert pricing.estimate(LOCAL, 10_000, 1_000) == 0.0
    assert pricing.price_for("vendor/never-heard-of") is None
    assert pricing.estimate("vendor/never-heard-of", 10_000, 1_000) is None


def test_openrouter_listing_fills_model_prices(monkeypatch):
    import asyncio

    from core.llm.providers.openrouter import OpenRouterProvider

    monkeypatch.setattr("config.settings.openrouter_models", [BIG])
    provider = OpenRouterProvider()
    provider._models_cache = CATALOG
    [info] = asyncio.run(provider.list_models())
    assert info.price_in == pytest.approx(3.0) and info.price_out == pytest.approx(15.0) and info.paid


# 2. estimate ---------------------------------------------------------------


def test_cache_reads_are_cheaper_and_cost_is_never_negative(catalog):
    plain = pricing.estimate(BIG, 100_000, 1_000)
    cached = pricing.estimate(BIG, 100_000, 1_000, cache_read=90_000)
    assert 0 < cached < plain
    assert pricing.estimate(BIG, 10, 0, cache_read=10_000) >= 0.0


def test_stream_ladder_estimate_cost_keeps_its_signature(catalog):
    from core.llm.stream_ladder import estimate_cost

    assert estimate_cost(BIG, 1_000_000, 0) == pytest.approx(3.0)
    assert estimate_cost(BIG, 1_000_000, 0, 1_000_000, 0) == pytest.approx(0.3)


# 3. cheapest capable -------------------------------------------------------


def test_cheapest_capable_prefers_a_local_model_that_can_do_it(catalog):
    catalog(local_vision=True)
    assert pricing.cheapest_capable({"vision"}).id == LOCAL


def test_cheapest_capable_falls_back_to_the_cheapest_paid(catalog):
    assert pricing.cheapest_capable({"vision"}).id == CHEAP
    assert pricing.cheapest_capable(min_ctx=500_000).id == BIG
    assert pricing.cheapest_capable(min_tier=2).id == MID


def test_catalog_lines_mark_local_and_paid_local_first(catalog):
    lines = pricing.catalog_lines(pricing.catalog_models())
    assert lines[0].startswith(f"- {LOCAL} (LOCAL, free")
    assert lines[1].startswith(f"- {CHEAP} (PAID $")
    assert "tier 3" in lines[-1] and "$3.00 in / $15.00 out per 1M" in lines[-1]


# 4. stuck evidence ---------------------------------------------------------


def _grade(sid, verdict="retry", cause="agent"):
    from db import models as db

    db.add_post_mortem(sid, 1, verdict, cause, 0.9, "m", 1, None, None, "{}")


def _end_turn(sid, termination):
    from db import models as db

    db.add_state_log(
        sid,
        turn_id=1,
        from_state="running",
        to_state="idle",
        reason="done",
        timestamp_ms=1,
        termination_reason=termination,
    )


def test_two_agent_caused_retries_are_evidence_one_is_not(catalog):
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", "do the thing")
    _grade(sid)
    assert routing_policy.stuck_evidence(sid) == ""
    _grade(sid, "escalate")
    assert "graded" in routing_policy.stuck_evidence(sid)


def test_a_pair_of_local_workers_at_the_reasoning_cap_is_evidence(catalog):
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", "do the thing")
    first = db.create_session(session_type="worker", parent_session_id=sid)
    _end_turn(first, "reasoning_cap")
    assert routing_policy.stuck_evidence(sid) == ""
    second = db.create_session(session_type="worker", parent_session_id=sid)
    _end_turn(second, "reasoning_cap")
    assert "workers" in routing_policy.stuck_evidence(sid)


# 5. check_worker_model -----------------------------------------------------


def _parent(text="summarize the readme"):
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", text)
    return sid


def test_local_model_is_always_ok(catalog):
    assert routing_policy.check_worker_model(LOCAL, "", _parent()) == (True, "")


def test_missing_or_unknown_reason_is_refused_and_names_the_cheapest(catalog):
    ok, text = routing_policy.check_worker_model(BIG, "", _parent())
    assert not ok and "no model_reason" in text and CHEAP in text
    ok, text = routing_policy.check_worker_model(BIG, "stronger", _parent())
    assert not ok and "unknown model_reason" in text


def test_capability_reason_needs_a_capability_the_current_model_lacks(catalog):
    ok, text = routing_policy.check_worker_model(CHEAP, "capability", _parent())
    assert ok  # vision, which the local model lacks
    ok, text = routing_policy.check_worker_model(BIG, "capability", _parent())
    assert ok and f"cheapest capable: {CHEAP}" in text  # BIG costs far more than CHEAP

    catalog(local_vision=True)
    # MID adds a wider window over the local 200k: accepted.
    assert routing_policy.check_worker_model(MID, "capability", _parent())[0]
    # A smaller-window vision model adds nothing to a local vision model.
    ok, text = routing_policy.check_worker_model(CHEAP, "capability", _parent())
    assert not ok and "already has" in text


def test_stuck_reason_needs_evidence_and_tier_three_waits_for_a_tier_two(catalog):
    sid = _parent()
    ok, text = routing_policy.check_worker_model(MID, "stuck", sid)
    assert not ok and "stuck" in text
    _end_turn(sid, "stuck_loop")
    assert routing_policy.check_worker_model(MID, "stuck", sid)[0]
    ok, text = routing_policy.check_worker_model(BIG, "stuck", sid)
    assert not ok and MID in text

    from db import models as db

    worker = db.create_session(session_type="worker", parent_session_id=sid)
    db.record_model_selection(worker, None, MID, source="spawn", persist=True)
    _end_turn(worker, "round_ceiling")
    assert routing_policy.check_worker_model(BIG, "stuck", sid)[0]


def test_user_request_reason_reads_the_turns_own_messages(catalog):
    assert not routing_policy.check_worker_model(BIG, "user_request", _parent())[0]
    assert routing_policy.check_worker_model(BIG, "user_request", _parent("use big for this"))[0]
    assert routing_policy.check_worker_model(BIG, "user_request", _parent("try a paid model"))[0]


# 6/7. scout ----------------------------------------------------------------


def test_scout_drops_a_stronger_model_pick_and_keeps_a_vision_one(catalog, monkeypatch):
    from core.scout import runner
    from core.scout.report import ScoutReport

    monkeypatch.setattr(runner, "_known_model_ids", {LOCAL, CHEAP, MID, BIG})
    sid = _parent("summarize the readme")
    rep = runner._validate_report(
        ScoutReport(recommended_model=BIG, model_rationale="stronger model", approach_guidance="1. do it"),
        sid,
        "summarize the readme",
    )
    assert rep.recommended_model == ""

    sid = _parent("describe this photo")
    rep = runner._validate_report(
        ScoutReport(
            recommended_model=CHEAP,
            model_reason="capability",
            model_rationale="needs vision",
            approach_guidance="1. look",
        ),
        sid,
        "describe this photo",
    )
    assert rep.recommended_model == CHEAP


def test_report_text_is_advice_not_an_order(catalog):
    from core.scout.report import ScoutReport

    text = ScoutReport(
        recommended_model=BIG, model_reason="capability", model_rationale="vision"
    ).to_system_prompt_section()
    assert "[MODEL NOTE]" in text and "PAID external model" in text
    assert "Use model" not in text and "Spawn a worker with this model" not in text


def test_scout_schema_has_the_model_reason_enum():
    from core.scout.runner import _SCOUT_TOOLS, _extract_report

    submit = next(t for t in _SCOUT_TOOLS if t["function"]["name"] == "submit_report")
    assert submit["function"]["parameters"]["properties"]["model_reason"]["enum"] == [
        "",
        "capability",
        "stuck",
        "user_request",
    ]
    assert _extract_report({"model_reason": "Stuck"}).model_reason == "stuck"
    assert _extract_report({"model_reason": "because"}).model_reason == ""


# 8. notice -----------------------------------------------------------------


def _notices(sid):
    from db import models as db

    return [m for m in db.get_messages(sid) if m["role"] == "notice"]


def test_paid_worker_model_gives_one_notice_on_the_root(catalog):
    from core import egress
    from db import models as db

    root = db.create_session()
    worker = db.create_session(session_type="worker", parent_session_id=root)
    try:
        assert egress.note_model_call(worker, BIG, "openrouter") is False  # not an incognito notice
        rows = _notices(root)
        assert len(rows) == 1
        assert rows[0]["content"].startswith(f"Paid external model in use: {BIG} ($3.00 in / $15.00 out per 1M tokens)")
        assert f"worker {worker[:8]}" in rows[0]["content"]
        egress.note_model_call(worker, BIG, "openrouter")
        assert len(_notices(root)) == 1
        assert _notices(worker) == []
    finally:
        egress.forget(root)


def test_no_notice_for_the_roots_own_model_or_a_local_one(catalog, monkeypatch):
    from core import egress
    from db import models as db

    root = db.create_session()
    try:
        egress.note_model_call(root, LOCAL, "ollama")
        db.record_model_selection(root, None, BIG, source="user", persist=True)
        egress.note_model_call(root, BIG, "openrouter")
        assert _notices(root) == []
        egress.note_model_call(root, MID, "openrouter", source="call_model")
        [row] = _notices(root)
        assert "started by call_model" in row["content"]
    finally:
        egress.forget(root)


# 9. burnwatch --------------------------------------------------------------


def test_paid_selected_spend_over_threshold_fires_and_local_does_not():
    from core.llm.burnwatch import evaluate_paid_spend, format_fallback_finding

    rows = [
        {"model": BIG, "routing_reason": "selected", "cost": 4.0, "total": 900_000, "calls": 30, "session_id": "a"},
        {"model": MID, "routing_reason": "selected", "cost": 2.5, "total": 300_000, "calls": 9, "session_id": "b"},
        {"model": LOCAL, "routing_reason": "selected", "cost": 0.0, "total": 9_000_000, "calls": 900},
        {"model": BIG, "routing_reason": "automatic_failover", "cost": 50.0, "total": 1, "calls": 1},
    ]
    finding = evaluate_paid_spend(rows, 5.0)
    assert finding["kind"] == "paid_selected" and finding["usd"] == pytest.approx(6.5)
    assert finding["sessions"] == ["a", "b"] and LOCAL not in finding["model"]
    finding.update(window_start="s", window_end="e")
    assert "$6.50" in format_fallback_finding(finding)
    assert evaluate_paid_spend(rows[2:3], 5.0) is None
    assert evaluate_paid_spend(rows, 0) is None


def test_window_query_sums_cost():
    from db import models as db

    sid = db.create_session()
    db.add_token_usage(sid, model=BIG, total_tokens=10, cost_estimate=1.25, routing_reason="selected")
    db.add_token_usage(sid, model=BIG, total_tokens=10, cost_estimate=0.75, routing_reason="selected")
    [row] = db.token_usage_by_model_since("2000-01-01T00:00:00+00:00")
    assert row["cost"] == pytest.approx(2.0)


# review fixes --------------------------------------------------------------


def test_user_request_matches_name_tokens_not_bare_generic_words(catalog, monkeypatch):
    sonnet = "anthropic/claude-sonnet-4.5"
    models = _models() + [ModelInfo(id=sonnet, provider="openrouter", context_length=200_000)]
    router = _Router(models)
    monkeypatch.setattr(pricing, "_router", lambda: router)
    assert routing_policy.check_worker_model(sonnet, "user_request", _parent("use Claude Sonnet for this"))[0]
    assert routing_policy.check_worker_model(sonnet, "user_request", _parent("ask anthropic"))[0]
    assert routing_policy.check_worker_model(BIG, "user_request", _parent("use a stronger model here"))[0]
    assert routing_policy.check_worker_model(BIG, "user_request", _parent("try a cloud model"))[0]
    for text in ("I paid the invoice", "check the external drive", "make it better", "summarize the chat"):
        assert not routing_policy.check_worker_model(sonnet, "user_request", _parent(text))[0], text


def test_a_resume_or_continuation_row_is_not_the_turn_root(catalog):
    from db import models as db

    sid = _parent("run this on vendor/big please")
    db.add_message(sid, "user", "[Watched workers have completed] results follow")
    db.add_message(sid, "user", "[goal continuation 1/3] The goal is still active")
    db.add_message(sid, "user", "[Worker abcd1234 says] done", metadata=json.dumps({"delivery_kind": "worker"}))
    rows = db.turn_user_rows(sid)
    assert [r["content"] for r in rows] == ["run this on vendor/big please"]
    assert routing_policy.check_worker_model(BIG, "user_request", sid)[0]


def test_local_vision_override_tags_the_local_row(catalog, monkeypatch):
    monkeypatch.setattr("config.settings.vision_model_overrides", [LOCAL])
    ok, text = routing_policy.check_worker_model(CHEAP, "capability", _parent())
    assert not ok and "already has" in text


def test_paid_notice_root_is_cached(catalog, monkeypatch):
    from core import egress
    from db import models as db

    root = db.create_session()
    worker = db.create_session(session_type="worker", parent_session_id=root)
    try:
        egress.note_model_call(worker, BIG, "openrouter")
        calls = []
        real = db.get_session
        monkeypatch.setattr(db, "get_session", lambda s: calls.append(s) or real(s))
        egress.note_model_call(worker, BIG, "openrouter")
        assert calls == [] and len(_notices(root)) == 1
    finally:
        egress.forget(root)


def test_refetch_backs_off_after_a_failure(catalog, monkeypatch):
    import asyncio

    calls = []

    class _Provider:
        available = True

        async def refresh_catalog(self):
            calls.append(1)
            return False

    router = _Router(_models())
    router._openrouter = _Provider()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: type("C", (), {"router": router})())
    monkeypatch.setattr(pricing, "disk_age_hours", lambda: 99.0)
    monkeypatch.setattr(pricing, "_last_failed_at", 0.0)
    assert asyncio.run(pricing.maybe_refresh()) is False
    assert asyncio.run(pricing.maybe_refresh()) is False
    assert len(calls) == 1
    monkeypatch.setattr(pricing, "_last_failed_at", pricing._last_failed_at - pricing.REFETCH_BACKOFF_S - 1)
    asyncio.run(pricing.maybe_refresh())
    assert len(calls) == 2
