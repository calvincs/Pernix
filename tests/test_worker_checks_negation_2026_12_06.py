"""Worker checks: negated paths are not deliverables, a file older than the
run does not count as written, and big dependency trees do not hide a
deliverable from the basename walk."""

import os
import time

from core.worker_checks import checks_row, deliverable_paths, missing_deliverable_gate, run_checks


def test_do_not_touch_list_is_not_a_deliverable():
    assert deliverable_paths("Do not touch A.md, B.md. Write C.md") == ["C.md"]


def test_write_then_do_not_modify():
    assert deliverable_paths("Write A.md; do not modify B.md") == ["A.md"]


def test_lean_tex_ipynb_are_deliverables():
    assert deliverable_paths("Write the proof to Proof/Main.lean") == ["Proof/Main.lean"]
    assert deliverable_paths("Create paper.tex and save the notebook as nb.ipynb") == ["paper.tex", "nb.ipynb"]


def test_pre_existing_file_is_never_missing(tmp_path):
    f = tmp_path / "report.md"
    f.write_text("old")
    old = time.time() - 3600
    os.utime(f, (old, old))
    checks = run_checks(
        "w", task="Write report.md", final_reply="done", attempt_msgs=[], workspace=tmp_path, run_started=time.time()
    )
    assert checks["deliverables_missing"] == []
    assert "report.md" in checks["deliverables_stale"]
    assert "report.md" in checks["deliverables_found"]
    row = checks_row(checks)
    assert row["verdict"] == "pass"
    gate = missing_deliverable_gate(["other.md"], {"other.md": "x"})
    assert "pre-existing" in gate.output_tail


def test_fresh_file_is_found(tmp_path):
    start = time.time()
    (tmp_path / "report.md").write_text("new")
    checks = run_checks(
        "w", task="Write report.md", final_reply="done", attempt_msgs=[], workspace=tmp_path, run_started=start
    )
    assert checks["deliverables_found"] == {"report.md": str(tmp_path / "report.md")}
    assert checks["deliverables_stale"] == {}


def test_fresh_copy_elsewhere_beats_stale_exact_path(tmp_path):
    stale = tmp_path / "report.md"
    stale.write_text("old")
    old = time.time() - 3600
    os.utime(stale, (old, old))
    start = time.time()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "report.md").write_text("new")
    checks = run_checks(
        "w", task="Write report.md", final_reply="done", attempt_msgs=[], workspace=tmp_path, run_started=start
    )
    assert checks["deliverables_found"]["report.md"].endswith("sub/report.md")


def test_big_lake_tree_does_not_hide_a_deliverable(tmp_path):
    lake = tmp_path / ".lake" / "packages"
    lake.mkdir(parents=True)
    for i in range(25):
        d = lake / f"p{i}"
        d.mkdir()
        for j in range(1000):
            (d / f"f{j}.olean").touch()
    (tmp_path / "zz").mkdir()
    (tmp_path / "zz" / "out.md").write_text("x")
    checks = run_checks("w", task="Write out.md", final_reply="done", attempt_msgs=[], workspace=tmp_path)
    assert "out.md" in checks["deliverables_found"]


def test_home_root_searched_first(tmp_path):
    home = tmp_path / "home"
    shared = tmp_path / "shared"
    home.mkdir()
    shared.mkdir()
    (home / "a.md").write_text("home")
    (shared / "a.md").write_text("shared")
    checks = run_checks("w", task="Write a.md", final_reply="", attempt_msgs=[], workspace=shared, roots=[home, shared])
    assert checks["deliverables_found"]["a.md"] == str(home / "a.md")


def test_prune_dirs_drops_dot_and_dependency_trees():
    from core.worker_checks import prune_dirs

    dirs = [".lake", ".git", "node_modules", "venv", "__pycache__", "build", "dist", "src", "docs"]
    prune_dirs(dirs)
    assert dirs == ["src", "docs"]


def test_negation_before_a_write_cue_does_not_drop_the_deliverable():
    cases = {
        "Leave your findings in findings.md.": ["findings.md"],
        "Do not stop until you have written results.json.": ["results.json"],
        "If the file does not exist, create notes.md.": ["notes.md"],
        "Don't forget to save the table to out/table.csv.": ["out/table.csv"],
        "Without changing the public API, write tests to tests/test_api.py.": ["tests/test_api.py"],
        "Write a report (not more than 2 pages) to report.md": ["report.md"],
    }
    for task, want in cases.items():
        assert deliverable_paths(task) == want, task


def test_real_negations_still_excluded():
    assert deliverable_paths("Do not touch PLAN.md, SUMMARY.md") == []
    assert deliverable_paths("Write out.md and leave config.yaml alone.") == ["out.md"]


def test_follow_up_run_keeps_run_one_deliverable_and_holds_new_one_to_the_turn(tmp_path):
    created = time.time() - 3600
    run1 = tmp_path / "report.md"
    run1.write_text("from run 1")
    os.utime(run1, (created + 60, created + 60))
    extra = tmp_path / "extra.md"
    extra.write_text("older than the follow-up")
    os.utime(extra, (created + 120, created + 120))
    turn_started = time.time() - 5
    checks = run_checks(
        "w",
        task="Write report.md\n\nAlso write extra.md",
        final_reply="",
        attempt_msgs=[],
        workspace=tmp_path,
        run_started=created,
        turn_task="Also write extra.md",
        turn_started=turn_started,
    )
    assert "report.md" in checks["deliverables_found"]
    assert checks["deliverables_missing"] == []
    assert "extra.md" in checks["deliverables_stale"]


def test_review_dump_then_write_report_names_only_the_output(tmp_path):
    """The file to review is input; only the report is a deliverable, and a
    pre-existing input never triggers a retry."""
    task = "Review the memory dump file `in/a.md` and list problems. WRITE the report to `out/a.md`."
    assert deliverable_paths(task) == ["out/a.md"]
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "a.md").write_text("old input")
    old = time.time() - 3600
    os.utime(tmp_path / "in" / "a.md", (old, old))
    start = time.time()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "a.md").write_text("report")
    checks = run_checks("w", task=task, final_reply="done", attempt_msgs=[], workspace=tmp_path, run_started=start)
    assert list(checks["deliverables_found"]) == ["out/a.md"]
    assert checks["deliverables_missing"] == [] and checks["flags"] == []


def test_stated_word_budget_flags_an_oversized_deliverable(tmp_path):
    from core.worker_checks import size_budget_gate, stated_budgets

    assert stated_budgets("Keep it under 300 words and at most 2 pages") == [(300.0, "words")]
    assert stated_budgets("no more than 4 KB") == [(4096.0, "bytes")]
    start = time.time()
    (tmp_path / "s.md").write_text("word " * 400)
    task = "Write a summary to s.md, under 300 words."
    checks = run_checks("w", task=task, final_reply="", attempt_msgs=[], workspace=tmp_path, run_started=start)
    assert checks["over_budget"] == ["s.md has 400 words, budget 300"]
    assert checks_row(checks)["verdict"] == "flagged"
    assert size_budget_gate(checks["over_budget"]).passed is False
    (tmp_path / "s.md").write_text("word " * 310)
    checks = run_checks("w", task=task, final_reply="", attempt_msgs=[], workspace=tmp_path, run_started=start)
    assert checks["over_budget"] == []
