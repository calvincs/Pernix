"""The memory-sweep limits are constants, not settings (2026-12-08).

`memory_move_cooldown_days`, `memory_move_breaker`, `memory_reroute_high_cap`,
`memory_compact_files_per_cycle` and `profile_alert_entries` were settings
nobody tuned. They are now module constants with the same values, read at
call time, and the sweeps no longer read the settings.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from core.memory import moves, sweeps

ROOT = Path(__file__).resolve().parents[2]
KEYS = (
    "memory_move_cooldown_days",
    "memory_move_breaker",
    "memory_reroute_high_cap",
    "memory_compact_files_per_cycle",
    "profile_alert_entries",
)


def test_constants_keep_the_old_values():
    assert moves.MOVE_COOLDOWN_DAYS == 7
    assert moves.MOVE_BREAKER == 3
    assert sweeps.REROUTE_HIGH_CAP == 50
    assert sweeps.COMPACT_FILES_PER_CYCLE == 25
    assert sweeps.PROFILE_ALERT_ENTRIES == 2500


def test_source_no_longer_reads_the_settings():
    for rel in ("core/memory/moves.py", "core/memory/sweeps.py"):
        text = (ROOT / rel).read_text()
        for key in KEYS:
            assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), (rel, key)


def test_ledger_reads_the_module_constants(monkeypatch):
    now = int(time.time())
    recent = moves.MoveHistory(last_src="a", last_dst="b", last_at=now - 3600, recent=2)
    assert moves.refusal(recent, "b", "c", now=now) == "cooldown"
    monkeypatch.setattr(moves, "MOVE_COOLDOWN_DAYS", 0)
    assert moves.refusal(recent, "b", "c", now=now) == ""
    monkeypatch.setattr(moves, "MOVE_BREAKER", 2)
    assert moves.refusal(recent, "b", "c", now=now) == "breaker"
