"""Pernix — Health and settings endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from config import APP_VERSION, Settings, settings

router = APIRouter(tags=["health"])


@router.get("/api/health")
async def health():
    from api.app import BUILD_ID
    from core.push import push_stats
    from maintenance import get_maintenance
    from sessions.manager import get_manager

    manager = get_manager()
    maint = get_maintenance()

    return {
        "status": "healthy",
        "model": settings.llm_model or "(not set)",
        "version": APP_VERSION,
        "build": BUILD_ID,
        # Work in flight, not sessions in memory. A session stays loaded for
        # up to half an hour after its last turn, so active_count() answered
        # "nine active" on a box where nothing was running. Both numbers are
        # published because both are real: one is load, the other is memory.
        "sessions_active": manager.busy_count(),
        "sessions_loaded": manager.active_count(),
        "maintenance": maint.get_stats(),
        # Web Push outcomes since boot. push_rejected climbing while
        # push_sent_ok stays flat is our VAPID credentials being refused.
        "push": push_stats(),
    }


@router.get("/api/health/detailed")
async def health_detailed(request: Request):
    # Restrict detailed diagnostics to localhost to prevent info disclosure
    client_host = request.client.host if request.client else ""
    if not is_local_client(client_host):
        raise HTTPException(403, detail="Detailed health info restricted to localhost")

    from core.llm.client import get_llm_client
    from core.tools.registry import get_registry
    from db.models import get_db_stats
    from maintenance import get_maintenance
    from sessions.manager import get_manager

    manager = get_manager()
    maint = get_maintenance()
    db_stats = get_db_stats()
    registry = get_registry()

    # Provider health (redact error details)
    provider_health = {}
    try:
        client = get_llm_client()
        health_results = await client.check_health()
        for name, status in health_results.items():
            provider_health[name] = {
                "healthy": status.healthy,
                "latency_ms": status.latency_ms,
                "has_error": bool(status.error),
                "models_available": status.models_available,
            }
    except Exception:
        provider_health["has_error"] = True

    from core.snooze import get_snooze
    from sessions import state_v2 as sv2

    snooze = get_snooze()

    return {
        "status": "healthy",
        "model": settings.llm_model or "(not set)",
        "version": APP_VERSION,
        "providers": provider_health,
        "sessions": {
            "active": manager.active_count(),
            # Undeclared (state, reason) pairs the state machine refused. Any
            # non-zero count is a code defect that stalls a turn until the
            # reaper — see sessions/state_v2.transition().
            "rejected_transitions": sv2.rejected_transition_stats(),
        },
        "database": db_stats,
        "tools": {
            "registered": len(registry.all_tools()),
        },
        "maintenance": maint.get_stats(),
        "snooze": snooze.get_stats(),
    }


_REDACTED_FIELDS = {
    "notify_webhook_url",
    "db_path",
    "memory_dir",
    "workspace_dir",
    "skills_dir",
    "ssl_cert_path",
    "ssl_key_path",
    "auth_token",
    # The Web Push signing key: whoever holds it can send pushes as this
    # server. core/push.py reads the attribute; the browser needs only the
    # public key.
    "vapid_private_key",
}

_LOCKED_FIELDS = {
    "shell_security_mode",
    "shell_allowlist",
    "shell_env_mode",
    "shell_env_denylist",
    "shell_env_allowlist",
    "auto_approve_dangerous",  # runtime-only: set via --dangerous flag at startup, never via API
    "auth_token",
    "settings_version",  # moved only by config.load()'s migration
    # Sandbox and access keys: stdio MCP servers run commands on the host,
    # trusting loopback skips the token, and an origin entry lets that site's
    # pages call the API. The lock covers the settings API and the browser;
    # it is not a sandbox against an agent with a shell, which can still
    # edit data/settings.json.
    "mcp_stdio_enabled",
    "trust_local_requests",
    "cors_origins",
}

# The 400 a locked key gets; the UI shows the same advice.
_LOCKED_NOTE = "is edit-locked in the settings API: change it in data/settings.json and restart"

# Locked keys the schema leaves out: bookkeeping, not a setting to show.
_SCHEMA_HIDDEN_FIELDS = {"settings_version"}


@router.get("/api/settings")
async def get_settings():
    import os
    from dataclasses import asdict

    data = {k: v for k, v in asdict(settings).items() if k not in _REDACTED_FIELDS}
    # Indicate whether API keys are set, but never send the actual values
    data["openrouter_api_key_set"] = bool(os.environ.get("OPENROUTER_API_KEY"))
    data["openai_api_key_set"] = bool(os.environ.get("OPENAI_API_KEY"))
    data["tavily_api_key_set"] = bool(os.environ.get("TAVILY_API_KEY"))
    data["voice_stt_api_key_set"] = bool(os.environ.get("VOICE_STT_API_KEY"))
    data["ssl_cert_path_set"] = bool(settings.ssl_cert_path)
    data["ssl_key_path_set"] = bool(settings.ssl_key_path)
    data["auth_token_set"] = bool(settings.auth_token)
    # Redacted, so the value never leaves the server; the flag is what lets the
    # UI distinguish "no webhook configured" from "configured but hidden".
    data["notify_webhook_url_set"] = bool(settings.notify_webhook_url)
    # Read-only: what the Notifications rows need to show each area's default
    # tier(s), computed from the registry so a new category appears on its own.
    data["notify_areas"] = _notify_areas()
    return data


def _notify_areas() -> dict:
    """{area: {"default_tiers": [...], "categories": [...]}} from core.notices.CATEGORIES.

    default_tiers is the set of registry tiers in the area for a normal
    session (session-type exceptions are not tuning the user does), in TIERS
    order.
    """
    from core.notices import CATEGORIES, TIERS, area_of

    areas: dict[str, dict] = {}
    for name, cat in CATEGORIES.items():
        entry = areas.setdefault(area_of(name), {"tiers": set(), "categories": []})
        entry["tiers"].add(cat.tier)
        entry["categories"].append(name)
    return {
        area: {"default_tiers": [t for t in TIERS if t in e["tiers"]], "categories": e["categories"]}
        for area, e in areas.items()
    }


def _validate_notify_settings(body: dict) -> None:
    """400 on a malformed notify_tiers_enabled / notify_tier_overrides; normalise in place.

    An override key is a registered category or its area; a value is one of
    core.notices.TIERS. "", None and "default" mean "no override" and are
    dropped before saving. No key is protected: the user owns his notifications.
    A key in a retired area (core.notices.RETIRED_AREAS) is dropped silently —
    a cached client may still send one.
    """
    if "notify_tiers_enabled" in body and not isinstance(body["notify_tiers_enabled"], bool):
        raise HTTPException(400, detail="notify_tiers_enabled must be true or false")
    if "notify_tier_overrides" not in body:
        return
    from core.notices import CATEGORIES, RETIRED_AREAS, TIERS, area_of

    raw = body["notify_tier_overrides"]
    if not isinstance(raw, dict):
        raise HTTPException(400, detail="notify_tier_overrides must be an object of {area or category: tier}")
    known = set(CATEGORIES) | {area_of(c) for c in CATEGORIES}
    clean = {}
    for key, value in raw.items():
        if key not in known and area_of(key) in RETIRED_AREAS:
            continue
        if key not in known:
            raise HTTPException(
                400,
                detail=f"notify_tier_overrides: unknown area or category {key!r}",
            )
        if value is None or value == "" or value == "default":
            continue
        if value not in TIERS:
            raise HTTPException(
                400,
                detail=f"notify_tier_overrides[{key!r}]: tier must be one of {', '.join(TIERS)} or default",
            )
        clean[key] = value
    body["notify_tier_overrides"] = clean


def is_local_client(host: str) -> bool:
    """True when the request genuinely originates from this host's loopback.

    Includes the IPv4-mapped-IPv6 form a dual-stack listener reports for
    IPv4 loopback connections ("::ffff:127.0.0.1"). Docker-bridge sources
    (e.g. 172.17.0.1) are deliberately NOT local — traffic through a
    published port is remote to the container.
    """
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("::ffff:127.")


_SETTING_BOUNDS = {
    "shell_timeout": (1, 7200),
    "tool_timeout": (1, 3600),
    "context_budget": (1000, 2_000_000),
    "max_tokens": (100, 200_000),
    # 0 = uncapped; otherwise must be a plausible window.
    "ollama_num_ctx_cap": (0, 2_000_000),
    "compaction_keep_tokens": (1000, 500_000),
    # Raised 100->1000 (Calvin, 2026-08-25): deep ARC-style work made 100
    # rounds the binding constraint; the UI rejected his 500. Raised to 5000
    # on 2026-12-08 with the default going to 500. The floor and
    # the round-cap-continuation machinery keep runaway risk bounded.
    "max_tool_rounds": (1, 5000),
    # 0 effectively disables even when the bool is on; >5 would defeat the
    # "genuinely finished tasks are never looped" contract.
    "forced_followup_max_per_turn": (0, 5),
    "llm_max_concurrent": (1, 20),
    "openrouter_max_concurrent": (1, 20),
    # Same family, previously unbounded: 0 built a scheduler that never
    # granted a permit, so every request on that provider queued forever.
    "openai_max_concurrent": (1, 20),
    # Divisor for the maintenance tick (0 raised ZeroDivisionError every
    # tick and silently stopped snooze).
    "snooze_interval_ticks": (1, 1440),
    "snooze_max_cycle_seconds": (30, 7200),
    # 0 means "unlimited" here, so the floor is 0 rather than 1.
    "llm_session_timeout": (0, 86400),
    "cron_dispatch_timeout": (60, 86400),
    "max_concurrent_workers": (1, 20),
    "max_fetch_size": (1024, 10_000_000),
    "browser_timeout": (5, 600),
    "scout_timeout": (5, 600),
    "scout_max_rounds": (1, 6),
    "skill_proposal_auto_apply_after_hours": (0, 168),
    "skill_proposal_max_auto_applies_per_day": (1, 50),
    "compaction_threshold": (0.1, 0.95),
    "context_critical_threshold": (0.5, 0.99),
    "max_pending_messages": (1, 100),
    "notify_webhook_timeout": (1, 60),
    "port": (1024, 65535),
    "post_mortem_retention_days": (7, 3650),
    "rlm_max_iterations": (3, 1000),  # raised 100->1000 with max_tool_rounds (same request)
    "rlm_max_depth": (1, 3),
    "rlm_max_subcalls": (5, 5000),
    "rlm_max_concurrent_subcalls": (1, 8),
    "rlm_timeout_seconds": (60, 14_400),
    "rlm_run_retention_days": (1, 365),
    # Archive horizons. 0 is a real setting on both — "never auto-archive"
    # and "never delete the archive" — so the floor is 0 rather than 1, and
    # the ceiling is a decade because an archive is meant to outlive the
    # sweep that fills it.
    "session_archive_idle_days": (0, 3650),
    "session_delete_archived_days": (0, 3650),
    # Scratch-folder sweep. 0 = never sweep.
    "workspace_tmp_retention_days": (0, 365),
    # Workspace hygiene. 0 = rule off.
    "workspace_scratch_retention_days": (0, 365),
    "workspace_stale_venv_days": (0, 365),
    "workspace_cache_max_mb": (0, 1_048_576),
    "workspace_alert_gb": (0, 100_000),
    "kernel_snapshot_retention_days": (0, 3650),
    # Space suggestions. The window has to be long enough for a habit to
    # show up across days and short enough that the prompt stays readable;
    # min_sessions/min_days are what "a habit" means, so they get real
    # floors rather than 0.
    "space_suggest_window_days": (7, 365),
    "space_suggest_min_sessions": (2, 100),
    "space_suggest_min_days": (1, 30),
    "space_suggest_scan_interval_hours": (1, 720),
    "space_suggest_ttl_days": (1, 365),
    # Session kernel. kernel_idle_seconds must stay under the 1800s session
    # reap in practice, but the hard ceiling is a day; below 60s the kernel
    # would be reaped between tool rounds and never persist anything.
    "kernel_idle_seconds": (60, 86_400),
    "kernel_snapshot_max_bytes": (1_048_576, 4 * 1024 * 1024 * 1024),
    "kernel_max_concurrent": (1, 64),
    "large_result_bind_threshold": (1000, 10_000_000),
    "dream_hypotheses_per_cycle": (1, 20),
    "dream_journal_retention_days": (2, 365),
    # Mirrors scripts/backup.py's KEEP_MIN/KEEP_MAX so the API rejects what the
    # backup run would have clamped anyway. 0 disables scheduled backups.
    "backup_keep_count": (0, 90),
    "notification_retention_days": (0, 365),
    "mcp_call_timeout": (5, 3600),
    "mcp_connect_timeout": (5, 300),
    "mcp_idle_seconds": (0, 86_400),  # 0 = never suspend
    "mcp_max_servers": (1, 50),
    "mcp_max_tools_per_server": (1, 200),
    "mcp_max_description_chars": (200, 8000),
    "mcp_refresh_interval_s": (0, 86_400),  # 0 = manual reload only
    # Cost and context knobs.
    "paid_spend_alert_usd": (0, 1_000_000),  # 0 = alert off
    "rlm_worker_timeout_seconds": (0, 86_400),
    "call_model_max_tokens": (1, 200_000),
    "thinking_shed_step": (0, 0.9),  # 0 = off (the old rule)
    "steer_interrupt_stream_after_s": (0, 600),  # 0 = off
    "model_price_refresh_hours": (0, 8760),
    "view_prune_step": (0, 0.9),  # 0 = off (the old rule)
}

# Enum settings: the accepted values. A typo would otherwise break the
# feature quietly (a dead mic button, a bogus MCP safety level).
_SETTING_ENUMS = {
    "ssl_mode": ("self_signed", "custom"),
    "push_urgency_floor": ("low", "normal", "high", "urgent"),
    "voice_mode": ("off", "local_whisper", "remote_whisper", "model_direct", "web_speech"),
    "voice_whisper_model": ("tiny", "base", "small", "medium", "large-v3"),
    "mcp_default_safety": ("safe", "caution", "dangerous"),
}

# Sent verbatim to the model server, which 400s on a value it does not know.
_REASONING_KEYS = ("reasoning_effort", "reasoning_effort_background", "reasoning_effort_tool_rounds")


def _coerce_setting(key: str, raw, current):
    """The value to store for ``key``, or ValueError naming what is accepted."""
    import math

    if key in _SETTING_ENUMS:
        if raw not in _SETTING_ENUMS[key]:
            raise ValueError(f"{key} must be one of {', '.join(_SETTING_ENUMS[key])}; got {raw!r}")
        return raw
    if key in _REASONING_KEYS:
        from core.llm.reasoning import REASONING_EFFORTS

        value = str(raw or "").strip().lower()
        if value and value not in REASONING_EFFORTS:
            raise ValueError(f"{key} must be empty or one of {', '.join(REASONING_EFFORTS)}; got {raw!r}")
        return value
    if key == "voice_language":
        # "" (autodetect) or a 2-3 letter ISO code, normalised lowercase.
        value = str(raw).strip().lower()
        if value and not (value.isascii() and value.isalpha() and len(value) in (2, 3)):
            raise ValueError(f"voice_language must be empty or a 2-3 letter language code; got {raw!r}")
        return value
    if isinstance(current, bool):
        if isinstance(raw, bool):
            return raw
        return str(raw).lower() in ("true", "1", "yes")
    if isinstance(current, list):
        if not isinstance(raw, list):
            raise ValueError(f"{key} must be a list")
        return raw
    if isinstance(current, dict):
        if not isinstance(raw, dict):
            raise ValueError(f"{key} must be an object")
        return raw
    if isinstance(current, (int, float)):
        lo, hi = _SETTING_BOUNDS.get(key, (None, None))
        span = f" from {lo} to {hi}" if lo is not None else ""
        try:
            if isinstance(raw, bool) or raw is None:
                raise ValueError
            val = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number{span}") from None
        if not math.isfinite(val):
            raise ValueError(f"{key} must be a number{span}")
        if lo is not None and (val < lo or val > hi):
            raise ValueError(f"{key} must be from {lo} to {hi}; got {raw}")
        if isinstance(current, int):
            if val != int(val):
                raise ValueError(f"{key} must be a whole number{span}; got {raw}")
            # "8192.0" or 8192.0 is the whole number 8192.
            return int(val)
        return val
    # Strings. An empty URL whose default is non-empty would break every
    # request to it; the exempt URLs default to empty, where "" means off.
    value = str(raw)
    if current and value == "" and key.endswith("_url") and key not in _CLEARABLE_URL_FIELDS:
        raise ValueError(f"{key} cannot be empty")
    return value


# The one list of settings a save cannot apply to the running process, and
# what reads them once: "server" (bind, TLS, CORS, executor pools, read when
# the server starts), "router" (the per-provider schedulers, built with the
# LLM router; rebuilding it mid-turn would drop every session's slot state)
# or "tools" (a tool registers at startup or not at all). The schema
# publishes the kind as restart_kind; docs/configuration.md must mark the
# same keys (tests/regressions/test_2026-12-08_restart_badges_drifted...).
_RESTART_KINDS: dict[str, str] = {
    "network_enabled": "server",
    "ssl_mode": "server",
    "ssl_cert_path": "server",
    "ssl_key_path": "server",
    "cors_origins": "server",
    "tool_executor_workers": "server",
    "background_executor_workers": "server",
    "llm_max_concurrent": "router",
    "openai_max_concurrent": "router",
    "openrouter_max_concurrent": "router",
    "goals_enabled": "tools",
    "jobs_enabled": "tools",
    "terminal_enabled": "tools",
    "rlm_enabled": "tools",
    "session_kernel_enabled": "tools",
    "browser_enabled": "tools",
    "web_search_enabled": "tools",
}
_RESTART_FIELDS = set(_RESTART_KINDS)

# The keys whose change can break the HTTPS listener: checked on save.
_TLS_FIELDS = {"network_enabled", "ssl_mode", "ssl_cert_path", "ssl_key_path"}

# Settings a provider copies when the LLM router is built. Changing one
# rebuilds the router (and refills its model registry). The per-provider
# max_concurrent caps and llm_session_timeout are built into the router too,
# but rebuilding for those would drop every running session's scheduler
# state mid-turn, so the Settings UI marks them restart-required instead.
_ROUTER_URL_FIELDS = {"llm_base_url", "openrouter_base_url", "openai_base_url"}

# API keys the providers read from the environment when the router is built.
_ROUTER_KEY_NAMES = {"OPENROUTER_API_KEY", "OPENAI_API_KEY"}


async def _refresh_model_registry() -> None:
    """Refill the model registry from the providers; never raises."""
    try:
        from core.llm.client import get_llm_client

        await get_llm_client().refresh_registry()
    except Exception:
        pass  # Non-critical — next startup will pick it up


# URL settings whose default is empty, so "" is a real value (feature off) rather
# than a truncated write. Every other *_url with a non-empty current value keeps
# the empty-string guard.
_CLEARABLE_URL_FIELDS = {"voice_remote_url", "notify_webhook_url"}


# ---------------------------------------------------------------------------
# Settings schema (S4)
#
# The browser used to carry its own copy of every field's range, hand-written
# beside the label. It drifted: snooze_max_cycle_seconds said min 60 where the
# server enforces 30, scout_timeout and compaction_threshold advertised no
# range at all, and the rlm_* caps had theirs only in prose. A rejected save
# was then indistinguishable from a broken one, because nothing on screen ever
# said what the accepted range WAS.
#
# So the bounds the server actually enforces — _SETTING_BOUNDS, the same dict
# update_settings() checks against — are published, together with the dataclass
# defaults. Labels, hints and the risk markers stay in the client: they are
# paragraphs of UI copy, not configuration, and moving them here would only
# split one voice across two files.
# ---------------------------------------------------------------------------

# Units the key name cannot spell out on its own.
_SETTING_UNITS = {
    "context_budget": "tokens",
    "max_tokens": "tokens",
    "ollama_num_ctx_cap": "tokens",
    "compaction_keep_tokens": "tokens",
    "max_fetch_size": "bytes",
    "max_file_write_size": "bytes",
    "max_edit_read_size": "bytes",
    "large_result_bind_threshold": "chars",
    "mcp_refresh_interval_s": "seconds",
    "kernel_snapshot_max_bytes": "bytes",
    "view_prune_min_chars": "chars",
    "mcp_max_description_chars": "chars",
}

# Suffixes that name their own unit.
_UNIT_SUFFIXES = (
    ("_seconds", "seconds"),
    ("_timeout", "seconds"),
    ("_days", "days"),
    ("_hours", "hours"),
    ("_minutes", "minutes"),
    ("_ticks", "ticks"),
    ("_bytes", "bytes"),
    ("_tokens", "tokens"),
    ("_chars", "chars"),
)


def _setting_unit(key: str, kind: str, lo, hi) -> str | None:
    """The unit to print after a number, or None when there isn't one."""
    if key in _SETTING_UNITS:
        return _SETTING_UNITS[key]
    # A float bounded inside 0..1 is a share of something, whatever it is called.
    if kind == "float" and lo is not None and hi is not None and lo >= 0 and hi <= 1:
        return "fraction"
    for suffix, unit in _UNIT_SUFFIXES:
        if key.endswith(suffix):
            return unit
    return None


def _field_default(f):
    """A dataclass field's declared default, factories included."""
    from dataclasses import MISSING

    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:  # type: ignore[misc]
        return f.default_factory()  # type: ignore[misc]
    return None


@router.get("/api/settings/schema")
async def get_settings_schema():
    """Per-field type, default, and the bounds the settings API enforces.

    Shape, per key: ``{key, type, default, min, max, step, unit, restart,
    restart_kind, locked, risk, hint}``. ``restart_kind`` is "", "server",
    "router" or "tools" (see _RESTART_KINDS). ``risk`` and ``hint`` are always null here — they
    are the client's copy to own; the field is present so the merged record
    the UI builds has one shape.
    """
    from dataclasses import fields

    defaults = Settings()
    out = {}
    for f in fields(defaults):
        if f.name in _REDACTED_FIELDS or f.name in _SCHEMA_HIDDEN_FIELDS:
            continue
        value = _field_default(f)
        if isinstance(value, bool):
            kind = "bool"
        elif isinstance(value, int):
            kind = "int"
        elif isinstance(value, float):
            kind = "float"
        elif isinstance(value, list):
            kind = "list"
        elif isinstance(value, dict):
            kind = "dict"
        else:
            kind = "str"
        lo, hi = _SETTING_BOUNDS.get(f.name, (None, None))
        step = None
        if kind == "int":
            step = 1
        elif kind == "float":
            step = 0.05 if (lo is not None and hi is not None and lo >= 0 and hi <= 1) else 0.01
        out[f.name] = {
            "key": f.name,
            "type": kind,
            "default": value,
            "min": lo,
            "max": hi,
            "step": step,
            "unit": _setting_unit(f.name, kind, lo, hi),
            # restart_required on save and this flag come from the same list.
            "restart": f.name in _RESTART_FIELDS,
            "restart_kind": _RESTART_KINDS.get(f.name, ""),
            "locked": f.name in _LOCKED_FIELDS,
            "risk": None,
            "hint": None,
        }
    return {"fields": out, "count": len(out)}


@router.post("/api/settings")
async def update_settings(body: dict):
    from dataclasses import fields

    from config import _NO_PERSIST

    locked = set(_LOCKED_FIELDS)
    if settings.network_enabled:
        locked |= {"llm_base_url", "openrouter_base_url"}
    valid_fields = {f.name for f in fields(settings)} - _NO_PERSIST - locked
    # A locked key is refused, not skipped: a silent 200 read as "saved".
    refused = sorted(k for k in body if k in locked)
    if refused:
        raise HTTPException(400, detail="; ".join(f"{k} {_LOCKED_NOTE}" for k in refused))
    # Every value is checked before any is applied: one bad value refuses
    # the whole request with a 400 that names each key and what it accepts,
    # so a save never half-applies and a rejected value never reads as saved.
    _validate_notify_settings(body)
    pending, errors = {}, []
    for key, value in body.items():
        if key not in valid_fields:
            continue  # unknown or machine-only: a cached client may still send one
        try:
            pending[key] = _coerce_setting(key, value, getattr(settings, key))
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise HTTPException(400, detail="; ".join(errors))
    updated = []
    for key, value in pending.items():
        setattr(settings, key, value)
        updated.append(key)
    settings.save()

    # If a provider URL changed, tear down the cached router so the next LLM
    # request builds a fresh one using the updated URL — no restart required.
    # Each provider copies its base URL when the router is built, so a URL
    # missing from this set is a URL the running process never sees:
    # openai_base_url was, and moving the vLLM server to another port left
    # every call dialing the old one (ConnectError on each, then the paid
    # fallback) until the setting was put back.
    reset = bool(_ROUTER_URL_FIELDS & set(updated))
    if reset:
        try:
            from core.llm.client import reset_router

            await reset_router()
        except Exception:
            pass  # Non-critical — restart will always recover

    # If the curated model lists or the Ollama window cap changed, refresh
    # the model registry so GET /api/models and per-session budget
    # derivation reflect it immediately. A reset router needs it as much: its
    # registry starts empty, and an empty registry routes a bare model name
    # to Ollama and budgets every model off the manual context_budget.
    if reset or {"openrouter_models", "openai_models", "ollama_num_ctx_cap"} & set(updated):
        await _refresh_model_registry()

    # mcp_enabled is hot both ways: on → start the manager (connects the
    # configured servers, registers tools); off → stop it (stdio children
    # die), leaving registered schemas in place so calls fail with a clear
    # disabled error rather than a vanished tool.
    if "mcp_enabled" in updated:
        try:
            from core.extensions.mcp.manager import get_mcp_manager, get_mcp_manager_if_started

            if settings.mcp_enabled:
                if get_mcp_manager_if_started() is None:
                    await get_mcp_manager().start()
            else:
                mgr = get_mcp_manager_if_started()
                if mgr is not None:
                    await mgr.shutdown()
        except Exception:
            pass  # Non-critical — restart will always recover

    restart_required = bool(_RESTART_FIELDS & set(updated))

    # Validate SSL config when network is being enabled
    if _TLS_FIELDS & set(updated) and settings.network_enabled:
        from core.certs import validate_ssl_config

        errors = validate_ssl_config(settings.ssl_mode, settings.ssl_cert_path, settings.ssl_key_path)
        if errors:
            return {"updated": updated, "restart_required": True, "ssl_errors": errors}

    return {"updated": updated, "restart_required": restart_required}


@router.get("/api/settings/tool-approvals")
async def get_tool_approvals():
    """Return the persisted dangerous-tool approval scopes from tool_approvals.json."""
    import json
    from pathlib import Path

    p = Path("data/tool_approvals.json")
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except (ValueError, OSError):
        return {}


@router.delete("/api/settings/tool-approvals")
async def clear_tool_approvals():
    """Wipe all persisted dangerous-tool approval scopes."""
    from pathlib import Path

    p = Path("data/tool_approvals.json")
    if p.exists():
        p.unlink()
    return {"cleared": True}


@router.post("/api/settings/apikey")
async def set_api_key(body: dict):
    """Set or clear an API key. Persists to both os.environ and .env so the
    key survives a restart. Never returned to the client.
    """
    import os

    from config import write_env_var

    key_name = body.get("key", "")
    value = body.get("value", "")
    allowed = {"OPENROUTER_API_KEY", "OPENAI_API_KEY", "TAVILY_API_KEY", "VOICE_STT_API_KEY"}
    if key_name not in allowed:
        return {"error": f"Key {key_name} not allowed"}
    if value:
        os.environ[key_name] = value
    elif key_name in os.environ:
        del os.environ[key_name]
    # Round-trip .env on disk so the key isn't lost on restart. Failures are
    # surfaced — the caller should know if persistence didn't take.
    # The providers read their key once, when the router is built: without a
    # rebuild a new OPENAI_API_KEY changed nothing until a restart, and a
    # cleared one kept being sent.
    if key_name in _ROUTER_KEY_NAMES:
        try:
            from core.llm.client import reset_router

            await reset_router()
        except Exception:
            pass  # Non-critical — restart will always recover
        await _refresh_model_registry()
    try:
        write_env_var(key_name, value or None)
    except OSError as e:
        return {"updated": key_name, "is_set": bool(value), "persisted": False, "error": f"Failed to write .env: {e}"}
    return {"updated": key_name, "is_set": bool(value), "persisted": True}


# Both token endpoints are protected by _AuthMiddleware alone — neither path is
# in _PUBLIC_EXACT/_PUBLIC_PREFIXES, so a caller must already present the valid
# token (or be a trusted loopback client) to reach them.
#
# They used to add an is_local_client() check on top. That made them
# unreachable in the deployment that needs them most: is_local_client
# deliberately treats Docker-bridge sources as remote, so under `docker
# compose` with a published port NO browser can satisfy it — not even one on
# the server itself — and the Settings UI could only 403. The only route left
# was `docker exec`.
#
# Dropping it costs nothing real. The boundary only ever stood between a caller
# holding a valid token and a secret that caller already has (remote clients
# keep it in localStorage), and the same token authorises the agent's shell
# tool, which can read settings.json outright. Rotation is likewise not an
# escalation: anyone who can rotate the token could already act as the agent.


@router.get("/api/settings/auth-token")
async def get_auth_token(request: Request):
    """Return the auth token. Requires a valid token (see note above)."""
    return {"token": settings.auth_token or "", "network_enabled": settings.network_enabled}


@router.post("/api/settings/auth-token/regenerate")
async def regenerate_auth_token(request: Request):
    """Mint a new auth token, invalidating every device using the old one.

    The new token is returned so the caller can adopt it immediately — without
    that, rotating would log out the very browser that asked for it.
    """
    import secrets

    settings.auth_token = secrets.token_urlsafe(32)
    settings.save()
    return {
        "token": settings.auth_token,
        "message": "Token regenerated. Every other device must be signed in again.",
    }


def build_access_url() -> str:
    """The onboarding URL handed to a new device, token included.

    The token rides in the FRAGMENT (`/#token=...`), never the query string. A
    browser does not transmit a fragment, so it cannot reach an access log, a
    reverse-proxy log, or a Referer header. The query form used to write a live
    credential into `docker compose logs` on every scan.

    Base is the first configured CORS origin when there is one; otherwise the
    LAN address this host would use to reach the internet.
    """
    if settings.cors_origins:
        base = settings.cors_origins[0].rstrip("/")
        return f"{base}/#token={settings.auth_token}"

    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        lan_ip = "localhost"
    return f"https://{lan_ip}:{settings.port}/#token={settings.auth_token}"


# The access URL carries the token in the FRAGMENT, not the query string. A
# fragment is never sent to the server, so it cannot land in an access log, a
# reverse-proxy log, or a Referer header — the query form used to write a live
# credential into `docker compose logs` on every scan. app.js reads it from
# location.hash and still accepts the old `?token=` form, which run.py's
# _TokenRedactFilter scrubs on the way into the log.
@router.get("/api/settings/access-qr")
async def access_qr(request: Request):
    """Return an SVG QR code for remote access. Requires auth (via middleware)."""
    if not settings.network_enabled or not settings.auth_token:
        raise HTTPException(404, detail="Network mode not enabled")

    access_url = build_access_url()

    try:
        import io as _io

        import qrcode as _qr
        import qrcode.image.svg as _qr_svg

        qr = _qr.QRCode(box_size=10, border=2)
        qr.add_data(access_url)
        qr.make(fit=True)
        img = qr.make_image(image_factory=_qr_svg.SvgPathImage)
        buf = _io.BytesIO()
        img.save(buf)
        from starlette.responses import Response

        return Response(content=buf.getvalue(), media_type="image/svg+xml")
    except ImportError as e:
        import logging

        logging.getLogger("pernix.api").error("QR code generation failed: %s", e)
        raise HTTPException(501, detail=f"qrcode package not available: {e}")
    except Exception as e:
        import logging

        logging.getLogger("pernix.api").error("QR code generation error: %s", e)
        raise HTTPException(500, detail=f"QR generation failed: {e}")


@router.get("/api/env-vars")
async def list_env_vars():
    """Return names of relevant API key env vars (existence check only)."""
    import os

    CHECK_VARS = [
        "TAVILY_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "GOOGLE_API_KEY",
    ]
    return {"vars": [v for v in CHECK_VARS if v in os.environ]}


# ---------------------------------------------------------------------------
# Snooze trigger (testing/ops)
# ---------------------------------------------------------------------------


@router.post("/api/admin/snooze-cycle")
async def trigger_snooze_cycle(request: Request):
    """Run one snooze cycle now, skipping only the cadence gate.

    Localhost-only, like restart. The active-work and idle gates still
    apply — this cannot preempt live sessions. Returns the gate outcome
    and post-cycle stats so triggered testing can assert on both.
    """
    client_host = request.client.host if request.client else ""
    if not is_local_client(client_host):
        raise HTTPException(403, detail="Snooze trigger restricted to localhost")

    from core.snooze import get_snooze

    snooze = get_snooze()
    outcome = await snooze.run_cycle(force=True)
    result = {"outcome": outcome, "stats": snooze.get_stats()}
    if outcome == "skipped_idle":
        result["idle_blockers"] = snooze.idle_blockers()
    return result


# ---------------------------------------------------------------------------
# Server restart
# ---------------------------------------------------------------------------

_restart_pending = False
_restart_task = None  # strong ref for the delayed-shutdown task


@router.post("/api/admin/restart")
async def restart_server(request: Request):
    """Signal the server to restart. Creates a flag file, then triggers graceful shutdown."""
    client_host = request.client.host if request.client else ""
    if not is_local_client(client_host):
        raise HTTPException(403, detail="Restart restricted to localhost")

    import asyncio
    import os
    import signal
    from pathlib import Path

    global _restart_pending
    if _restart_pending:
        return {"status": "already_restarting"}
    _restart_pending = True

    Path("data/.restart").touch()

    scheme = "https" if settings.network_enabled else "http"
    port = settings.port

    async def _delayed_shutdown():
        await asyncio.sleep(1)
        os.kill(os.getpid(), signal.SIGTERM)

    # Module-level strong ref: asyncio only weakly references a running task,
    # so a discarded handle can be collected before the SIGTERM ever fires and
    # the restart silently never happens.
    global _restart_task
    _restart_task = asyncio.create_task(_delayed_shutdown())
    return {"status": "restarting", "url": f"{scheme}://localhost:{port}"}
