""" "Use the best model you have" means the local model.

A live turn read that phrase as a request for a paid model, picked one the
policy refused, then stopped to ask the user. Every catalog the agent reads
now opens with the default choice and the paid-model rule, and superlatives
alone are not a user request for a paid model.
"""

from __future__ import annotations

import pytest

from core.llm import pricing, routing_policy
from core.llm.types import ModelInfo

LOCAL = "local-model"
OTHER_LOCAL = "another-local"
PAID = "vendor/claude-sonnet-9"

HEADLINE = (
    "Default and best choice for this machine: local-model (free). Paid models: only when the local "
    "model is stuck, lacks a capability, or the user names a paid/external model or asks for one."
)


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


def _models():
    return [
        ModelInfo(id=PAID, provider="openrouter", context_length=200_000),
        ModelInfo(id=OTHER_LOCAL, provider="ollama", context_length=8_000),
        ModelInfo(id=LOCAL, provider="ollama", context_length=200_000),
    ]


@pytest.fixture
def catalog(monkeypatch):
    router = _Router(_models())
    monkeypatch.setattr(pricing, "_router", lambda: router)
    monkeypatch.setattr("config.settings.llm_model", LOCAL)
    pricing._catalog.clear()
    pricing.record_catalog([{"id": PAID, "pricing": {"prompt": "0.000003", "completion": "0.000015"}}])
    yield router
    pricing._catalog.clear()


def test_headline_names_the_configured_local_model(catalog):
    assert pricing.default_choice_line(_models()) == HEADLINE


def test_paid_default_names_a_free_local_choice_not_a_best_one(catalog, monkeypatch):
    monkeypatch.setattr("config.settings.llm_model", PAID)
    line = pricing.default_choice_line(_models())
    # Widest window wins between the two local models.
    assert line.startswith("Free local choice: local-model. Paid models: only when")
    assert "best" not in line


def test_no_headline_without_a_local_model(catalog):
    assert pricing.default_choice_line([ModelInfo(id=PAID, provider="openrouter", context_length=1)]) == ""


async def test_list_available_models_opens_with_the_headline(catalog, monkeypatch):
    import asyncio

    from core.extensions import model_mgmt

    class _Client:
        router = catalog

        async def list_models(self):
            return _models()

    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: _Client())
    loop = asyncio.get_running_loop()
    out = await asyncio.to_thread(model_mgmt.list_available_models, {"_loop": loop})
    assert out.splitlines()[0] == HEADLINE


async def test_scout_catalog_opens_with_the_headline(catalog, monkeypatch):
    from core.scout import runner

    class _Client:
        router = catalog

    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: _Client())
    monkeypatch.setattr(pricing, "schedule_refresh", lambda: None)
    block = await runner.build_model_catalog_block()
    lines = block.splitlines()
    assert lines[1].startswith("AVAILABLE MODELS")
    assert lines[2] == HEADLINE


def _parent(text):
    from db import models as db

    sid = db.create_session()
    db.add_message(sid, "user", text)
    return sid


@pytest.mark.parametrize(
    "text",
    [
        "use the best model you have",
        "use your strongest model",
        "try the smartest model for this",
        "best model please",
    ],
)
def test_superlatives_alone_are_not_a_user_request(catalog, text):
    ok, why = routing_policy.check_worker_model(PAID, "user_request", _parent(text))
    assert not ok, text
    assert "not accepted" in why


def test_naming_the_model_or_asking_for_paid_still_counts(catalog):
    assert routing_policy.check_worker_model(PAID, "user_request", _parent("use the best paid model"))[0]
    assert routing_policy.check_worker_model(PAID, "user_request", _parent("use claude sonnet for this"))[0]
