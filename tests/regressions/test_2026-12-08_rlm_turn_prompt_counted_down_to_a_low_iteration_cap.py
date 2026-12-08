"""The RLM iteration cap was a setting shown to the root model as "Turn i/N".

The cap (20 by default) ended long runs well before the run clock did,
and the "/N" read as a schedule to fill. The cap is now a constant of 500,
a backstop the clock and the sub-call budget reach first, and the turn
prompt says "Turn i:" with no denominator.
"""

import inspect

import core.extensions.rlm as rlm
from core.extensions.rlm.prompts import build_turn_prompt


def test_the_cap_is_a_500_turn_constant():
    assert rlm.RLM_MAX_ITERATIONS == 500
    assert "rlm_max_iterations" not in inspect.getsource(rlm)


def test_the_turn_prompt_has_no_denominator():
    assert build_turn_prompt(0)["content"].endswith("Turn 1:")
    assert build_turn_prompt(41)["content"] == "Turn 42:"


def test_the_description_quotes_the_constant(monkeypatch):
    from config import settings
    from core.tools.registry import ToolRegistry

    monkeypatch.setattr(settings, "rlm_enabled", True)
    monkeypatch.setattr(rlm, "RLM_MAX_ITERATIONS", 123)
    reg = ToolRegistry()
    rlm.register(reg)
    assert "123 turns" in reg.get("rlm_process").description
