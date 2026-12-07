"""Workspace hygiene sweeps (core/retention.py) and the legacy-backup rotation duty."""

import os
import time
from pathlib import Path

from core import retention

OLD = time.time() - 60 * 86400


def _age(path: Path, when: float = OLD) -> None:
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(root, name), (when, when), follow_symlinks=False)
    os.utime(path, (when, when))


def _venv(path: Path) -> Path:
    (path / "lib").mkdir(parents=True)
    (path / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (path / "lib" / "big.bin").write_bytes(b"x" * 1000)
    return path


def test_kernel_snapshots_old_removed_recent_kept(tmp_path):
    old = tmp_path / "aaa"
    new = tmp_path / "bbb"
    for d in (old, new):
        d.mkdir()
        (d / "state.pkl").write_bytes(b"1")
    _age(old)
    assert retention.prune_kernel_snapshots(30, root=tmp_path) == 1
    assert not old.exists() and new.exists()


def test_kernel_snapshots_zero_disables(tmp_path):
    d = tmp_path / "aaa"
    d.mkdir()
    _age(d)
    assert retention.prune_kernel_snapshots(0, root=tmp_path) == 0
    assert d.exists()


def test_nested_venv_removed_top_level_venv_kept(tmp_path):
    top = _venv(tmp_path / ".venv")
    nested = _venv(tmp_path / "summaries" / "vid1" / ".venv-diar")
    fresh = _venv(tmp_path / "summaries" / "vid2" / ".venv")
    work = tmp_path / "summaries" / "vid1" / "summary.md"
    work.write_text("keep me")
    _age(top)
    _age(nested)
    assert retention.prune_stale_venvs(7, workspace=tmp_path) == 1
    assert top.exists(), "the workspace's own venv is never a candidate"
    assert not nested.exists()
    assert fresh.exists()
    assert work.exists(), "work products beside a venv are untouched"


def test_dir_named_venv_without_pyvenv_cfg_is_not_a_venv(tmp_path):
    fake = tmp_path / "proj" / ".venv-notes"
    fake.mkdir(parents=True)
    (fake / "notes.md").write_text("x")
    _age(fake)
    assert retention.prune_stale_venvs(7, workspace=tmp_path) == 0
    assert fake.exists()


def test_venv_symlink_is_never_followed(tmp_path):
    outside = _venv(tmp_path / "outside" / ".venv")
    ws = tmp_path / "ws"
    (ws / "proj").mkdir(parents=True)
    (ws / "proj" / ".venv").symlink_to(outside)
    _age(outside)
    retention.prune_stale_venvs(7, workspace=ws)
    assert outside.exists()


def test_cache_cap_empties_only_oversized_cache(tmp_path):
    pip = tmp_path / ".cache" / "pip"
    uv = tmp_path / ".cache" / "uv"
    pip.mkdir(parents=True)
    uv.mkdir(parents=True)
    (pip / "wheel").write_bytes(os.urandom(3 * 1024 * 1024))
    (uv / "small").write_bytes(b"x")
    freed = retention.cap_workspace_caches(1, workspace=tmp_path)
    assert freed >= 3 * 1024 * 1024
    assert not pip.exists() and uv.exists()


def test_scratch_dir_names_reject_paths(monkeypatch):
    monkeypatch.setattr(retention.settings, "workspace_scratch_dirs", "obscura-tmp, ../etc, a/b, .venv, ,cache-tmp")
    assert retention._scratch_dir_names() == ["obscura-tmp", "cache-tmp"]


def test_scratch_dirs_aged_out(tmp_path, monkeypatch):
    monkeypatch.setattr(retention.settings, "workspace_scratch_dirs", "obscura-tmp")
    scratch = tmp_path / "obscura-tmp"
    (scratch / "old").mkdir(parents=True)
    (scratch / "new").mkdir()
    _age(scratch / "old")
    assert retention.prune_workspace_scratch_dirs(14, workspace=tmp_path) == 1
    assert scratch.exists() and (scratch / "new").exists()


def test_hygiene_alerts_and_stores_size(tmp_path, monkeypatch):
    (tmp_path / "f").write_bytes(b"x" * 4096)
    monkeypatch.setattr(retention.settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(retention, "prune_kernel_snapshots", lambda: 0)
    stored, notices = {}, []
    monkeypatch.setattr(retention.db, "set_snooze_state", lambda k, v: stored.__setitem__(k, v))
    import core.notices

    monkeypatch.setattr(core.notices, "notify", lambda *a, **k: notices.append((a, k)) or "id")
    monkeypatch.setattr(retention.settings, "workspace_alert_gb", 0)
    r = retention.workspace_hygiene()
    assert r["workspace_bytes"] >= 4096 and retention.WORKSPACE_SIZE_STATE_KEY in stored
    assert not notices
    # Any non-empty workspace is over a 1-byte level; patch the GB unit down.
    monkeypatch.setattr(retention.settings, "workspace_alert_gb", 1)
    monkeypatch.setattr(retention, "measure_workspace", lambda: 2 * 1024**3)
    r = retention.workspace_hygiene()
    assert r.get("alert") and notices and notices[0][0][0] == "system.workspace_large"


def test_legacy_rotation_duty_respects_switch(tmp_path, monkeypatch):
    from maintenance import MaintenanceRunner
    from scripts import backup

    legacy = tmp_path / ".backups"
    legacy.mkdir()
    monkeypatch.setattr(backup, "legacy_backups_dir", lambda: legacy)
    calls = []
    monkeypatch.setattr(
        backup, "rotate", lambda keep, dry, root: calls.append((keep, dry, root)) or {"removed": [], "kept": 0}
    )
    monkeypatch.setattr(backup.settings, "legacy_backups_auto_rotate", False)
    assert MaintenanceRunner()._duty_rotate_legacy_backups() == "skipped"
    monkeypatch.setattr(backup.settings, "legacy_backups_auto_rotate", True)
    MaintenanceRunner()._duty_rotate_legacy_backups()
    assert calls and calls[0][1] is False and calls[0][2] == legacy
