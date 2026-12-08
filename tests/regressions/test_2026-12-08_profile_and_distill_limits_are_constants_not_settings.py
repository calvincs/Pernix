"""The profile gate and the distill prohibition cap are constants (2026-12-08).

`profile_daily_cap`, `profile_gate_cosine`, `profile_cluster_cosine` and
`distill_cap_asserted_prohibitions` were settings nobody tuned. They are now
module constants with the same values, read at call time, and the code no
longer reads the settings.
"""

from __future__ import annotations

import re
from pathlib import Path

from core.memory import distill, profile

ROOT = Path(__file__).resolve().parents[2]
KEYS = ("profile_daily_cap", "profile_gate_cosine", "profile_cluster_cosine", "distill_cap_asserted_prohibitions")


def test_constants_keep_the_old_values():
    assert profile.PROFILE_DAILY_CAP == 15
    assert profile.PROFILE_GATE_COSINE == 0.92
    assert profile.PROFILE_CLUSTER_COSINE == 0.89
    assert distill.CAP_ASSERTED_PROHIBITIONS is True


def test_source_no_longer_reads_the_settings():
    for rel in ("core/memory/profile.py", "core/memory/distill.py"):
        text = (ROOT / rel).read_text()
        for key in KEYS:
            assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), (rel, key)


def test_daily_cap_reads_the_module_constant(monkeypatch):
    monkeypatch.setattr(profile, "_written_today", lambda store: 0)
    monkeypatch.setattr(profile, "PROFILE_DAILY_CAP", 0)
    res = profile.save_fact(object(), "The user reviews pull requests in the morning.", source="reflect", tags="u")
    assert res == "Skipped: daily profile cap reached"


def test_gate_cosine_reads_the_module_constant(monkeypatch):
    monkeypatch.setattr(profile, "_written_today", lambda store: 0)
    monkeypatch.setattr(profile, "_nearest_profile", lambda store, content: 0.5)
    monkeypatch.setattr(profile, "PROFILE_GATE_COSINE", 0.4)
    res = profile.save_fact(object(), "The user reviews pull requests in the morning.", source="reflect", tags="u")
    assert res.startswith("Skipped: same fact already stored")


def test_prohibition_cap_reads_the_module_constant(monkeypatch):
    chunk = distill._Chunk("", 2, set(), True)
    entry = {"content": "never do X", "weight": "high", "source_msgs": [2]}
    monkeypatch.setattr(distill, "CAP_ASSERTED_PROHIBITIONS", False)
    assert distill._apply_prohibition_cap("never do X", "agent-asserted", entry, chunk) == "agent-asserted"
    assert entry["weight"] == "high"
