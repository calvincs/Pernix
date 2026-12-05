"""Live debug 2026-10-31: repeated answers and a guessed weekday."""

import re
from datetime import datetime

from core.context.compiler import _build_volatile_tail, _part_of_day
from core.llm.providers.openai import OpenAIProvider
from core.llm.types import ProviderConfig


def _payload(base_url: str) -> dict:
    provider = OpenAIProvider(ProviderConfig(name="openai", base_url=base_url, api_key="k"))
    return provider._build_payload([], "m", 100, None, None, stream=True)


def test_self_hosted_requests_stop_at_a_stray_think_close_tag(monkeypatch):
    # Thinking off is the case the stop was made for (see the 2026-12-04 test
    # file for why a thinking model must not get it).
    from config import settings

    monkeypatch.setattr(settings, "reasoning_effort", "none")
    assert _payload("http://llm.example.internal:8000/v1")["stop"] == ["</think>"]


def test_real_openai_requests_carry_no_stop_sequence():
    assert "stop" not in _payload("https://api.openai.com/v1")


def test_clock_names_the_local_weekday():
    tail = _build_volatile_tail("")
    local_line = next(line for line in tail.splitlines() if line.startswith("Current time (local):"))
    assert datetime.now().astimezone().strftime("%A") in local_line


def test_clock_states_the_offset_and_part_of_day():
    tail = _build_volatile_tail("")
    local_line = next(line for line in tail.splitlines() if line.startswith("Current time (local):"))
    assert re.search(r"\(UTC[+-]\d\d:\d\d, (morning|afternoon|evening|night)\)", local_line)


def test_part_of_day_edges():
    assert [_part_of_day(h) for h in (4, 5, 12, 17, 21)] == ["night", "morning", "afternoon", "evening", "night"]
