"""Regression 2026-12-07: the cl100k estimate ran 12-15 % under the
provider's prompt count, so compaction fired late. The agent now feeds each
round's (estimate, prompt_tokens) to tokens.observe_ratio, and model_factor
returns the learned ratio: (ratio + 0.03) rounded up to the next 0.05,
clamped to [1.0, 1.5], from three samples, never decreasing."""

from __future__ import annotations

import pytest

from core.context import tokens
from core.context.tokens import model_factor, observe_ratio

M = "test-model-learned"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    tokens._reset_learned()
    monkeypatch.setattr("config.settings.token_estimate_factors", {}, raising=False)
    yield
    tokens._reset_learned()


def test_three_samples_learn_the_rounded_up_ratio():
    for _ in range(3):
        observe_ratio(M, 147_947, 170_554)
    # 170554 / 147947 = 1.153; + 0.03 = 1.183; next 0.05 step = 1.20
    assert model_factor(M) == 1.20


def test_fewer_than_three_samples_give_one():
    observe_ratio(M, 147_947, 170_554)
    observe_ratio(M, 147_947, 170_554)
    assert model_factor(M) == 1.0


def test_small_or_empty_samples_are_ignored():
    for _ in range(5):
        observe_ratio(M, 1_000, 2_000)
        observe_ratio(M, 50_000, 0)
    assert model_factor(M) == 1.0


def test_an_over_estimate_never_widens_the_window():
    for _ in range(4):
        observe_ratio(M, 100_000, 80_000)
    assert model_factor(M) == 1.0


def test_an_explicit_setting_wins(monkeypatch):
    for _ in range(3):
        observe_ratio(M, 100_000, 120_000)
    monkeypatch.setattr("config.settings.token_estimate_factors", {M: 1.1}, raising=False)
    assert model_factor(M) == 1.1


def test_the_factor_only_rises():
    for _ in range(3):
        observe_ratio(M, 100_000, 120_000)
    high = model_factor(M)
    for _ in range(10):
        observe_ratio(M, 100_000, 100_000)
    assert model_factor(M) == high


def test_a_wild_ratio_is_clamped():
    for _ in range(3):
        observe_ratio(M, 10_000, 40_000)
    assert model_factor(M) == 1.5


def test_the_learned_factor_triggers_compaction_earlier():
    from core.context.compiler import compile_context
    from db import models as db

    sid = db.create_session(title="learned factor")
    for i in range(40):
        db.add_message(sid, "user" if i % 2 == 0 else "assistant", f"message {i} " + "word " * 400)

    def run(budget):
        return compile_context(sid, context_budget=budget, max_output_tokens=4_000, model_name=M)

    # Find a budget the 1.0 estimate fits comfortably (history about 0.9 of
    # the compaction threshold): nothing trimmed, no compaction.
    found = None
    for budget in range(20_000, 400_000, 2_000):
        meta = run(budget)
        if not meta.needs_compaction:
            found = budget
            break
    assert found is not None
    assert run(found).needs_compaction is False
    for _ in range(3):
        observe_ratio(M, 100_000, 115_300)
    assert model_factor(M) == 1.20
    assert run(found).needs_compaction is True
