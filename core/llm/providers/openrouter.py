"""Pernix — OpenRouter LLM provider adapter."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import AsyncGenerator

import httpx

from config import settings
from core.llm.errors import FailoverError, FailoverReason, classify_http_error
from core.llm.providers._shared import describe_exception, http_status_failover, parse_usage, stream_failover
from core.llm.reasoning import strip_reasoning
from core.llm.types import (
    ChatResponse,
    HealthStatus,
    ModelInfo,
    ProviderConfig,
    StreamEvent,
    StreamEventType,
    ToolCall,
)

logger = logging.getLogger("pernix.llm.openrouter")


class OpenRouterProvider:
    """OpenRouter adapter implementing ProviderProtocol."""

    name = "openrouter"

    def __init__(self, config: ProviderConfig | None = None):
        self._config = config or ProviderConfig(
            name="openrouter",
            base_url=settings.openrouter_base_url,
            api_key=os.environ.get("OPENROUTER_API_KEY", ""),
        )
        self._client: httpx.AsyncClient | None = None
        self._quick_client: httpx.AsyncClient | None = None
        self._models_cache: list[dict] | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._config.timeout, connect=self._config.connect_timeout),
                limits=httpx.Limits(
                    max_connections=self._config.max_connections,
                    max_keepalive_connections=self._config.max_keepalive,
                ),
            )
        return self._client

    def _get_quick_client(self) -> httpx.AsyncClient:
        if self._quick_client is None or self._quick_client.is_closed:
            self._quick_client = httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=10.0),
                limits=httpx.Limits(max_connections=5, max_keepalive_connections=3),
            )
        return self._quick_client

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._config.api_key}",
            "HTTP-Referer": "https://pernix.cc",
            "X-OpenRouter-Title": "Pernix.cc",
            "Content-Type": "application/json",
        }

    def _base_url(self) -> str:
        return self._config.base_url.rstrip("/")

    def _model(self, model: str) -> str:
        return model or settings.llm_model

    @property
    def available(self) -> bool:
        return bool(self._config.api_key)

    # ------------------------------------------------------------------
    # Chat (non-streaming)
    # ------------------------------------------------------------------

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str = "",
        max_tokens: int = 4096,
        temperature: float | None = None,
        response_format: dict | None = None,
        tool_choice: dict | str | None = None,
    ) -> ChatResponse:
        model = self._model(model)
        payload: dict = {
            "model": model,
            # OpenRouter defines no request field for prior reasoning, and a
            # fallback hop to it must not carry the primary's.
            "messages": strip_reasoning(messages),
            "max_tokens": min(max_tokens, self._output_cap(model)),
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        if temperature is not None:
            payload["temperature"] = temperature
        if response_format:
            payload["response_format"] = response_format
        if tool_choice and tools:
            payload["tool_choice"] = tool_choice

        client = self._get_client()
        resp = await client.post(
            f"{self._base_url()}/chat/completions",
            json=payload,
            headers=self._headers(),
        )
        resp.raise_for_status()
        data = resp.json()

        # OpenRouter can return 200 with error body
        if "choices" not in data:
            error_msg = data.get("error", {}).get("message", str(data)[:500])
            raise FailoverError(classify_http_error(400, error_msg), f"OpenRouter error: {error_msg}")

        return self._parse_response(data, model)

    def _parse_response(self, data: dict, model: str) -> ChatResponse:
        msg = data["choices"][0].get("message", {})
        content = msg.get("content") or ""
        finish = data["choices"][0].get("finish_reason", "stop")

        tool_calls = None
        raw_tcs = msg.get("tool_calls")
        if raw_tcs:
            tool_calls = [
                ToolCall(
                    id=tc.get("id", f"call_{i}"),
                    name=tc.get("function", {}).get("name", ""),
                    arguments=tc.get("function", {}).get("arguments", "{}"),
                )
                for i, tc in enumerate(raw_tcs)
            ]
            finish = "tool_calls"

        return ChatResponse(
            content=content,
            tool_calls=tool_calls,
            usage=parse_usage(data.get("usage")),
            model=model,
            provider=self.name,
            finish_reason=finish,
            reasoning=msg.get("reasoning") or msg.get("reasoning_content") or "",
        )

    # ------------------------------------------------------------------
    # Chat (streaming)
    # ------------------------------------------------------------------

    async def chat_stream(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        model: str = "",
        max_tokens: int = 4096,
        temperature: float | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        model = self._model(model)
        payload: dict = {
            "model": model,
            "messages": strip_reasoning(messages),
            "max_tokens": min(max_tokens, self._output_cap(model)),
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        if temperature is not None:
            payload["temperature"] = temperature

        client = self._get_client()
        done_sent = False
        # Failover bookkeeping. `emitted_output` flips on the first TOKEN or
        # TOOL_CALL handed to the caller: up to that point a failure can still
        # be raised for the router to retry elsewhere, after it the caller has
        # already accumulated partial prose and a fallback response would be
        # spliced onto it (architecture review, Appendix C §2). `failing_over`
        # suppresses the finally-block's DONE so a raised failure reaches the
        # router as an exception rather than a clean end-of-stream.
        emitted_output = False
        failing_over = False
        # Track the last finish_reason we observed across chunks so the DONE
        # event can carry it to the agent loop (which uses it to detect
        # max_tokens truncation and trigger an in-turn continuation).
        last_finish_reason: str | None = None
        # Index-based accumulator for streaming tool_call deltas.
        # OpenAI streaming sends tool_calls incrementally: first chunk has id+name,
        # subsequent chunks append argument fragments. We collect by index and
        # only yield complete ToolCalls on finish_reason or [DONE].
        tc_accumulator: dict[int, dict] = {}

        def _flush_tool_calls():
            """Convert accumulated tool call fragments into ToolCall objects."""
            if not tc_accumulator:
                return None
            tool_calls = [
                ToolCall(
                    id=acc["id"] or f"call_{idx}",
                    name=acc["name"],
                    arguments=acc["arguments"],
                )
                for idx, acc in sorted(tc_accumulator.items())
            ]
            tc_accumulator.clear()
            return tool_calls

        try:
            async with client.stream(
                "POST",
                f"{self._base_url()}/chat/completions",
                json=payload,
                headers=self._headers(),
            ) as resp:
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", errors="replace")
                    logger.error("OpenRouter %d error body: %s", resp.status_code, body[:500])
                    # Typed rather than raise_for_status(): the body is the only
                    # place the real reason lives, and the router needs it
                    # classified to decide between fallback, compaction, and a
                    # hard stop.
                    raise http_status_failover("OpenRouter", resp.status_code, body)
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    raw = line[6:].strip()
                    if raw == "[DONE]":
                        # Flush any remaining accumulated tool calls
                        flushed = _flush_tool_calls()
                        if flushed:
                            yield StreamEvent(type=StreamEventType.TOOL_CALL, tool_calls=flushed)
                        done_sent = True
                        yield StreamEvent(type=StreamEventType.DONE, finish_reason=last_finish_reason)
                        return

                    try:
                        chunk = json.loads(raw)
                    except json.JSONDecodeError:
                        continue

                    # OpenRouter can return 200 with error body in streaming
                    chunk_error = chunk.get("error")
                    if chunk_error:
                        err_msg = (
                            chunk_error.get("message", str(chunk_error))
                            if isinstance(chunk_error, dict)
                            else str(chunk_error)
                        )
                        logger.error("OpenRouter stream error in chunk: %s", err_msg)
                        # Context overflow should propagate as FailoverError for retry
                        # The provider's own code outranks a guess from the
                        # message: a 200 body carrying {"code": 502} was
                        # classified as HTTP 400 (non-retryable), so the
                        # ladder skipped its backoff entirely, and a 429 was
                        # never recognised as a rate limit. Naming the code in
                        # the text is also what the retry markers key on.
                        err_code = chunk_error.get("code") if isinstance(chunk_error, dict) else None
                        status = err_code if isinstance(err_code, int) else 400
                        if err_code is not None:
                            err_msg = f"OpenRouter {err_code}: {err_msg}"
                        reason = classify_http_error(status, err_msg, code=err_code)
                        if reason == FailoverReason.CONTEXT_OVERFLOW or not emitted_output:
                            # Nothing has reached the caller yet, so this is
                            # still a clean failover rather than a truncated
                            # answer mid-flight.
                            raise FailoverError(reason, err_msg)
                        yield StreamEvent(type=StreamEventType.ERROR, error=err_msg)
                        break

                    # Usage
                    usage_data = chunk.get("usage")
                    if usage_data:
                        yield StreamEvent(type=StreamEventType.USAGE, usage=parse_usage(usage_data))

                    choices = chunk.get("choices", [])
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    finish_reason = choices[0].get("finish_reason")
                    if finish_reason:
                        last_finish_reason = finish_reason

                    # Accumulate tool call deltas by index
                    raw_tcs = delta.get("tool_calls")
                    if raw_tcs:
                        for tc_delta in raw_tcs:
                            idx = tc_delta.get("index", 0)
                            if idx not in tc_accumulator:
                                tc_accumulator[idx] = {"id": "", "name": "", "arguments": ""}
                            acc = tc_accumulator[idx]
                            if tc_delta.get("id"):
                                acc["id"] = tc_delta["id"]
                            func = tc_delta.get("function") or {}
                            if func.get("name"):
                                acc["name"] = func["name"]
                            if func.get("arguments"):
                                acc["arguments"] += func["arguments"]

                    # Flush accumulated tool calls when the model signals completion
                    if finish_reason in ("tool_calls", "stop") and tc_accumulator:
                        flushed = _flush_tool_calls()
                        if flushed:
                            emitted_output = True
                            yield StreamEvent(type=StreamEventType.TOOL_CALL, tool_calls=flushed)

                    # Surfaced for display and storage only; it is never
                    # answer content and never failover-fence output.
                    reasoning = delta.get("reasoning") or delta.get("reasoning_content")
                    if reasoning:
                        yield StreamEvent(type=StreamEventType.REASONING, reasoning=reasoning)

                    content = delta.get("content")
                    if content:
                        emitted_output = True
                        yield StreamEvent(type=StreamEventType.TOKEN, content=content)
        except GeneratorExit:
            return
        except FailoverError as fe:
            if not emitted_output:
                # Pre-stream: nothing reached the caller, so this can still be
                # retried cleanly. The old blanket `except Exception` caught
                # this and downgraded it to an ERROR event, which made both
                # ProviderRouter.chat_stream's failover block and agent.py's
                # CONTEXT_OVERFLOW compact-and-retry unreachable from any
                # streaming call.
                failing_over = True
                raise
            logger.error("OpenRouter mid-stream failure after partial output (%s); terminating", fe.reason.value)
            yield StreamEvent(type=StreamEventType.ERROR, error=fe.message)
        except (httpx.HTTPStatusError, httpx.TransportError) as e:
            logger.error("OpenRouter stream transport error: %s", e)
            if not emitted_output:
                failing_over = True
                raise stream_failover("OpenRouter", e) from e
            yield StreamEvent(type=StreamEventType.ERROR, error=describe_exception(e))
        except Exception as e:
            logger.error("OpenRouter stream error: %s", e)
            yield StreamEvent(type=StreamEventType.ERROR, error=describe_exception(e))
        finally:
            # A failover in flight discards this stream entirely — emitting a
            # DONE here would hand the router a clean end-of-stream and the
            # exception would surface one __anext__ too late.
            if not failing_over:
                try:
                    # Safety flush for any un-yielded tool calls
                    flushed = _flush_tool_calls()
                    if flushed:
                        yield StreamEvent(type=StreamEventType.TOOL_CALL, tool_calls=flushed)
                    if not done_sent:
                        done_sent = True
                        yield StreamEvent(type=StreamEventType.DONE, finish_reason=last_finish_reason)
                except GeneratorExit:
                    return

    # ------------------------------------------------------------------
    # Model info
    # ------------------------------------------------------------------

    async def _fetch_models(self) -> list[dict]:
        if self._models_cache is not None:
            return self._models_cache
        fetched = await self._get_models_listing()
        self._models_cache = fetched if fetched is not None else []
        return self._models_cache

    async def _get_models_listing(self) -> list[dict] | None:
        """One GET /models. None on failure. A good listing also refreshes
        the price copy (core/llm/pricing), which keeps the last good one."""
        client = self._get_quick_client()
        try:
            resp = await client.get(f"{self._base_url()}/models", headers=self._headers())
            resp.raise_for_status()
            data = resp.json().get("data", [])
        except Exception as e:
            logger.warning("Failed to fetch OpenRouter models: %s", e)
            return None
        try:
            from core.llm.pricing import record_catalog

            record_catalog(data)
        except Exception as e:
            logger.debug("model prices not recorded: %s", e)
        return data

    async def refresh_catalog(self) -> bool:
        """Refetch the listing for fresh prices. A failure keeps the cached
        listing (and its output caps) as it was."""
        fetched = await self._get_models_listing()
        if not fetched:
            return False
        self._models_cache = fetched
        return True

    @staticmethod
    def _prices(m: dict) -> tuple[float | None, float | None]:
        from core.llm.pricing import prices_from_catalog

        p = prices_from_catalog([m]).get(m.get("id", ""))
        return (p["in"], p["out"]) if p else (None, None)

    @staticmethod
    def _paid(model: str) -> bool:
        entry = (getattr(settings, "model_tags", None) or {}).get(model)
        if isinstance(entry, dict) and "paid" in entry:
            return bool(entry["paid"])
        return True

    def clear_models_cache(self) -> None:
        """Invalidate the cached model list so next fetch hits the API."""
        self._models_cache = None

    def _output_cap(self, model: str) -> int:
        """Per-model completion cap from the cached /models catalog.

        Replaces the old blanket 16K clamp — OpenRouter has no global cap;
        the real limit is per-model (top_provider.max_completion_tokens).
        The conservative 16K survives only as the fallback when the catalog
        hasn't been fetched yet or doesn't know the model: better to
        under-ask than 400 on an oversized max_tokens.
        """
        for m in self._models_cache or []:
            if m.get("id") == model:
                cap = (m.get("top_provider") or {}).get("max_completion_tokens")
                if cap:
                    return int(cap)
                break
        return 16_000

    async def get_model_info(self, model: str) -> ModelInfo:
        model = self._model(model)
        models = await self._fetch_models()
        for m in models:
            if m.get("id") == model:
                arch = m.get("architecture", {})
                ctx = m.get("context_length", 128_000)
                modality = arch.get("modality", "")
                price_in, price_out = self._prices(m)
                return ModelInfo(
                    id=model,
                    provider=self.name,
                    context_length=ctx,
                    supports_vision="image" in modality,
                    max_output_tokens=m.get("top_provider", {}).get("max_completion_tokens"),
                    price_in=price_in,
                    price_out=price_out,
                    paid=self._paid(model),
                )
        return ModelInfo(id=model, provider=self.name, context_length=128_000)

    async def list_models(self) -> list[ModelInfo]:
        models_data = await self._fetch_models()
        # Filter to configured models if any
        allowed = set(settings.openrouter_models) if settings.openrouter_models else None
        results = []
        for m in models_data:
            mid = m.get("id", "")
            if allowed and mid not in allowed:
                continue
            arch = m.get("architecture", {})
            price_in, price_out = self._prices(m)
            results.append(
                ModelInfo(
                    id=mid,
                    provider=self.name,
                    context_length=m.get("context_length", 128_000),
                    supports_vision="image" in arch.get("modality", ""),
                    # Registry consumers (core/llm/budget.derive_max_output)
                    # need the completion cap; get_model_info already carried
                    # it but list_models — the registry's populate path — did not.
                    max_output_tokens=m.get("top_provider", {}).get("max_completion_tokens"),
                    price_in=price_in,
                    price_out=price_out,
                    paid=self._paid(mid),
                )
            )
        return results

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    async def check_health(self) -> HealthStatus:
        if not self.available:
            return HealthStatus(healthy=False, error="No API key configured")
        client = self._get_quick_client()
        start = time.monotonic()
        try:
            resp = await client.get(f"{self._base_url()}/models", headers=self._headers())
            latency = int((time.monotonic() - start) * 1000)
            resp.raise_for_status()
            data = resp.json()
            return HealthStatus(
                healthy=True,
                latency_ms=latency,
                models_available=len(data.get("data", [])),
            )
        except Exception as e:
            latency = int((time.monotonic() - start) * 1000)
            return HealthStatus(healthy=False, latency_ms=latency, error=str(e))

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
        if self._quick_client and not self._quick_client.is_closed:
            await self._quick_client.aclose()
            self._quick_client = None
        self._models_cache = None
