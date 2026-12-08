"""2026-12-08: the kernel limits became constants in core.kernel, but the
snapshot pruner still read the retired setting for its retention window.
It now reads the constant, at call time."""

import inspect
import os
import time

import core.kernel as kernel
from core import retention


def test_the_pruner_does_not_read_the_setting():
    assert "kernel_snapshot_retention_days" not in inspect.getsource(retention)


def test_the_pruner_follows_the_constant(tmp_path, monkeypatch):
    stale = tmp_path / "old-session"
    stale.mkdir()
    (stale / "state.pkl").write_bytes(b"x")
    old = time.time() - 10 * 86400
    os.utime(stale / "state.pkl", (old, old))
    os.utime(stale, (old, old))

    monkeypatch.setattr(kernel, "KERNEL_SNAPSHOT_RETENTION_DAYS", 30)
    assert retention.prune_kernel_snapshots(root=tmp_path) == 0
    assert stale.exists()

    monkeypatch.setattr(kernel, "KERNEL_SNAPSHOT_RETENTION_DAYS", 5)
    assert retention.prune_kernel_snapshots(root=tmp_path) == 1
    assert not stale.exists()

    monkeypatch.setattr(kernel, "KERNEL_SNAPSHOT_RETENTION_DAYS", 0)
    assert retention.prune_kernel_snapshots(root=tmp_path) == 0
