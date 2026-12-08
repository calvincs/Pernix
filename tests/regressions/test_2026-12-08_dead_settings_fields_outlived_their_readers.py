"""Settings fields whose readers were gone stayed in the dataclass.

Wave 1 of the limits overhaul (2026-12-08) moved every reader of these keys
to a module constant or removed the limit outright, but the fields, their
API ranges and their documentation rows lived on: Settings showed knobs
that changed nothing. The fields are deleted now. A settings.json written by
an older release still carries them: they are ignored on load, dropped at
the next save, and a POST that names one (a cached browser) is ignored.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import config
from config import Settings

ROOT = Path(__file__).resolve().parents[2]

DELETED = (
    "tool_timeout",
    "rlm_worker_timeout_seconds",
    "rlm_max_iterations",
    "rlm_max_concurrent_subcalls",
    "round_cap_auto_continue",
    "max_pending_messages",
    "jobs_default_timeout_s",
    "jobs_max_timeout_s",
    "jobs_status_max_wait_s",
    "terminal_max_per_session",
    "terminal_idle_timeout_s",
    "terminal_max_lifetime_s",
    "kernel_max_concurrent",
    "kernel_idle_seconds",
    "kernel_snapshot_max_bytes",
    "kernel_rss_warn_bytes",
    "kernel_snapshot_retention_days",
    "mcp_max_description_chars",
    "large_result_bind_threshold",
    "view_prune_step",
    "thinking_echo_keep_rows",
    "thinking_echo_max_chars",
    "thinking_shed_step",
    "max_inline_attach_bytes",
    "provider_quota_cooldown_s",
    "model_price_refresh_hours",
    "worker_session_retention_days",
    "worker_abandoned_after_days",
    "worker_result_manifest_retention_days",
    "memory_move_cooldown_days",
    "memory_move_breaker",
    "memory_reroute_high_cap",
    "memory_compact_files_per_cycle",
    "profile_daily_cap",
    "profile_gate_cosine",
    "profile_cluster_cosine",
    "profile_alert_entries",
    "distill_cap_asserted_prohibitions",
    "snooze_dedup_interval_days",
    "snooze_consolidation_interval_hours",
    "snooze_consolidation_cluster_threshold",
    "dream_max_pending",
    "browser_session_idle_s",
    # Wave 3: the session clock's setting, once its last reader went.
    "llm_session_timeout",
)


def test_the_fields_are_gone():
    names = {f.name for f in __import__("dataclasses").fields(Settings)}
    assert not names & set(DELETED)


def test_the_api_tables_name_none_of_them():
    from api.routers import health

    for table in (health._SETTING_BOUNDS, health._SETTING_UNITS, health._RESTART_KINDS, Settings._MIN_SAFE_VALUES):
        assert not set(table) & set(DELETED)


def test_no_source_reads_a_deleted_field():
    pattern = re.compile(
        r"settings\.("
        + "|".join(DELETED)
        + r")\b|getattr\(\s*[\w.]*settings\w*,\s*[\"']("
        + "|".join(DELETED)
        + r")[\"']"
    )
    hits = []
    sources = [
        p
        for p in ROOT.rglob("*.py")
        if not ({".venv", "node_modules", "tests", ".git"} & set(p.relative_to(ROOT).parts))
    ]
    for path in sources:
        for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if pattern.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}")
    assert not hits, hits


def test_no_test_patches_a_deleted_field():
    pattern = re.compile(r"setattr\(\s*[\w.]*settings\w*,\s*[\"'](" + "|".join(DELETED) + r")[\"']")
    hits = []
    for path in (ROOT / "tests").rglob("*.py"):
        for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{n}")
    assert not hits, hits


def test_a_saved_deleted_key_is_ignored_then_dropped(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"settings_version": 1, "tool_timeout": 999, "max_pending_messages": 3, "shell_timeout": 120})
    )
    monkeypatch.setattr(config, "SETTINGS_PATH", path)

    loaded = Settings.load()
    assert loaded.shell_timeout == 120
    assert not hasattr(loaded, "tool_timeout")

    loaded.save()
    saved = json.loads(path.read_text())
    assert saved["shell_timeout"] == 120
    assert not set(saved) & set(DELETED)


async def test_a_post_naming_a_deleted_key_is_ignored(monkeypatch):
    from api.routers import health

    monkeypatch.setattr(config.settings, "shell_timeout", config.settings.shell_timeout)
    monkeypatch.setattr(config.settings, "save", lambda: None)
    app = FastAPI()
    app.include_router(health.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/settings", json={"kernel_max_concurrent": 8, "shell_timeout": 700})
    assert resp.status_code == 200, resp.text
    assert "kernel_max_concurrent" not in resp.json()["updated"]
    assert config.settings.shell_timeout == 700
    assert not hasattr(config.settings, "kernel_max_concurrent")
