"""A file-not-found error names where a file of the same name is now, when
the workspace maintenance job (or anything else) moved it."""

import os
import time

from core import incognito
from core.tools.paths import root_mismatch_hint


def test_moved_file_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "reports" / "2026").mkdir(parents=True)
    (tmp_path / "reports" / "2026" / "summary.md").write_text("x")
    hint = root_mismatch_hint("summary.md")
    assert "A file with this name exists at: reports/2026/summary.md" in hint
    assert "(it may have been moved)" in hint


def test_newest_first_and_at_most_three(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    now = time.time()
    for i in range(5):
        d = tmp_path / f"d{i}"
        d.mkdir()
        f = d / "notes.md"
        f.write_text("x")
        os.utime(f, (now - 100 * (5 - i), now - 100 * (5 - i)))
    hint = root_mismatch_hint("old/notes.md")
    assert hint.count("notes.md") == 3
    assert hint.index("d4/notes.md") < hint.index("d3/notes.md") < hint.index("d2/notes.md")


def test_no_hit_keeps_the_clean_error(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    (tmp_path / "other.md").write_text("x")
    assert root_mismatch_hint("missing.md") == ""


def test_dot_dirs_are_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path))
    for d in (".git", ".lake", "node_modules"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "config.md").write_text("x")
    assert root_mismatch_hint("config.md") == ""


def test_incognito_searches_only_its_own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr("config.settings.workspace_dir", str(tmp_path / "shared"))
    monkeypatch.setattr(incognito, "INCOGNITO_ROOT", tmp_path / "incognito")
    (tmp_path / "shared" / "sub").mkdir(parents=True)
    (tmp_path / "shared" / "sub" / "plan.md").write_text("shared")
    own = incognito.workspace_dir("r1")
    (own / "moved").mkdir(parents=True)
    (own / "moved" / "mine.md").write_text("x")
    with incognito.scope("r1"):
        assert root_mismatch_hint("plan.md") == ""
        assert "moved/mine.md" in root_mismatch_hint("mine.md")
