"""The start-up cleanup of files that removed features left behind.

core/upgrade_cleanup.py is the disk half of the migrations: it removes the
canary folders, the grader hold-out fixtures and the dream report files, on
every install, at every start. Pinned here: it removes exactly those, keeps
everything else, follows no symlink, logs what it did, and a second run is
a no-op.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from core.upgrade_cleanup import remove_leftovers


@pytest.fixture
def tree(tmp_path):
    data = tmp_path / "data"
    work = data / "workspace"
    (data / "canaries" / "sample-task").mkdir(parents=True)
    (data / "canaries" / "sample-task" / "CANARY.md").write_text("task")
    (data / "canaries" / ".retired" / "old").mkdir(parents=True)
    (work / ".canary-serve" / "run-1").mkdir(parents=True)
    (data / "eval" / "grader").mkdir(parents=True)
    (data / "eval" / "grader" / "01-case.json").write_text("{}")
    (work / "dreams").mkdir(parents=True)
    (work / "dreams" / "DREAM-2026-11-01.md").write_text("report")
    (work / "dreams" / "DREAM-2026-11-08.md").write_text("report")
    (data / "adaptive").mkdir()
    (data / "adaptive" / "ADAPTIVE.md").write_text("rules")
    # Things that must survive.
    (data / "skills" / "a-skill").mkdir(parents=True)
    (data / "skills" / "a-skill" / "SKILL.md").write_text("skill")
    (data / "settings.json").write_text("{}")
    (work / "project").mkdir()
    (work / "project" / "notes.md").write_text("mine")
    return data, work


def test_it_removes_the_leftovers_and_nothing_else(tree, caplog):
    data, work = tree
    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        removed = remove_leftovers(data, work)

    assert not (data / "canaries").exists()
    assert not (work / ".canary-serve").exists()
    assert not (data / "eval").exists()
    assert not (work / "dreams").exists()
    assert not (data / "adaptive").exists()
    assert (data / "skills" / "a-skill" / "SKILL.md").read_text() == "skill"
    assert (data / "settings.json").exists()
    assert (work / "project" / "notes.md").read_text() == "mine"

    assert len(removed) == 7
    logged = [r.getMessage() for r in caplog.records]
    assert sum(m.startswith("Upgrade cleanup: removed") for m in logged) == 7
    assert any("canaries" in m for m in logged)


def test_a_second_run_does_nothing_and_logs_nothing(tree, caplog):
    data, work = tree
    remove_leftovers(data, work)
    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        assert remove_leftovers(data, work) == []
    assert caplog.records == []


def test_a_clean_install_is_untouched(tmp_path, caplog):
    data = tmp_path / "data"
    (data / "workspace").mkdir(parents=True)
    with caplog.at_level(logging.INFO, logger="pernix.upgrade_cleanup"):
        assert remove_leftovers(data, data / "workspace") == []
    assert caplog.records == []
    assert remove_leftovers(tmp_path / "missing", tmp_path / "missing" / "workspace") == []


def test_other_files_keep_their_folder(tree):
    data, work = tree
    (work / "dreams" / "my-own-notes.md").write_text("keep me")
    (data / "eval" / "other").mkdir()
    remove_leftovers(data, work)
    assert sorted(p.name for p in (work / "dreams").iterdir()) == ["my-own-notes.md"]
    assert (data / "eval" / "other").is_dir()
    assert not (data / "eval" / "grader").exists()


def test_a_symlink_is_unlinked_not_followed(tmp_path):
    data = tmp_path / "data"
    work = data / "workspace"
    work.mkdir(parents=True)
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep")
    (precious / "DREAM-2026-01-01.md").write_text("keep")
    (data / "canaries").symlink_to(precious, target_is_directory=True)
    (work / "dreams").symlink_to(precious, target_is_directory=True)

    remove_leftovers(data, work)
    assert not (data / "canaries").is_symlink() and not (data / "canaries").exists()
    assert (work / "dreams").is_symlink(), "a linked dreams folder is left alone"
    assert sorted(p.name for p in precious.iterdir()) == ["DREAM-2026-01-01.md", "keep.txt"]


def test_a_failure_is_logged_and_never_raised(tree, monkeypatch, caplog):
    data, work = tree

    def _boom(*a, **kw):
        raise OSError("read-only file system")

    monkeypatch.setattr("core.upgrade_cleanup.shutil.rmtree", _boom)
    with caplog.at_level(logging.WARNING, logger="pernix.upgrade_cleanup"):
        removed = remove_leftovers(data, work)
    assert (data / "canaries").exists()
    assert not any("canaries" in r for r in removed)
    assert any("could not remove" in r.getMessage() for r in caplog.records)


def test_the_defaults_are_the_data_folder_and_the_workspace(tmp_path, monkeypatch):
    """With no arguments it works on the folder settings.json lives in and
    on the configured workspace, which is what the server start passes."""
    monkeypatch.setattr("config.SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "ws"))
    (tmp_path / "canaries").mkdir()
    (tmp_path / "ws" / ".canary-serve").mkdir(parents=True)
    removed = remove_leftovers()
    assert sorted(Path(r).name for r in removed) == [".canary-serve", "canaries"]


def test_the_server_start_calls_it_after_the_migrations():
    src = (Path(__file__).resolve().parent.parent / "api" / "app.py").read_text()
    assert src.index("init_db()") < src.index("remove_leftovers")
    assert "asyncio.to_thread(remove_leftovers)" in src
