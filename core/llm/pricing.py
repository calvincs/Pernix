"""Model prices, paid/local marks and the cheapest-capable catalog.

Prices are USD per 1M tokens, keys `in`, `out` and optionally `cache_read`,
`cache_write`. Where a price comes from, first match wins:

1. `settings.model_prices[model]`, the manual override;
2. a self-hosted model the registry knows: free;
3. the OpenRouter `/models` catalog this process fetched;
4. the disk copy of that catalog (`model_prices_cache.json` next to the DB);
5. nothing: the price is unknown (None).

OpenRouter's catalog carries `pricing.prompt` / `pricing.completion` /
`pricing.input_cache_read` / `pricing.input_cache_write` as USD-per-token
strings; a negative value (router pseudo-models) means "not fixed" and is
treated as unknown. A hosted OpenAI endpoint publishes no prices, so its
models are priced through the override only.

Nothing here routes or switches models. It prices rows and describes the
catalog; the agent chooses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

from config import settings

logger = logging.getLogger("pernix.llm.pricing")

CACHE_NAME = "model_prices_cache.json"
_PRICE_KEYS = ("in", "out", "cache_read", "cache_write")
FREE = {"in": 0.0, "out": 0.0, "cache_read": 0.0, "cache_write": 0.0}

_lock = threading.Lock()
_catalog: dict[str, dict] = {}  # prices from the catalog this process fetched
_disk: dict = {}  # last disk copy read: {"fetched_at": float, "prices": {...}}
_disk_mtime: float = -1.0
_refresh_task: asyncio.Task | None = None
_last_failed_at: float = 0.0
# After a failed refetch (offline box, provider down) wait this long before
# trying again, so a stale copy does not cost a request on every scout run.
REFETCH_BACKOFF_S = 600.0
# The disk copy of the catalog is refetched once it is this many hours old.
MODEL_PRICE_REFRESH_HOURS = 24


def cache_path() -> Path:
    """The disk copy sits next to the sessions DB (data/ on a real box, the
    test's temp dir under pytest)."""
    return Path(settings.db_path).parent / CACHE_NAME


# ---------------------------------------------------------------------------
# Catalog prices
# ---------------------------------------------------------------------------


def _per_million(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v or v < 0:  # NaN, or OpenRouter's -1 for "not fixed"
        return None
    return _clean_price(v * 1_000_000.0)


def _clean_price(v: float) -> float:
    """Drop float noise from a per-1M price (0.09999999999999999 -> 0.1).

    Four decimals, or four significant digits below 0.001, so a tiny real
    price keeps its precision and never rounds to free.
    """
    if 0 < v < 0.001:
        return float(f"{v:.4g}")
    return round(v, 4)


def prices_from_catalog(models) -> dict[str, dict]:
    """{model id: per-1M prices} from OpenRouter /models `data` entries."""
    out: dict[str, dict] = {}
    for m in models or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        pricing = m.get("pricing")
        if not mid or not isinstance(pricing, dict):
            continue
        p_in = _per_million(pricing.get("prompt"))
        p_out = _per_million(pricing.get("completion"))
        if p_in is None or p_out is None:
            continue
        entry = {"in": p_in, "out": p_out}
        for src, key in (("input_cache_read", "cache_read"), ("input_cache_write", "cache_write")):
            v = _per_million(pricing.get(src))
            if v is not None:
                entry[key] = v
        out[str(mid)] = entry
    return out


def record_catalog(models) -> int:
    """Keep the prices of a good /models fetch in memory and on disk.

    Called by the OpenRouter provider after each successful fetch. An empty
    or priceless list changes nothing, so a bad fetch never erases the copy.
    """
    prices = prices_from_catalog(models)
    if not prices:
        return 0
    with _lock:
        _catalog.clear()
        _catalog.update(prices)
    _write_disk(prices)
    return len(prices)


def _write_disk(prices: dict) -> None:
    global _disk_mtime
    path = cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps({"fetched_at": time.time(), "prices": prices}))
        os.replace(tmp, path)  # atomic: a reader never sees half a file
        with _lock:
            _disk_mtime = -1.0  # re-read on next use
    except OSError as e:
        logger.warning("model price cache not written: %s", e)


def _load_disk() -> dict:
    global _disk, _disk_mtime
    path = cache_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    with _lock:
        if mtime == _disk_mtime:
            return _disk
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("prices"), dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    with _lock:
        _disk, _disk_mtime = data, mtime
    return data


def disk_age_hours() -> float | None:
    """Hours since the disk copy was fetched, or None when there is none."""
    data = _load_disk()
    try:
        return max(0.0, (time.time() - float(data["fetched_at"])) / 3600.0)
    except (KeyError, TypeError, ValueError):
        return None


async def maybe_refresh(force: bool = False) -> bool:
    """Refetch the OpenRouter catalog when the disk copy is stale.

    Sends nothing but the provider's existing request. A failed fetch keeps
    the old copy. True when fresh prices were recorded.
    """
    if not getattr(settings, "model_price_auto_fetch", True):
        return False
    hours = float(MODEL_PRICE_REFRESH_HOURS or 24)
    age = disk_age_hours()
    if not force and age is not None and age < hours:
        return False
    global _last_failed_at
    if not force and time.monotonic() - _last_failed_at < REFETCH_BACKOFF_S and _last_failed_at:
        return False
    try:
        from core.llm.client import get_llm_client

        provider = getattr(get_llm_client().router, "_openrouter", None)
        if provider is None or not getattr(provider, "available", False):
            return False
        refresh = getattr(provider, "refresh_catalog", None)
        if refresh is None:
            return False
        ok = bool(await refresh())
    except Exception as e:
        logger.debug("model price refresh failed: %s", e)
        ok = False
    _last_failed_at = 0.0 if ok else time.monotonic()
    return ok


def schedule_refresh() -> None:
    """Fire-and-forget maybe_refresh from a running loop (scout's listing)."""
    global _refresh_task
    if not getattr(settings, "model_price_auto_fetch", True):
        return
    if _refresh_task is not None and not _refresh_task.done():
        return
    try:
        _refresh_task = asyncio.get_running_loop().create_task(maybe_refresh())
    except RuntimeError:
        pass


# ---------------------------------------------------------------------------
# Price lookup and cost
# ---------------------------------------------------------------------------


def _normalize(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    try:
        p_in = float(entry.get("in") or 0.0)
        p_out = float(entry.get("out") or 0.0)
    except (TypeError, ValueError):
        return None
    if p_in < 0 or p_out < 0:
        return None
    out = {"in": p_in, "out": p_out}
    for key in ("cache_read", "cache_write"):
        if entry.get(key) is None:
            continue
        try:
            v = float(entry[key])
        except (TypeError, ValueError):
            continue
        if v >= 0:
            out[key] = v
    return out


def _tags_entry(model: str) -> dict:
    entry = (getattr(settings, "model_tags", None) or {}).get(model)
    return entry if isinstance(entry, dict) else {}


def _router():
    try:
        from core.llm.client import get_llm_client

        return get_llm_client().router
    except Exception:
        return None


def _provider_is_self_hosted(provider_name: str, model: str) -> bool:
    if provider_name == "ollama":
        return True
    router = _router()
    if provider_name == "openai":
        prov = getattr(router, "_providers", {}).get("openai") if router is not None else None
        return bool(getattr(prov, "self_hosted", False))
    if provider_name or router is None:
        return False
    try:
        return bool(router.is_self_hosted(model))
    except Exception:
        return False


def _known_info(model: str):
    router = _router()
    registry = getattr(router, "registry", None)
    try:
        return registry.get_model_info(model) if registry is not None else None
    except Exception:
        return None


def is_paid(model: str, provider: str = "") -> bool:
    """True for a model that runs off this machine's own servers.

    `model_tags[model].paid` overrides. Without a provider name the live
    router decides.
    """
    tag = _tags_entry(model)
    if "paid" in tag:
        return bool(tag["paid"])
    if not provider:
        info = _known_info(model)
        provider = getattr(info, "provider", "") if info is not None else ""
    return not _provider_is_self_hosted(provider, model)


def paid_status(model: str) -> bool | None:
    """is_paid() for a model the catalog or `model_tags` knows; None when
    neither knows it, so a caller can tell "unknown" from "self-hosted"."""
    if not model:
        return None
    tag = _tags_entry(model)
    if "paid" in tag:
        return bool(tag["paid"])
    info = _known_info(model)
    if info is None:
        return None
    return is_paid(model, getattr(info, "provider", ""))


def price_for(model: str) -> dict | None:
    """Per-1M prices for a model, or None when the price is unknown."""
    if not model:
        return None
    override = (getattr(settings, "model_prices", None) or {}).get(model)
    if override is not None:
        p = _normalize(override)
        if p is not None:
            return p
    # A model the registry knows as self-hosted is free, even when a hosted
    # catalog happens to list the same id.
    info = _known_info(model)
    if info is not None and not is_paid(model, getattr(info, "provider", "")):
        return dict(FREE)
    if _tags_entry(model).get("paid") is False:
        return dict(FREE)
    with _lock:
        p = _catalog.get(model)
    if p:
        return dict(p)
    p = _normalize((_load_disk().get("prices") or {}).get(model))
    return p


def estimate(model: str, prompt: int, completion: int, cache_read: int = 0, cache_write: int = 0) -> float | None:
    """USD for one call, or None for an unpriced model. Never negative.

    Cached prompt tokens are billed at the cache rates; a missing cache rate
    falls back to the prompt rate.
    """
    try:
        p = price_for(model)
        if p is None:
            return None
        prompt, completion = int(prompt or 0), int(completion or 0)
        cache_read, cache_write = max(0, int(cache_read or 0)), max(0, int(cache_write or 0))
        uncached = max(0, prompt - cache_read - cache_write)
        rate_in = p["in"]
        cost = (
            uncached * rate_in
            + cache_read * p.get("cache_read", rate_in)
            + cache_write * p.get("cache_write", rate_in)
            + completion * p["out"]
        )
        return max(0.0, cost / 1_000_000.0)
    except Exception:
        return None


def blended(p: dict | None) -> float | None:
    """One number to sort by: (3*in + out) / 4 per 1M."""
    if not p:
        return None
    return (3.0 * p["in"] + p["out"]) / 4.0


def money(v: float) -> str:
    return f"${v:.2f}" if v >= 0.1 or v == 0 else f"${v:.4f}".rstrip("0")


def price_text(p: dict | None) -> str:
    if p is None:
        return "price unknown"
    return f"{money(p['in'])} in / {money(p['out'])} out per 1M"


# ---------------------------------------------------------------------------
# Catalog: tags, tier, cheapest capable
# ---------------------------------------------------------------------------


def describe(info) -> dict:
    """What a catalog row needs: paid, price, tier and capability tags."""
    mid = getattr(info, "id", "")
    provider = getattr(info, "provider", "")
    paid = is_paid(mid, provider)
    price = price_for(mid) if paid else dict(FREE)
    if paid and price is None and getattr(info, "price_in", None) is not None:
        price = {"in": float(info.price_in), "out": float(info.price_out or 0.0)}
    tags = set()
    # Same sources the agent uses to send images: the registry's flag, which
    # for a self-hosted server comes from settings.vision_model_overrides.
    if getattr(info, "supports_vision", False) or mid in (getattr(settings, "vision_model_overrides", None) or []):
        tags.add("vision")
    if getattr(info, "supports_audio", False):
        tags.add("audio")
    if getattr(info, "supports_tools", True):
        tags.add("tools")
    entry = _tags_entry(mid)
    extra = entry.get("tags")
    if isinstance(extra, list):
        tags.update(str(t) for t in extra)
    tier = None
    if not paid:
        tier = 0
    elif price is not None:
        b = blended(price) or 0.0
        tier = 1 if b < 1 else 2 if b < 6 else 3
    try:
        if entry.get("tier") is not None:
            tier = int(entry["tier"])
    except (TypeError, ValueError):
        pass
    return {
        "id": mid,
        "provider": provider,
        "paid": paid,
        "price": price,
        "blended": blended(price),
        "tier": tier,
        "tags": tags,
        "ctx": int(getattr(info, "context_length", 0) or 0),
        "info": info,
    }


def catalog_models() -> list:
    """The models the registry offers (the openrouter_models allowlist is
    already applied when it is populated)."""
    router = _router()
    registry = getattr(router, "registry", None)
    try:
        if registry is not None and getattr(registry, "populated", False):
            return list(registry.all_models())
    except Exception:
        pass
    return []


def _sort_key(d: dict):
    b = d["blended"]
    return (d["paid"], b is None, b or 0.0, d["id"])


def catalog_lines(models, *, current: str = "") -> list[str]:
    """Local models first, then paid ones from cheapest; one line each."""
    rows = sorted((describe(m) for m in models), key=_sort_key)
    lines = []
    for d in rows:
        caps = " [vision]" if "vision" in d["tags"] else ""
        caps += " [audio]" if "audio" in d["tags"] else ""
        mark = " (current)" if current and d["id"] == current else ""
        if not d["paid"]:
            lines.append(f"- {d['id']} (LOCAL, free, ctx={d['ctx']:,}{caps}){mark}")
        else:
            tier = f", tier {d['tier']}" if d["tier"] is not None else ""
            price = price_text(d["price"]) if d["price"] is not None else ", price unknown"
            lines.append(f"- {d['id']} (PAID {price}{tier}, ctx={d['ctx']:,}{caps}){mark}".replace("PAID ,", "PAID,"))
    return lines


PAID_RULE = (
    "Paid models: only when the local model is stuck, lacks a capability, "
    "or the user names a paid/external model or asks for one."
)


def default_choice_line(models, preferred: str = "") -> str:
    """The first line of every model catalog the agent reads.

    "Use the best model you have" means the local one: a live turn read that
    as a request for the priciest model it could list. Names the configured
    model when it is local, else the widest-window local model as a free
    choice (never "best"); "" when no model is local.
    """
    preferred = preferred or getattr(settings, "llm_model", "") or ""
    local = [d for d in (describe(m) for m in models or []) if not d["paid"]]
    if not local:
        return ""
    if any(d["id"] == preferred for d in local):
        return f"Default and best choice for this machine: {preferred} (free). {PAID_RULE}"
    # The configured model is paid or unlisted: name a free option without
    # calling an arbitrary local model "best". Widest window first.
    pick = sorted(local, key=lambda d: (-d["ctx"], d["id"]))[0]["id"]
    return f"Free local choice: {pick}. {PAID_RULE}"


def cheapest_capable(needs=(), min_ctx: int = 0, min_tier: int = 0, models=None):
    """The cheapest model that has every tag in `needs`, a window of at least
    `min_ctx` and a tier of at least `min_tier`; local first. Paid models with
    no known price are left out. Returns the ModelInfo, or None."""
    d = cheapest_capable_desc(needs, min_ctx, min_tier, models)
    return d["info"] if d else None


def cheapest_capable_desc(needs=(), min_ctx: int = 0, min_tier: int = 0, models=None) -> dict | None:
    needs = set(needs or ())
    pool = catalog_models() if models is None else models
    found = []
    for m in pool:
        d = describe(m)
        if needs - d["tags"]:
            continue
        if min_ctx and d["ctx"] < min_ctx:
            continue
        if d["tier"] is None or d["tier"] < min_tier:
            continue
        if d["paid"] and d["price"] is None:
            continue
        found.append(d)
    if not found:
        return None
    return sorted(found, key=_sort_key)[0]
