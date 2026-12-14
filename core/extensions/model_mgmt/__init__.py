"""Pernix — Model management extension: list, call, switch models."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging

from config import settings
from db import models as db

logger = logging.getLogger("pernix.ext.model")

# Error substrings that mean "the requested model id is wrong / unavailable"
# rather than a transient failure. When call_model hits one of these, we append
# the real model list so the agent stops guessing ids (observed loop: 6
# consecutive call_model 404s on hallucinated Qwen ids).
_BAD_MODEL_ERR = ("404", "400", "not found", "no endpoints", "no allowed providers", "not a valid model")

# Error classes for call_model failures. A `fatal` error (bad model id) cannot
# be fixed by retrying — with the same model or a fallback — so the fallback
# is never dispatched for it. Everything else is `transient`: empty body,
# timeout, 5xx, connection failure.
_FATAL = "fatal"
_TRANSIENT = "transient"

# How long one call may take. 120 s was too short for a long answer: a paid
# model needed 100 s for 3,900 output tokens (2026-12-14), and the output cap
# is 8,192. With a fallback_model both tries must fit the tool's own time
# limit (_TOOL_TIMEOUT_S), so each gets less.
_CALL_TIMEOUT_S = 240
_CALL_TIMEOUT_WITH_FALLBACK_S = 150
_FALLBACK_TIMEOUT_S = 150
_TOOL_TIMEOUT_S = 420

# Limits for `files`. The character cap bounds the cost of one call to a paid
# model (400,000 characters is about 100,000 tokens).
_FILES_MAX = 20
_FILES_MAX_CHARS = 400_000


def _as_path_list(files) -> list[str] | str:
    """The `files` argument as a list of paths, or an error string.

    Models send a list, one bare path, or a JSON list written as a string.
    """
    if files is None or files == "" or files == []:
        return []
    if isinstance(files, str):
        text = files.strip()
        if text.startswith("["):
            import json

            try:
                files = json.loads(text)
            except ValueError:
                return "Error: `files` must be a list of workspace paths."
        else:
            files = [text]
    if not isinstance(files, (list, tuple)) or not all(isinstance(f, str) and f.strip() for f in files):
        return "Error: `files` must be a list of workspace paths."
    paths = [f.strip() for f in files]
    if len(paths) > _FILES_MAX:
        return f"Error: `files` takes at most {_FILES_MAX} files; {len(paths)} were given."
    return paths


def _read_files_block(paths: list[str]) -> tuple[str, str | None]:
    """The text of each file in <file name="..."> tags, or ("", error).

    The harness reads the files so the model never has to copy them into the
    prompt. A session that had to send 83 KB of files to another model would
    not retype them and found another way round (2026-12-14). The read rules
    are file_read's own: the same roots, the same protected names.
    """
    from core.tools.builtin.core_tools import _is_binary, _read_text_nofollow
    from core.tools.paths import root_mismatch_hint, safe_read_path

    parts: list[str] = []
    total = 0
    for path in paths:
        try:
            resolved = safe_read_path(path)
        except ValueError as e:
            return "", f"Error: {e}{root_mismatch_hint(path)}"
        if not resolved.is_file():
            return "", f"Error: File not found: {path}{root_mismatch_hint(path)}"
        if _is_binary(resolved):
            return "", (f"Error: {path} is a binary file. `files` sends text only; a picture goes in image_path.")
        try:
            text = _read_text_nofollow(resolved)
        except OSError as e:
            return "", f"Error: could not read {path}: {e}"
        total += len(text)
        if total > _FILES_MAX_CHARS:
            return "", (
                f"Error: the files hold more than {_FILES_MAX_CHARS:,} characters together "
                f"(the limit was passed at {path}). Send fewer files or a smaller part of one; "
                "rlm_process reads an input that is too large for one call."
            )
        sep = "" if text.endswith("\n") else "\n"
        parts.append(f'<file name="{path}">\n{text}{sep}</file>')
    return "\n\n".join(parts), None


def _context_overflow(client, model: str, chars: int, max_tokens: int) -> str | None:
    """An error when the input clearly cannot fit the model's window, else None.

    A rough count (four characters a token). It only stops a call that is sure
    to fail; the provider still decides a close one.
    """
    try:
        info = client.router.registry.get_model_info(model)
        window = getattr(info, "context_length", None)
    except Exception:
        return None
    if not isinstance(window, int) or window <= 0:
        return None
    need = chars // 4 + max_tokens
    if need <= window:
        return None
    return (
        f"Error: the input is about {chars // 4:,} tokens and the answer may use {max_tokens:,}, "
        f"but {model} holds {window:,}. Pick a model with a larger context (list_available_models) "
        "or send less."
    )


def _save_target(save_to: str):
    """(resolved path, None) for a new file the reply may be written to, or (None, error).

    Checked before the model is called, so a bad path costs no tokens. An
    existing file is refused: this tool has no way to show what it would
    replace.
    """
    from core.tools.paths import root_mismatch_hint, safe_write_path

    try:
        resolved = safe_write_path(save_to)
    except ValueError as e:
        return None, f"Error: {e}{root_mismatch_hint(save_to)}"
    if resolved.exists():
        return None, (
            f"Error: save_to target {save_to} already exists. Give a new file name, " "or remove the old file first."
        )
    return resolved, None


def _reply_body(text: str) -> str:
    """A successful result without its first line, the "[model via provider]" header."""
    return text.split("\n", 1)[1] if "\n" in text else ""


def _save_reply(resolved, save_to: str, body: str) -> str:
    """Write the reply to the file. Returns the line that reports it."""
    from core.tools.atomic import atomic_write

    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(resolved, body)
    except Exception as e:
        return f"\n\n[The reply was NOT saved to {save_to}: {e}. It is above; write it with file_write.]"
    return f"\n\n[The reply above ({len(body):,} characters) is saved as it is in {save_to}.]"


def _dispatch_chat(
    client, loop, model: str, messages: list, session_id: str = "", timeout: float = _CALL_TIMEOUT_S
) -> tuple[str, str | None]:
    """One chat attempt. Returns (text, None) on success or (reason, class)
    on failure, where class is `_FATAL` or `_TRANSIENT`.

    A 200 with an empty body is a failure here, not a success: a provider
    returning no content (observed with kimi-k2.5, 2026-08-19) used to come
    back as "[model via provider]\\n" — success-shaped nothing the agent
    could not distinguish from an answer.
    """
    future = None
    try:
        # The call's usage row is booked by LLMClient.chat under this
        # session, tagged call_model.
        future = asyncio.run_coroutine_threadsafe(
            client.chat(
                messages,
                model=model,
                max_tokens=_max_tokens(),
                session_id=session_id,
                usage_source="call_model",
            ),
            loop,
        )
        resp = future.result(timeout=timeout)
    except Exception as e:
        if isinstance(e, concurrent.futures.TimeoutError) and future is not None and not future.done():
            # Our own time limit, not an error from the provider. Stop the
            # request: left running, it kept a provider slot and, on a paid
            # model, went on producing tokens nobody would read.
            future.cancel()
            msg = f"timeout after {int(timeout)} s"
        else:
            msg = str(e) or e.__class__.__name__
        cls = _FATAL if any(tok in msg.lower() for tok in _BAD_MODEL_ERR) else _TRANSIENT
        return f"calling {model} failed — {msg}", cls
    if not (resp.content or "").strip():
        usage = getattr(resp, "usage", None)
        finish = getattr(resp, "finish_reason", "") or "unknown"
        text = (
            f"calling {model} returned an empty response (finish_reason={finish}, "
            f"prompt={int(getattr(usage, 'prompt_tokens', 0) or 0)}, "
            f"completion={int(getattr(usage, 'completion_tokens', 0) or 0)})"
        )
        if finish == "length":
            text += "; the output budget went to reasoning; retry once or pass fallback_model"
        return text, _TRANSIENT
    return f"[{resp.model} via {resp.provider}{_cost_suffix(resp)}]\n{resp.content}", None


def _max_tokens() -> int:
    return int(getattr(settings, "call_model_max_tokens", 8192) or 8192)


def _cost_suffix(resp) -> str:
    """The cost part of the result line (", ~$0.0012"), or "" when the price is unknown."""
    try:
        from core.llm.pricing import estimate

        u = resp.usage
        cost = estimate(resp.model, u.prompt_tokens, u.completion_tokens, u.cache_read_tokens, u.cache_write_tokens)
    except Exception:
        return ""
    if cost is None:
        return ""
    return ", free" if cost == 0 else f", ~${cost:.4f}"


def _available_model_ids(client, loop, cap: int = 30) -> str:
    """Best-effort one-line hint of callable model ids for error messages."""
    if loop is None:
        return "Call list_available_models to see valid ids."
    try:
        future = asyncio.run_coroutine_threadsafe(client.list_models(), loop)
        models = future.result(timeout=15)
    except Exception:
        return "Call list_available_models to see valid ids."
    ids = [m.id for m in (models or [])][:cap]
    if not ids:
        return "Call list_available_models to see valid ids."
    return "Available models: " + ", ".join(ids) + " — pass one of these ids exactly, or use list_available_models."


def list_available_models(_context: dict | None = None) -> str:
    """List all available models across providers."""
    from core.llm.client import get_llm_client

    client = get_llm_client()

    try:
        ctx = _context or {}
        loop = ctx.get("_loop") or asyncio.get_running_loop()
        future = asyncio.run_coroutine_threadsafe(client.list_models(), loop)
        models = future.result(timeout=30)
    except Exception as e:
        return f"Error listing models: {e}"

    if not models:
        return "No models available."

    from core.llm import pricing

    current = settings.llm_model
    sid = ctx.get("session_id", "")
    if sid:
        try:
            current = (db.get_session(sid) or {}).get("model_override") or current
        except Exception:
            pass
    lines = []
    headline = pricing.default_choice_line(models)
    if headline:
        lines.append(headline)
    lines += [f"Current: {current}", "LOCAL models are free; PAID ones bill per token (USD per 1M tokens).", ""]
    lines.extend(pricing.catalog_lines(models, current=current))
    return "\n".join(lines)


def call_model(
    model: str,
    prompt: str,
    system: str = "",
    image_path: str = "",
    fallback_model: str = "",
    files: list | str | None = None,
    save_to: str = "",
    _context: dict | None = None,
) -> str:
    """Make a one-shot call to a specific model. Supports vision via image_path.

    `fallback_model` is dispatched once when the primary fails transiently
    (empty body, timeout, connection); a fatal failure (bad model id) returns
    immediately — no fallback could fix it.

    `files` are workspace text files the harness reads and puts before the
    prompt. `save_to` is a new workspace file that receives the reply as the
    model wrote it.
    """
    from core.llm.client import get_llm_client

    client = get_llm_client()
    ctx = _context or {}
    try:
        loop = ctx.get("_loop") or asyncio.get_running_loop()
    except RuntimeError:
        loop = None  # no running loop (e.g. sync unit test) — chat call below handles it

    # Validate/canonicalize the model up front so a bad id returns an actionable
    # list instead of an opaque provider error. Mirrors switch_model: an id with
    # no "/" that the registry doesn't know can't be OpenRouter and Ollama
    # doesn't have it either — reject early with the valid options. Ids that
    # look like OpenRouter ("vendor/model") are allowed through and validated by
    # the provider (handled in the except below).
    try:
        resolved = client.router.registry.resolve_model_id(model)
        info = client.router.registry.get_model_info(resolved)
        if info is not None:
            model = resolved
        elif client.router.registry.resolve_provider(resolved) != "openrouter":
            # "Error:" prefix so the executor flags this was_error (stuck
            # detection keys on it); a bare "Model not found" reads as success.
            return f"Error: model '{model}' not found. {_available_model_ids(client, loop)}"
    except Exception:
        pass  # best-effort — fall through and let the provider decide

    # Everything that can refuse the call is checked before the model is
    # asked: a wrong path must not cost tokens on a paid model.
    paths = _as_path_list(files)
    if isinstance(paths, str):
        return paths
    if paths:
        block, err = _read_files_block(paths)
        if err:
            return err
        prompt = f"{block}\n\n{prompt}"
    overflow = _context_overflow(client, model, len(prompt) + len(system or ""), _max_tokens())
    if overflow:
        return overflow
    save_path = None
    save_to = (save_to or "").strip()
    if save_to:
        save_path, err = _save_target(save_to)
        if err:
            return err

    messages = []
    if system:
        messages.append({"role": "system", "content": system})

    if image_path:
        import base64
        from pathlib import Path

        # Resolve from workspace first, then try absolute
        # The session's own root: the shared workspace, or an incognito
        # session's folder.
        from core.tools import paths as _paths

        img = _paths.workspace() / image_path
        if not img.exists():
            img = Path(image_path)
        if not img.exists():
            return f"Error: Image not found: {image_path}"

        ext = img.suffix.lower().lstrip(".")
        mime = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
        }.get(ext, "image/jpeg")
        # Same fit as a picture in the conversation. A tall contact sheet at
        # full size got a 400 from one provider and empty replies from another.
        from core.context.compiler import _fit_image

        data, fitted_mime = _fit_image(img.read_bytes(), f".{ext}", int(getattr(settings, "image_max_edge", 0) or 0))
        mime = fitted_mime or mime
        img_b64 = base64.b64encode(data).decode()

        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img_b64}"}},
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": prompt})

    session_id = ctx.get("session_id", "")
    has_fallback = bool(fallback_model and fallback_model != model)
    first_timeout = _CALL_TIMEOUT_WITH_FALLBACK_S if has_fallback else _CALL_TIMEOUT_S
    text, err_class = _dispatch_chat(client, loop, model, messages, session_id, timeout=first_timeout)
    if err_class is None:
        return text + (_save_reply(save_path, save_to, _reply_body(text)) if save_path else "")
    # "Error:" prefix so the executor records was_error (feeds stuck
    # detection). A model-not-found/invalid error is unrecoverable by
    # retrying with a different guess — surface the real options so the
    # agent self-corrects instead of looping on hallucinated ids.
    if err_class == _FATAL:
        return f"Error: {text} [{_FATAL}]\n{_available_model_ids(client, loop)}"
    if has_fallback:
        fb_text, fb_class = _dispatch_chat(
            client, loop, fallback_model, messages, session_id, timeout=_FALLBACK_TIMEOUT_S
        )
        if fb_class is None:
            saved = _save_reply(save_path, save_to, _reply_body(fb_text)) if save_path else ""
            return f"(primary {text} [{_TRANSIENT}]; answered by fallback {fallback_model})\n{fb_text}{saved}"
        return f"Error: {text} [{_TRANSIENT}]; fallback {fb_text} [{fb_class}]"
    return f"Error: {text} [{_TRANSIENT}]{_timeout_hint(text, model)}"


def _timeout_hint(text: str, model: str) -> str:
    """What to do after a timeout. "[transient]" alone read as "try again":
    an agent called a model that could not answer in time six times, two
    minutes each."""
    if "timeout" not in text.lower():
        return ""
    return (
        f"\nThe model '{model}' did not answer in time. Another try with the same model and "
        "the same input will most likely time out again. Use a different model "
        "(list_available_models), or send a smaller input."
    )


def switch_model(model: str, reason: str = "", scope: str = "turn", _context: dict | None = None) -> str:
    """Switch the active LLM model.

    scope="turn" (default): temporary — the previous model is restored after
    the current agent turn completes.  scope="session": persists as the
    session's model override until the session ends or the model is switched
    again.  User-initiated switches (via the API) are permanent.
    """
    scope = (scope or "turn").strip().lower()
    if scope not in ("turn", "session"):
        return f"Invalid scope '{scope}': must be 'turn' or 'session'."
    # Resolve the session to apply per-session override instead of mutating global state.
    session_id = (_context or {}).get("session_id", "")
    session = None
    if session_id:
        try:
            from sessions.manager import get_manager

            session = get_manager().get(session_id)
        except Exception:
            pass

    # Refresh registry first so resolve_model_id has current data, then
    # canonicalize the requested model ID (e.g. "claude-haiku-4.5" →
    # "anthropic/claude-haiku-4.5") and validate it actually exists.
    client = None
    loop = None
    try:
        from core.llm.client import get_llm_client

        client = get_llm_client()
        ctx = _context or {}
        loop = ctx.get("_loop") or asyncio.get_running_loop()

        try:
            future = asyncio.run_coroutine_threadsafe(client.refresh_registry(), loop)
            future.result(timeout=30)
        except Exception:
            pass  # Non-critical — registry will fall back to heuristic

        resolved = client.router.registry.resolve_model_id(model)
        model_info = client.router.registry.get_model_info(resolved)
        if model_info is None:
            # Model not in registry. If it has no "/" it can't be OpenRouter and
            # Ollama doesn't know it either — return a helpful error.
            provider_guess = client.router.registry.resolve_provider(resolved)
            if provider_guess != "openrouter":
                return (
                    f"Model '{model}' not found in the model registry. "
                    f"Use list_available_models to see available options."
                )
            # Has "/" — might be a valid OpenRouter model not in the whitelist;
            # allow it through and let OpenRouter reject it if invalid.
        else:
            model = resolved  # use canonical ID
    except Exception:
        pass  # If resolution fails, proceed with raw name (best-effort)

    if session is not None:
        # Per-session switch — no global mutation.
        old_override = session.model_override
        db.record_model_selection(
            session.session_id, old_override, model, source="agent_" + scope, persist=scope == "session"
        )
        if scope == "session":
            # Persistent switch: cancel any pending turn-end restore so the
            # manager doesn't revert this override when the turn completes.
            session._model_before_agent_switch = None
            session._budget_before_agent_switch = None
        elif session._model_before_agent_switch is None:
            # Save previous override on first switch; "" is a sentinel for "no override was set".
            session._model_before_agent_switch = old_override if old_override is not None else ""
            session._budget_before_agent_switch = (
                session.context_budget_override if session.context_budget_override is not None else -1
            )
        old_display = old_override or settings.llm_model
        session.model_override = model
    else:
        # Fallback for edge cases where no session context is available.
        old_display = settings.llm_model
        settings.llm_model = model

    # Query context length and scope the new budget to the session (not global)
    # so concurrent sessions on different-sized models don't clobber each other.
    new_budget = (
        session.context_budget_override
        if session is not None and session.context_budget_override
        else settings.context_budget
    )
    try:
        if client and loop:
            future = asyncio.run_coroutine_threadsafe(client.get_model_info(model), loop)
            info = future.result(timeout=30)
            new_budget = int(info.context_length * 0.9)
    except Exception:
        pass

    if session is not None:
        session.context_budget_override = new_budget
    # No-session fallback: deliberately no global settings.context_budget
    # mutation — per-session derivation at turn start (core/llm/budget)
    # already picks up the new model's window, and the setting is the
    # user's manual fallback, not a scratch variable.

    if session is not None and scope == "session":
        durability = "persists for the rest of this session"
    else:
        durability = "temporary for this turn"
    return f"Switched from {old_display} to {model} ({durability}, budget: {new_budget:,} tokens)"


def register(reg) -> None:
    common = {"category": "model", "source": "extension"}
    tags = ["model", "llm", "switch", "provider", "ai"]

    reg.register(
        name="list_available_models",
        func=list_available_models,
        description="List all available LLM models across providers with capabilities.",
        parameters={"type": "object", "properties": {}},
        tags=tags + ["list", "available"],
        timeout=30,
        parallel_safe=True,
        **common,
    )
    reg.register(
        name="call_model",
        func=call_model,
        description=(
            "Make a one-shot call to a specific model. Supports vision via image_path for multimodal models. "
            "To send workspace files, name them in `files`: they are read for you, so never copy a file "
            "into the prompt. `save_to` writes the reply to a file as the model wrote it. "
            "Use the local model first. A paid model only for a capability the local model lacks, or when "
            "the user asks for it; then the cheapest listed model that can do it (list_available_models "
            "shows LOCAL/PAID and prices)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "Model ID"},
                "prompt": {"type": "string", "description": "Prompt text"},
                "system": {"type": "string", "description": "System prompt (optional)"},
                "image_path": {"type": "string", "description": "Path to image file in workspace (for vision models)"},
                "fallback_model": {
                    "type": "string",
                    "description": "Model ID to try once if the primary fails transiently "
                    "(empty response, timeout). Not dispatched on a bad model id.",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Workspace text files to send. Each goes before the prompt in "
                    f'<file name="..."> tags. At most {_FILES_MAX} files, {_FILES_MAX_CHARS:,} characters together.',
                },
                "save_to": {
                    "type": "string",
                    "description": "New workspace file for the reply (optional). The reply is still returned.",
                },
            },
            "required": ["model", "prompt"],
        },
        tags=tags + ["call", "query", "ask", "vision", "image"],
        timeout=_TOOL_TIMEOUT_S,
        # One remote request with no shared state. Run one by one, three calls
        # that each timed out held the round for the sum of their limits.
        parallel_safe=True,
        safety_level="safe",
        **common,
    )
    reg.register(
        name="switch_model",
        func=switch_model,
        description=(
            "Switch the active LLM model. By default the switch is temporary and reverts when the "
            "current turn ends; pass scope='session' to keep it for the rest of the session (e.g. when "
            "the user asks to switch models for the session/conversation). Adjusts context budget to "
            "the new model's capacity."
        ),
        parameters={
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "Model ID to switch to"},
                "reason": {"type": "string", "description": "Why switching"},
                "scope": {
                    "type": "string",
                    "enum": ["turn", "session"],
                    "description": "'turn' (default): revert to the previous model when this turn ends. "
                    "'session': keep the new model for the rest of the session.",
                },
            },
            "required": ["model"],
        },
        tags=tags + ["switch", "change", "use"],
        timeout=60,
        parallel_safe=False,
        safety_level="safe",
        **common,
    )
