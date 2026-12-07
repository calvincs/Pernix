"""Pernix — deterministic checks on a worker's turn.

These replace the LLM verdict as the source of a worker's result header — the
one reflect output a parent actually acts on (it reads the transcript of every
worker flagged non-pass). The 2026-11-05 review found the grader wrong on most
of the non-pass verdicts that could be checked, and false ESCALATED headers on
finished work (8284dd1ced45, 64b7ff916658). The worker retries that did pay
were two shapes a program can see on its own:

  * the task named an output file and the worker never wrote it
    (d228d7d85697, 51a6e9e1afe6, 8aed50b072e6);
  * the reply cited identifiers or table rows no tool result contains
    (614eee2726a3, 64b7ff916658) — the mechanical `_grounding_check`. Its
    findings are recorded, not flagged: too imprecise (see run_checks).

Plus the deterministic gates that already ran for the turn. Nothing here calls
a model. The result is written as a `reflect` row with reflect_mode="checks",
so every existing reader (finalize stamp, get_worker_result, the parent's
resume manifest, sibling sharing) reads it through run_scoped_reflect.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger("pernix.worker_checks")

# A file the task asks to be written. Every path-like token with an output
# extension is a candidate; it counts as a deliverable when the nearest cue
# before it (within the same short window) is a write cue, not a read cue.
# Field case afa58208c13a: the task put the path under an "Output file
# requirements" heading as "- Path: /app/docs/x.md" — no verb in that clause.
_EXT = r"(?:md|markdown|txt|json|jsonl|csv|tsv|yaml|yml|html|xml|py|sh|sql|log|toml|ini|png|svg|lean|tex|ipynb)"
_PATH_RE = re.compile(
    rf"(?<![\w/:.])(?P<path>(?:~|\.{{1,2}})?/?[\w.\-]+(?:/[\w.\-]+)*\.{_EXT})(?![\w/])", re.IGNORECASE
)
_WRITE_CUE = re.compile(
    r"\bleave\b[^.;\n]{0,60}?\b(?:in|at|to|into)\b|"
    r"\b(?:write|writes|writing|written|save|saves|saving|saved|create|creates|creating|produce|output|"
    r"outputs|deliverable|deliverables|destination|generate|export|store|persist)\b",
    re.IGNORECASE,
)
_READ_CUE = re.compile(
    r"\b(?:read|reads|reading|fetch|fetches|open|load|loads|from|source|input|inputs|parse|analy[sz]e|"
    r"review|inspect|scan|audit|see|under|in)\b",
    re.IGNORECASE,
)
_CUE_WINDOW = 160
# "Do not touch A.md, B.md" names files the worker must leave alone. A path is
# not a deliverable when one of these stands between its sentence start and it.
_NEGATION_CUE = re.compile(
    r"\b(?:do\s+not|don'?t|never|without|must\s+not|avoid|except|not)\b",
    re.IGNORECASE,
)
# "Leave X alone" negates only with its object word after the path; a bare
# "leave your findings in X" is a write.
_LEAVE_RE = re.compile(r"\bleave\b", re.IGNORECASE)
_LEAVE_TAIL = re.compile(r"^[^.;\n]{0,40}?\b(?:alone|untouched|as[\s-]+is|unchanged|intact)\b", re.IGNORECASE)
_PARENS = re.compile(r"\([^()]*\)")
_SENTENCE_BREAK = re.compile(r"\n|;|\.\s")
_URLISH = re.compile(r"^(?:https?:|www\.)", re.IGNORECASE)

_WALK_CAP = 20000  # files visited when looking for a deliverable by basename
# Trees no deliverable lives in, and big enough (a Lean .lake holds tens of
# thousands of files) to use up the walk cap before the real folders.
_PRUNE_DIRS = frozenset({".lake", ".venv", "venv", "node_modules", "__pycache__", "build", "dist"})
# Filesystem mtimes and the recorded run start come from different clocks
# (and some filesystems keep 1-2 s resolution).
_FRESH_SLACK_S = 2.0


def prune_dirs(dirs: list[str]) -> None:
    """Drop dot-directories and build/dependency trees from an os.walk, in place."""
    dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _PRUNE_DIRS]


def _negated(text: str, start: int, end: int) -> bool:
    """True when the path is something the task says not to touch.

    A negation cue between the sentence start and the path counts only when
    no write cue follows it ("Do not stop until you have written X" is a
    write); parenthesized asides ("(not more than 2 pages)") are ignored.
    "Leave X alone/untouched/as is" negates too."""
    breaks = [m.end() for m in _SENTENCE_BREAK.finditer(text, 0, start)]
    clause = _PARENS.sub(" ", text[breaks[-1] if breaks else 0 : start])
    if _LEAVE_RE.search(clause) and _LEAVE_TAIL.search(text[end:]):
        return True
    last_neg = max((m.end() for m in _NEGATION_CUE.finditer(clause)), default=-1)
    if last_neg < 0:
        return False
    return not _WRITE_CUE.search(clause, last_neg)


def deliverable_paths(task: str) -> list[str]:
    """Output files the task text asks the worker to write, in order, unique."""
    text = task or ""
    out: list[str] = []
    for m in _PATH_RE.finditer(text):
        p = m.group("path").strip().rstrip(".,)")
        if not p or p in out:
            continue
        start = m.start()
        # Skip anything that is part of a URL.
        line_start = text.rfind("\n", 0, start) + 1
        if re.search(r"https?://\S*$", text[line_start:start]):
            continue
        if _negated(text, start, m.end()):
            continue
        window = text[max(0, start - _CUE_WINDOW) : start]
        last_write = max((w.end() for w in _WRITE_CUE.finditer(window)), default=-1)
        last_read = max((r.end() for r in _READ_CUE.finditer(window)), default=-1)
        # >=: a "leave ... in" write cue ends where its own "in" read cue does.
        if last_write >= 0 and last_write >= last_read:
            out.append(p)
    return out[:8]


def _usable(c: Path, since: float | None) -> str:
    """'fresh', 'stale' (exists but older than this run) or '' (absent/empty)."""
    try:
        st = c.stat()
    except OSError:
        return ""
    if not c.is_file() or st.st_size <= 0:
        return ""
    if since is not None and st.st_mtime + _FRESH_SLACK_S < since:
        return "stale"
    return "fresh"


def _find_ex(path: str, roots: list[Path], since: float | None = None) -> tuple[str | None, str | None]:
    """(fresh hit, stale hit) for a deliverable. Exact location under each root
    first, then the same basename anywhere under the roots (agents often pick a
    subfolder). A file older than `since` (the run's start) was not written by
    this run: it is returned as the stale hit, never as the fresh one."""
    p = Path(os.path.expanduser(path))
    stale: str | None = None
    candidates = [p] if p.is_absolute() else [r / p for r in roots]
    for c in candidates:
        state = _usable(c, since)
        if state == "fresh":
            return str(c), None
        if state == "stale" and stale is None:
            stale = str(c)
    base = p.name
    seen = 0
    for root in roots:
        try:
            for dirpath, dirs, files in os.walk(root):
                prune_dirs(dirs)
                if base in files:
                    hit = Path(dirpath) / base
                    state = _usable(hit, since)
                    if state == "fresh":
                        return str(hit), None
                    if state == "stale" and stale is None:
                        stale = str(hit)
                seen += len(files)
                if seen > _WALK_CAP:
                    return None, stale
        except OSError:
            continue
    return None, stale


def _find(path: str, workspace: Path) -> str | None:
    """Where the deliverable is, or None (no freshness check)."""
    return _find_ex(path, [workspace])[0]


def run_checks(
    session_id: str,
    *,
    task: str,
    final_reply: str,
    attempt_msgs: list[dict],
    workspace: Path,
    gate_results: list | None = None,
    roots: list[Path] | None = None,
    run_started: float | None = None,
    turn_task: str = "",
    turn_started: float | None = None,
) -> dict:
    """Every deterministic check that applies to this turn, and what it found.

    `roots` are searched in order (the worker's own home first); `workspace`
    alone is used when none are given. With `run_started` (epoch seconds), a
    file older than the run counts as missing: it was there before the worker.
    A path that only `turn_task` (this turn's follow-up) names is held to
    `turn_started` instead: the follow-up asked for it, so this run owes it.
    """
    from core.gates import failing

    search = list(roots or []) or [workspace]
    found: dict[str, str] = {}
    missing: list[str] = []
    stale: dict[str, str] = {}
    spawn_paths = set(deliverable_paths(task.replace(turn_task, "") if turn_task else task))
    for path in deliverable_paths(task):
        since = run_started if (path in spawn_paths or turn_started is None) else turn_started
        where, old = _find_ex(path, search, since)
        if where:
            found[path] = where
        elif old:
            # The file was there before this run. It is never a missing
            # deliverable: the task may have named an existing file to
            # review, or the old copy may already be right.
            found[path] = old
            stale[path] = old
        else:
            missing.append(path)

    ungrounded: list[str] = []
    unverified_rows: list[str] = []
    try:
        from core.reflect import _grounding_check

        g = _grounding_check(final_reply or "", attempt_msgs, task or "")
        ungrounded = list(g.get("ungrounded") or [])
        unverified_rows = list(g.get("unverified_rows") or [])
    except Exception as e:
        logger.debug("grounding check failed for %s: %s", session_id, e)

    over_budget = _size_budget_failures(task, found, stale)

    gates = list(gate_results or [])
    gates_failed = [g.name for g in failing(gates)]
    gates_passed = sum(1 for g in gates if getattr(g, "passed", False))

    # Only checks with high precision flag the result. The grounding check is
    # recorded but does not flag: run over the box's last 150 workers it
    # flagged 9, most of them false — `typing.TypeVar` on a page that has it,
    # and every file:line citation (line numbers never appear verbatim in a
    # tool result). A noisy flag is the false-ESCALATED problem again.
    flags: list[str] = []
    if missing:
        flags.append("missing deliverable: " + ", ".join(_describe_missing(missing, stale)))
    if over_budget:
        flags.append("over stated size budget: " + "; ".join(over_budget))
    if gates_failed:
        flags.append("gate failed: " + ", ".join(gates_failed))

    checked = bool(found or missing or gates)
    return {
        "deliverables_found": found,
        "deliverables_missing": missing,
        "deliverables_stale": stale,
        "over_budget": over_budget,
        "gates_failed": gates_failed,
        "gates_passed": gates_passed,
        "ungrounded": ungrounded[:12],
        "unverified_rows": unverified_rows[:6],
        "flags": flags,
        "checked": checked,
    }


# A length or size budget the task states: "under 500 words", "at most 40
# lines", "no more than 2000 characters", "max 8 KB". Pages and other
# units a program cannot count are ignored.
_BUDGET_RE = re.compile(
    r"\b(?:under|below|less\s+than|fewer\s+than|at\s+most|no\s+more\s+than|not\s+more\s+than|"
    r"max(?:imum)?(?:\s+of)?|up\s+to|within|<=?)\s*(?P<n>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>words?|lines?|char(?:acter)?s?|bytes?|kb|kib|mb|mib)\b",
    re.IGNORECASE,
)
# A budget is a target, not a hard wall: allow a little over before flagging.
_BUDGET_SLACK = 1.10


def stated_budgets(task: str) -> list[tuple[float, str]]:
    """(limit, unit) pairs the task states; unit is words|lines|chars|bytes."""
    out: list[tuple[float, str]] = []
    for m in _BUDGET_RE.finditer(task or ""):
        try:
            n = float(m.group("n").replace(",", ""))
        except ValueError:
            continue
        unit = m.group("unit").lower()
        if unit.startswith("word"):
            out.append((n, "words"))
        elif unit.startswith("line"):
            out.append((n, "lines"))
        elif unit.startswith("char"):
            out.append((n, "chars"))
        elif unit.startswith("byte"):
            out.append((n, "bytes"))
        elif unit in ("kb", "kib"):
            out.append((n * 1024, "bytes"))
        else:
            out.append((n * 1024 * 1024, "bytes"))
    return out


def _measure(path: str, unit: str) -> int | None:
    try:
        if unit == "bytes":
            return Path(path).stat().st_size
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if unit == "words":
        return len(text.split())
    if unit == "lines":
        return len(text.splitlines())
    return len(text)


def _size_budget_failures(task: str, found: dict[str, str], stale: dict[str, str]) -> list[str]:
    """Deliverables this run wrote that exceed a budget the task states."""
    budgets = stated_budgets(task)
    if not budgets:
        return []
    out: list[str] = []
    for path, where in found.items():
        if path in stale:
            continue
        for limit, unit in budgets:
            size = _measure(where, unit)
            if size is not None and size > limit * _BUDGET_SLACK:
                out.append(f"{path} has {size} {unit}, budget {int(limit)}")
    return out


def size_budget_gate(over_budget: list[str]):
    """A synthetic failing gate for a deliverable over the stated budget."""
    from core.gates import GateResult

    return GateResult(
        name="deliverable_size",
        command="size budget check",
        passed=False,
        exit_code=1,
        output_tail=(
            "The task stated a size budget and the file(s) exceed it: " + "; ".join(over_budget) + ". "
            "Trim them to the budget, or say plainly in your final reply why they cannot be."
        ),
        scope="turn",
    )


def _describe_missing(missing: list[str], stale: dict[str, str]) -> list[str]:
    return [f"{p} (pre-existing, not written by this run)" if p in stale else p for p in missing]


def checks_row(checks: dict) -> dict:
    """The reflect-row payload the existing readers understand.

    verdict: "flagged" when any check failed, "pass" when checks ran and all
    passed, "unchecked" when nothing applied (no named file, no gate).
    """
    if checks["flags"]:
        verdict, verification = "flagged", "failed"
        reasoning = "; ".join(checks["flags"])
    elif checks["checked"]:
        verdict, verification = "pass", "verified"
        parts = []
        if checks["deliverables_found"]:
            parts.append(f"{len(checks['deliverables_found'])} named file(s) exist")
        if checks["gates_passed"]:
            parts.append(f"{checks['gates_passed']} gate(s) passed")
        reasoning = "; ".join(parts) or "checks passed"
    else:
        verdict, verification = "unchecked", ""
        reasoning = "no named output file or gate to check"
    return {
        "verdict": verdict,
        "reasoning": reasoning,
        "verification": verification,
        "verification_reason": "deterministic checks (no LLM)",
        "missing": "; ".join(checks["flags"]),
        "reflect_mode": "checks",
        "checks": checks,
    }


def missing_deliverable_gate(missing: list[str], stale: dict[str, str] | None = None):
    """A synthetic failing gate, so a missing named file rides the existing
    deterministic retry path (_apply_gate_retry_fallback)."""
    from core.gates import GateResult

    named = ", ".join(_describe_missing(missing, stale or {}))

    return GateResult(
        name="deliverable_exists",
        command="test -s " + " ".join(missing),
        passed=False,
        exit_code=1,
        output_tail=(
            "The task asked for these file(s) and this run wrote none of them (checked the path and "
            "the same file name anywhere in the workspace): " + named + ". Write them, or say "
            "plainly in your final reply why they cannot be written (a pre-existing file may "
            "already be correct: say so)."
        ),
        scope="turn",
    )


def dumps(row: dict) -> str:
    return json.dumps(row)
