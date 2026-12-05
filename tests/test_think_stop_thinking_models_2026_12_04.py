"""Live switch to Qwen4 2026-12-04: the `</think>` stop emptied every reply.

A thinking model writes `</think>` to close its reasoning and vLLM applies stop
strings to that text, so the request ended before any answer or tool call (the
scout then fell back to the paid model on every turn). The stop is now sent only
when thinking is explicitly off.
"""

import pytest

from config import settings
from core.llm.providers.openai import OpenAIProvider
from core.llm.types import ProviderConfig

SELF_HOSTED = "http://llm.example.internal:8000/v1"


def _payload(base_url: str = SELF_HOSTED) -> dict:
    provider = OpenAIProvider(ProviderConfig(name="openai", base_url=base_url, api_key="k"))
    return provider._build_payload([], "m", 100, None, None, stream=False)


@pytest.mark.parametrize("effort", ["", "low", "medium", "high", "xhigh"])
def test_thinking_requests_carry_no_think_stop(monkeypatch, effort):
    monkeypatch.setattr(settings, "reasoning_effort", effort)
    assert "stop" not in _payload()


def test_thinking_off_keeps_the_stray_tag_guard(monkeypatch):
    monkeypatch.setattr(settings, "reasoning_effort", "none")
    payload = _payload()
    assert payload["stop"] == ["</think>"]
    assert payload["reasoning_effort"] == "none"


# --- Effort levels the server does not take (Qwen4: off, low, high, xhigh) ---

import json

import httpx

from core.llm.providers.openai import nearest_effort

QWEN4 = ("xhigh", "high", "low", "off")


def test_off_is_sent_as_none_even_when_the_server_lists_off():
    # "off" is rejected by vLLM's request schema; "none" is accepted.
    assert nearest_effort("off", QWEN4) == "none"
    assert nearest_effort("none", ("off",)) == "none"


@pytest.mark.parametrize(
    "asked, sent",
    [("medium", "high"), ("minimal", "low"), ("max", "xhigh"), ("none", "none"), ("low", "low"), ("", "")],
)
def test_nearest_effort_maps_to_an_accepted_level(asked, sent):
    assert nearest_effort(asked, QWEN4) == sent


def _qwen4_server(seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        effort = body.get("reasoning_effort")
        if effort and effort not in QWEN4:
            msg = f"unsupported reasoning_effort value: '{effort}', expected one of {QWEN4!r}"
            return httpx.Response(400, json={"error": {"message": msg, "type": "BadRequestError"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return handler


async def test_rejected_effort_is_learned_and_retried_once(monkeypatch):
    monkeypatch.setattr(settings, "reasoning_effort", "medium")
    seen: list[dict] = []
    provider = OpenAIProvider(ProviderConfig(name="openai", base_url=SELF_HOSTED, api_key="k"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(_qwen4_server(seen)))
    monkeypatch.setattr(provider, "_get_client", lambda: client)

    resp = await provider.chat([{"role": "user", "content": "hi"}], model="qwen4")
    assert resp.content == "ok"
    assert [b["reasoning_effort"] for b in seen] == ["medium", "high"]

    # Learned: the next call goes straight to the accepted level.
    await provider.chat([{"role": "user", "content": "again"}], model="qwen4")
    assert seen[-1]["reasoning_effort"] == "high"
    assert len(seen) == 3
