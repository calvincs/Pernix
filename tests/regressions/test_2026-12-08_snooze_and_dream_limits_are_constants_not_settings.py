"""The snooze intervals, cluster threshold and dream backlog cap are constants (2026-12-08).

`snooze_dedup_interval_days`, `snooze_consolidation_interval_hours`,
`snooze_consolidation_cluster_threshold` and `dream_max_pending` were
settings nobody tuned. They are now module constants with the same values,
read at call time, and the code no longer reads the settings.
"""

from __future__ import annotations

import re
from pathlib import Path

import core.dream as dream
import core.snooze as snooze
from core.memory import consolidate

ROOT = Path(__file__).resolve().parents[2]
KEYS = (
    "snooze_dedup_interval_days",
    "snooze_consolidation_interval_hours",
    "snooze_consolidation_cluster_threshold",
    "dream_max_pending",
)
FILES = ("core/snooze.py", "core/memory/consolidate.py", "core/dream/__init__.py")


def test_constants_keep_the_old_values():
    assert snooze.DEDUP_INTERVAL_DAYS == 7
    assert snooze.CONSOLIDATION_INTERVAL_HOURS == 24
    assert consolidate.CLUSTER_THRESHOLD == 0.55
    assert dream.DREAM_MAX_PENDING == 200


def test_source_no_longer_reads_the_settings():
    for rel in FILES:
        text = (ROOT / rel).read_text()
        for key in KEYS:
            assert not re.search(rf"settings\.{key}\b|getattr\(\s*\w*settings\w*,\s*[\"']{key}[\"']", text), (rel, key)


def _sig(name, words):
    return consolidate.FileSignature(
        name=name, normalized=name, name_tokens=set(name.split(".")), keywords=set(words), entry_count=5
    )


def test_clustering_reads_the_module_constant(monkeypatch):
    sigs = [_sig("pernix.alpha", ["deploy", "box"]), _sig("pernix.beta", ["deploy", "notes"])]
    monkeypatch.setattr(consolidate, "CLUSTER_THRESHOLD", 0.01)
    assert consolidate.find_clusters(sigs) == [["pernix.alpha", "pernix.beta"]]
    monkeypatch.setattr(consolidate, "CLUSTER_THRESHOLD", 2.0)
    assert consolidate.find_clusters(sigs) == []
