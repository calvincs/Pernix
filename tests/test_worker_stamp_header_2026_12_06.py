"""The clean worker stamp reads as a plain result line, not a warning.

The old first line, `# AUTO-STAMPED (...; worker did not write an explicit
summary)`, was read by models as an alarm. The new line is neutral. Old
stamps stay on disk, so readers recognize both wordings.
"""

from core.extensions.orchestration import report


def test_new_header_is_neutral():
    line = report.stamp_header("checks passed")
    assert line == "# Worker result (last reply; no report file was written; checks passed)\n"
    assert "AUTO-STAMPED" not in line


def test_both_wordings_are_recognized():
    assert report.is_stamp_header(report.stamp_header("reflect=pass").rstrip("\n"))
    assert report.is_stamp_header("# AUTO-STAMPED (reflect=pass; worker did not write an explicit summary)")
    assert report.is_stamp_header("# AUTO-STAMPED (reflect=pass)")


def test_other_lines_are_not_stamp_headers():
    assert not report.is_stamp_header("# Results")
    assert not report.is_stamp_header("# CANCELLED (stopped by its parent)")
    assert not report.is_stamp_header("Worker result (last reply)")


def test_strip_removes_old_and_new_headers():
    body, found = report.strip_stamp_header(
        "# AUTO-STAMPED (no grade; worker did not write an explicit summary)\nA done"
    )
    assert (body, found) == ("A done", True)
    body, found = report.strip_stamp_header(report.stamp_header("no grade") + "line one\nline two\n")
    assert (body, found) == ("line one\nline two", True)
    body, found = report.strip_stamp_header("# Report\nfindings")
    assert (body, found) == ("# Report\nfindings", False)
