"""Regression 2026-12-07: a report written minutes earlier with "Coverage:
2026-11-01 to 2026-11-15" in its head was stamped "written on 2026-11-15
(22 days ago)". The stamp now uses the file's mtime for workspace files (fresh
files get no note), and without an mtime it ignores dates inside a range."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from core.source_stamp import resolve_mtime, source_path, stamp

REPORT = "# Weekly report\n\nCoverage: 2026-11-01 to 2026-11-15\n\nAll fine.\n"


def _write(tmp_path, text=REPORT, age_days=0.0):
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    f = docs / "report.md"
    f.write_text(text)
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(f, (t, t))
    return f


def _note(tool, args, content, roots):
    return stamp(tool, args, content, mtime=resolve_mtime(source_path(tool, args), roots))


def test_a_fresh_report_gets_no_note(tmp_path):
    f = _write(tmp_path)
    assert _note("file_read", {"path": "docs/report.md"}, f.read_text(), [tmp_path]) == ""
    assert _note("bash", {"command": "cat docs/report.md"}, f.read_text(), [tmp_path]) == ""


def test_an_old_report_without_a_header_is_dated_by_its_mtime(tmp_path):
    f = _write(tmp_path, age_days=40)
    note = _note("file_read", {"path": "docs/report.md"}, f.read_text(), [tmp_path])
    expected = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).date().isoformat()
    assert f"written on {expected}" in note


def test_an_old_report_with_a_header_keeps_the_header_date(tmp_path):
    f = _write(tmp_path, text="Last updated: 2026-10-01\n" + REPORT, age_days=40)
    note = _note("file_read", {"path": "docs/report.md"}, f.read_text(), [tmp_path])
    assert "written on 2026-10-01" in note


def test_without_an_mtime_range_dates_are_not_the_write_date():
    now = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()
    note = stamp("file_read", {"path": "docs/report.md"}, REPORT, now=now)
    assert note and "2026-11-15" not in note and "2026-11-01" not in note


def test_a_path_outside_the_roots_has_no_mtime(tmp_path, tmp_path_factory):
    f = _write(tmp_path)
    other = tmp_path_factory.mktemp("roots")
    assert resolve_mtime(str(f), [other]) is None
    assert resolve_mtime("docs/report.md", [other]) is None
    assert resolve_mtime(str(f), [tmp_path]) is not None


def test_source_path_reads_shell_operands():
    assert source_path("bash", {"command": "sed -n '1,40p' notes.txt"}) == "notes.txt"
    assert source_path("bash", {"command": "head -n 5 docs/a.md"}) == "docs/a.md"
    assert source_path("bash", {"command": "pytest -q"}) is None
