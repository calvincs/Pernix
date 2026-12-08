"""The worker retention windows are constants, not settings (2026-12-08).

`worker_session_retention_days`, `worker_abandoned_after_days` and
`worker_result_manifest_retention_days` were settings nobody tuned. They are
now constants in core/retention.py with the same values, read at call time,
and the sweeps no longer read the settings.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import core.retention as retention

ROOT = Path(__file__).resolve().parents[2]
KEYS = ("worker_session_retention_days", "worker_abandoned_after_days", "worker_result_manifest_retention_days")


def test_constants_keep_the_old_values():
    assert retention.WORKER_SESSION_RETENTION_DAYS == 30
    assert retention.WORKER_ABANDONED_AFTER_DAYS == 180
    assert retention.WORKER_RESULT_MANIFEST_RETENTION_DAYS == 365


def test_source_no_longer_reads_the_settings():
    text = (ROOT / "core/retention.py").read_text()
    for key in KEYS:
        assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), key


def test_manifest_window_reads_the_module_constant(monkeypatch):
    seen = []
    monkeypatch.setattr(retention.db, "delete_worker_manifests_before", lambda cutoff: seen.append(cutoff) or 0)
    monkeypatch.setattr(retention, "WORKER_RESULT_MANIFEST_RETENTION_DAYS", 10)
    retention.prune_worker_manifests()
    cutoff = datetime.fromisoformat(seen[0])
    expected = datetime.now(timezone.utc) - timedelta(days=10)
    assert abs((cutoff - expected).total_seconds()) < 60
