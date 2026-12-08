"""A background job was killed after two hours even when nobody asked for a limit.

job_start wrapped every command in coreutils `timeout` with a default of two
hours and a ceiling of six, both read from settings. A long render or solver
started as a job, the way the tools tell the model to run long work, died at
the default with its work lost.

Now a job runs to done: with no requested limit there is no `timeout`
wrapper and job_status says "no time limit". A requested limit is honoured
and clamped to JOBS_MAX_TIMEOUT_S (seven days). The limits are module
constants, no longer settings.
"""

from __future__ import annotations

import subprocess

import pytest

from core.tools.builtin import jobs_tool
from db import models as db


@pytest.fixture
def launched(monkeypatch):
    seen: list[str] = []
    real = subprocess.Popen

    class _Probe(real):
        def __init__(self, args, *a, **kw):
            seen.append(args[-1])
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(jobs_tool.subprocess, "Popen", _Probe)
    return seen


def _start(launched, **kw):
    ctx = {"session_id": db.create_session(title="job limit")}
    out = jobs_tool.job_start("true", _context=ctx, **kw)
    assert out.startswith("Job started: "), out
    return out, out.split()[2], ctx


def test_no_requested_limit_means_no_wrapper(launched):
    assert jobs_tool.JOBS_DEFAULT_TIMEOUT_S == 0
    out, job_id, ctx = _start(launched)
    assert not launched[-1].startswith("timeout ")
    assert "no time limit" in out
    assert "no time limit" in jobs_tool.job_status(job_id, _context=ctx)
    assert db.get_job(job_id)["deadline_s"] == 0


def test_a_requested_limit_is_honoured(launched):
    out, job_id, ctx = _start(launched, wall_seconds=90)
    assert launched[-1].startswith("timeout -k 10 90 ")
    assert "time limit 90s" in jobs_tool.job_status(job_id, _context=ctx)


def test_a_requested_limit_is_clamped(launched, monkeypatch):
    assert jobs_tool.JOBS_MAX_TIMEOUT_S == 7 * 86400
    monkeypatch.setattr(jobs_tool, "JOBS_MAX_TIMEOUT_S", 120)
    _start(launched, wall_seconds=10**9)
    assert launched[-1].startswith("timeout -k 10 120 ")


def test_the_status_wait_ceiling_is_a_constant():
    assert jobs_tool.JOBS_STATUS_MAX_WAIT_S == 600
