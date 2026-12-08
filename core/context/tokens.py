"""Pernix — Token estimation with tiktoken (optional) and char fallback."""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from core.llm.types import extract_tool_call_fields

logger = logging.getLogger("pernix.context.tokens")

# tiktoken downloads cl100k_base (1.7MB) from a Microsoft CDN on first use and
# caches it in a temp directory keyed by hash. In a container that temp
# directory is ephemeral, so every rebuild re-downloaded it — 40s on the first
# turn after a deploy, measured, on the request path, and a hard internet
# dependency for an otherwise self-contained box. Point the cache at the
# persistent data directory instead: downloaded once, ever. An operator who
# has already set TIKTOKEN_CACHE_DIR keeps their choice.
_TIKTOKEN_CACHE = Path("data/cache/tiktoken")


def _prepare_tiktoken_cache() -> None:
    if os.environ.get("TIKTOKEN_CACHE_DIR"):
        return
    try:
        _TIKTOKEN_CACHE.mkdir(parents=True, exist_ok=True)
        os.environ["TIKTOKEN_CACHE_DIR"] = str(_TIKTOKEN_CACHE.resolve())
    except Exception as e:  # read-only FS, odd permissions — fall back to the default
        logger.debug("tiktoken cache dir unavailable (%s); using the library default", e)


class TokenEstimator:
    """Estimates token counts for text and messages.

    Primary: tiktoken cl100k_base (~2% accuracy).
    Fallback: content-type-adjusted character heuristic (~15% accuracy).
    """

    def __init__(self):
        self._enc = None
        _prepare_tiktoken_cache()
        try:
            import tiktoken

            self._enc = tiktoken.get_encoding("cl100k_base")
            logger.info("Token estimator: using tiktoken cl100k_base")
        except ImportError:
            logger.info("Token estimator: tiktoken unavailable, using char heuristic")
        except Exception as e:
            # get_encoding also reaches the network on a cold cache. Only
            # ImportError was caught, so an offline box (or a CDN hiccup)
            # raised straight out of the constructor and took the turn with
            # it, when the heuristic was right there.
            logger.warning("Token estimator: tiktoken load failed (%s: %s), using char heuristic", type(e).__name__, e)

    def count(self, text: str) -> int:
        """Count tokens in a text string."""
        if not text:
            return 0
        if self._enc:
            # disallowed_special=() is load-bearing, not a tuning knob. tiktoken
            # defaults to raising on any special-token *string* ("<|endoftext|>",
            # "<|im_start|>", ...), and this counter runs over every message on
            # every compile. A tool result that merely quotes one — a HuggingFace
            # model listing, a tokenizer config, a conversation about prompts —
            # otherwise raises here and kills the turn before it starts, which
            # bricks the session permanently: the text is in the transcript, so
            # every later turn dies on the same message. Counting it as ordinary
            # text is also the more accurate answer, because providers escape
            # these sequences rather than honouring them as control tokens.
            return len(self._enc.encode(text, disallowed_special=()))
        return self._count_heuristic(text)

    def _count_heuristic(self, text: str) -> int:
        """Content-type adjusted character heuristic."""
        if not text:
            return 0
        # Code-like content has shorter tokens on average
        sample = text[:200]
        if any(
            sample.startswith(p)
            for p in (
                "{",
                "[",
                "def ",
                "class ",
                "import ",
                "from ",
                "async ",
                "function ",
                "const ",
                "let ",
                "var ",
                "<",
                "CREATE ",
                "SELECT ",
            )
        ):
            return int(len(text) / 3.3)
        return len(text) // 4

    def count_message(self, msg: dict, with_reasoning: bool = False) -> int:
        """Count tokens for a full chat message including overhead.

        `with_reasoning` adds the row's stored reasoning, for a row whose
        thinking will be echoed back to the model (it is prompt too).
        """
        total = 4  # per-message overhead (role, separators)
        if with_reasoning:
            reasoning = msg.get("reasoning")
            if isinstance(reasoning, str) and reasoning:
                total += self.count(reasoning)
        content = msg.get("content") or ""

        if isinstance(content, list):
            # Multipart content (vision)
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        total += self.count(part.get("text", ""))
                    elif part.get("type") == "image_url":
                        total += estimate_image_tokens(part)
                else:
                    total += self.count(str(part))
        else:
            total += self.count(content)

        # Tool calls in assistant messages
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            if isinstance(tool_calls, str):
                total += self.count(tool_calls)
            elif isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    _, name, args = extract_tool_call_fields(tc)
                    total += self.count(name)
                    if not isinstance(args, str):
                        args = json.dumps(args)
                    total += self.count(args)

        return total

    def count_messages(self, messages: list[dict]) -> int:
        """Count total tokens across all messages."""
        return sum(self.count_message(m) for m in messages)


# ---------------------------------------------------------------------------
# Images and per-model correction
# ---------------------------------------------------------------------------

# A flat 85 per picture was the old estimate. A vision model reads one token
# per patch, so a 512 px picture is ~370 tokens and a 2048 px one ~3,300:
# the compiler under-counted by thousands and the window could overflow.
_AUDIO_PART_TOKENS = 85  # audio is out of scope; no audio model is configured
_IMAGE_OVERHEAD_TOKENS = 32  # start/end markers around the patches
_HEADER_B64_CHARS = 64 * 1024  # enough base64 for any PNG/JPEG/WebP/GIF header
_IMAGE_CACHE_MAX = 256
_image_token_cache: dict[tuple[int, int, int], int] = {}

_UNFITTED_EDGE_CAP = 2048

_FACTOR_MIN = 0.8
_FACTOR_MAX = 1.5


def _setting(name: str, default):
    try:
        from config import settings

        return getattr(settings, name, default)
    except Exception:
        return default


def _patch_px() -> int:
    try:
        px = int(_setting("image_token_patch_px", 28) or 28)
    except (TypeError, ValueError):
        px = 28
    return max(px, 1)


def _image_size(url: str) -> tuple[int, int] | None:
    """Width and height from a base64 data URL, reading only its header."""
    if not url.startswith("data:"):
        return None
    head, sep, data = url.partition(",")
    if not sep or ";base64" not in head:
        return None
    chunk = data[:_HEADER_B64_CHARS]
    chunk = chunk[: len(chunk) - len(chunk) % 4]
    try:
        raw = base64.b64decode(chunk, validate=False)
        from PIL import Image

        # Image.open reads the header only; it does not decode the pixels,
        # so a truncated payload is enough.
        with Image.open(io.BytesIO(raw)) as img:
            w, h = img.size
    except Exception:  # bad base64, unknown format, no PIL: size unknown
        return None
    if w <= 0 or h <= 0:
        return None
    return int(w), int(h)


def estimate_image_tokens(part: dict) -> int:
    """Tokens one `image_url` part costs a vision model, over- rather than under-estimated.

    ceil(w/P) * ceil(h/P) + overhead, P = settings.image_token_patch_px. When
    the size cannot be read (remote URL, broken data) assume the largest
    picture the compiler sends: a square at image_max_edge.
    """
    image = part.get("image_url")
    url = image.get("url", "") if isinstance(image, dict) else (image if isinstance(image, str) else "")
    url = url or ""
    if url.startswith("data:audio/"):
        return _AUDIO_PART_TOKENS
    px = _patch_px()
    key = (len(url), hash(url), px)
    cached = _image_token_cache.get(key)
    if cached is not None:
        return cached
    try:
        max_edge = int(_setting("image_max_edge", 2048) or 0)
    except (TypeError, ValueError):
        max_edge = 0
    size = _image_size(url)
    if size is None:
        edge = max_edge or _UNFITTED_EDGE_CAP
        size = (edge, edge)
    w, h = size
    if not max_edge:
        # Fitting is off: the server scales a huge picture down itself, so
        # count no more than a 2048 px square rather than the raw pixels.
        w, h = min(w, _UNFITTED_EDGE_CAP), min(h, _UNFITTED_EDGE_CAP)
    tokens = math.ceil(w / px) * math.ceil(h / px) + _IMAGE_OVERHEAD_TOKENS
    if len(_image_token_cache) >= _IMAGE_CACHE_MAX:
        _image_token_cache.clear()
    _image_token_cache[key] = tokens
    return tokens


# Learned correction (2026-12-07): cl100k ran 12-15 % under the provider's
# own prompt count, so compaction fired late. Each round the agent reports
# (our estimate, the provider's prompt_tokens); the ratio is learned per model.
_LEARN_MIN_ESTIMATE = 2000
_LEARN_MIN_SAMPLES = 3
_LEARN_ALPHA = 0.3
_LEARN_MARGIN = 0.03
_LEARN_STEP = 0.05


@dataclass
class _Ratio:
    ema: float = 0.0
    samples: int = 0
    factor: float = 1.0  # ratchet: only ever increases within a process


_learned: dict[str, _Ratio] = {}
_learned_lock = threading.Lock()


def _reset_learned() -> None:
    """Forget every learned ratio (tests)."""
    with _learned_lock:
        _learned.clear()


def observe_ratio(model: str, estimated: int, actual: int) -> None:
    """Record one round's (our estimate, provider prompt_tokens) for `model`.

    Keeps an EMA of actual/estimated. From _LEARN_MIN_SAMPLES samples the
    factor is (ratio + margin) rounded up to the next 0.05, clamped to
    [1.0, _FACTOR_MAX], and it only ever rises: a stable factor keeps the
    history budget, the trim boundary and the prefix cache from moving. Not
    persisted; relearned within a few rounds after a restart.
    """
    if not model or not estimated or estimated < _LEARN_MIN_ESTIMATE or not actual or actual <= 0:
        return
    sample = actual / estimated
    if not math.isfinite(sample):
        return
    with _learned_lock:
        r = _learned.setdefault(model, _Ratio())
        r.ema = sample if r.samples == 0 else _LEARN_ALPHA * sample + (1 - _LEARN_ALPHA) * r.ema
        r.samples += 1
        if r.samples < _LEARN_MIN_SAMPLES:
            return
        steps = math.ceil(round((r.ema + _LEARN_MARGIN) / _LEARN_STEP, 6))
        candidate = min(max(round(steps * _LEARN_STEP, 2), 1.0), _FACTOR_MAX)
        if candidate <= r.factor:
            return
        old, r.factor = r.factor, candidate
        logger.info(
            "token estimate factor for %s: %.2f -> %.2f (n=%d, ratio %.3f)", model, old, candidate, r.samples, r.ema
        )


def _learned_factor(model: str) -> float:
    with _learned_lock:
        r = _learned.get(model)
        return r.factor if r is not None else 1.0


def model_factor(model: str | None) -> float:
    """Per-model correction for the cl100k estimate.

    The estimator is cl100k for every model; a model whose tokenizer packs
    text less tightly needs a factor > 1. An explicit
    settings.token_estimate_factors entry wins (clamped so a typo cannot
    starve or overflow the window); otherwise the factor learned from the
    provider's own counts (observe_ratio), else 1.0.
    """
    if not model:
        return 1.0
    factors = _setting("token_estimate_factors", None) or {}
    raw = None
    if isinstance(factors, dict):
        raw = factors.get(model)
        if raw is None and "/" in model:
            raw = factors.get(model.rsplit("/", 1)[-1])
    if raw is None:
        return _learned_factor(model)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(value) or value <= 0:
        return 1.0
    return min(max(value, _FACTOR_MIN), _FACTOR_MAX)


# Module-level singleton
_estimator: TokenEstimator | None = None


def get_estimator() -> TokenEstimator:
    """Get or create the singleton TokenEstimator."""
    global _estimator
    if _estimator is None:
        _estimator = TokenEstimator()
    return _estimator
