"""Regression 2026-12-07: the forced follow-up fired on a reply that ended by
handing a step to the user ("you do X and I'll do Y"). An "I'll" that waits on
the user is a finished answer; an unconditional one still triggers."""

import pytest

from core.agent import _announces_future_work


@pytest.mark.parametrize(
    "text",
    [
        "Run the migration on the box and I'll verify the counts.",
        "Once you restart the service, I'll re-check the logs.",
        "If you send me the file I'll convert it.",
        "You approve the plan and I'll start.",
    ],
)
def test_user_gated_intent_is_a_finished_answer(text):
    assert _announces_future_work(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "I'll now run the tests.",
        "Next, I'll update the config and rerun.",
        "I'll fix the parser now. Once you confirm, I'll deploy.",
    ],
)
def test_unconditional_intent_still_triggers(text):
    assert _announces_future_work(text) is True
