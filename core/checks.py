"""Pernix — the check result type turn close and the retry path read.

Worker checks (core/worker_checks.py) report through CheckResult so turn
close and the retry path read one shape. A passing check verifies only what
that check runs.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class CheckResult:
    name: str
    command: str
    passed: bool
    exit_code: int | None = None
    output_tail: str = ""
    error: str = ""  # runner-level problem (timeout, spawn failure)
    fingerprint: str = ""
    scope: str = "session"
    # The gate never actually ran: its command or working directory does not
    # resolve on this host. That is a broken gate, not failing work, and it
    # must not be graded as if the agent's turn had failed a check.
    broken: bool = False
    # Where it ran. Reported because a check that verifies the wrong copy of
    # a project is the one failure mode nothing downstream can detect.
    cwd: str = ""

    @property
    def state(self) -> str:
        """passed | failed | unavailable — three states, never two.

        `unavailable` is a gate that never ran. It is not a failure of the
        work and it is not evidence the check would have passed: whatever it
        was supposed to verify stays unverified.
        """
        if self.passed:
            return "passed"
        return "unavailable" if self.broken else "failed"

    def to_payload(self) -> dict:
        return {
            "kind": "gate",
            "name": self.name,
            "command": self.command,
            "passed": self.passed,
            "state": self.state,
            "exit_code": self.exit_code,
            "output_tail": self.output_tail[-1500:],
            "error": self.error,
            "broken": self.broken,
            "cwd": self.cwd,
        }


def failing(results: list[CheckResult]) -> list[CheckResult]:
    """Gates that RAN and reported a failure.

    Broken gates are excluded on purpose: they never executed, so they are
    evidence about the gate, not about the turn. Including them made a gate
    registered one turn too early force retries and block pass verdicts on
    work it had never looked at.
    """
    return [r for r in results if not r.passed and not r.broken]


def format_retry_guidance(results: list[CheckResult]) -> str:
    """Failure text carried to the retry attempt via turn.reflect_lessons — the
    only channel the next attempt's scout message actually reads."""
    bad = failing(results)
    if not bad:
        return ""
    lines = ["Deterministic checks failed — the retry must make these pass:"]
    for r in bad:
        detail = f"exit {r.exit_code}" if r.exit_code is not None else (r.error or "failed")
        lines.append(f"- `{r.name}` ({detail}): {r.command}")
        if r.output_tail:
            lines.append(f"  {r.output_tail[-400:]}")
    return "\n".join(lines)
