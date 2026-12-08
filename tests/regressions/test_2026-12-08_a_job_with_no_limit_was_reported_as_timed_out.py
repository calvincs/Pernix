"""2026-12-08: a job with no time limit could be reported as `timeout`.

Exit code 124 is what the `timeout` wrapper returns when it stops a job.
A job with no limit runs without that wrapper, so a 124 there comes from
the job's own command; reporting it as a timeout told the agent the job
hit a limit it never had. Only a job that has a limit can time out.
"""

import pytest

from core.tools.builtin import jobs_tool
from db import models as db


@pytest.mark.parametrize(
    ("deadline_s", "code", "expected"),
    [(0, 124, "failed"), (60, 124, "timeout"), (0, 0, "done"), (60, 1, "failed")],
)
def test_exit_124_is_a_timeout_only_with_a_limit(tmp_path, monkeypatch, deadline_s, code, expected):
    (tmp_path / "exit_code").write_text(f"{code}\n")
    job = {"id": "j1", "state": "running", "log_path": str(tmp_path / "job.log"), "pid": 0, "deadline_s": deadline_s}
    seen = {}

    def update_job(job_id, **kw):
        seen.update(kw)

    monkeypatch.setattr(db, "update_job", update_job)
    monkeypatch.setattr(db, "get_job", lambda job_id: {**job, "state": seen["state"]})
    assert jobs_tool._refresh(job)["state"] == expected
    assert seen["exit_code"] == code
