"""Regression tests for the 2026-09-04 trust-loop hardening, W4: the grader
hold-out, including the assertion that running it leaves post_mortems and
the memory corpus untouched.

The rest of W4 (the drift z-test, receipts, unfounded-proposal holds) went
with the adaptive layer in 3.2, and its tests with it.
"""

import json
from pathlib import Path

import pytest

from db import models as db

# ---------------------------------------------------------------------------
# Grader hold-out
# ---------------------------------------------------------------------------


def _write_fixture(directory, case_id, verdict, cause):
    (Path(directory) / f"{case_id}.json").write_text(
        json.dumps(
            {
                "id": case_id,
                "user_request": case_id,
                "transcript_excerpt": "[ASSISTANT]\nx",
                "final_response": "x",
                "expected_verdict": verdict,
                "expected_failure_cause": cause,
                "note": "fixture",
            }
        ),
        encoding="utf-8",
    )
