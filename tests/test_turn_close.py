"""Turn close: the deterministic post-mortem a finished turn writes with no
model call, and the readers that consume it."""

import json

from core.checks import CheckResult
from db import models as db


def _turn():
    sid = db.create_session(title="Turn close")
    uid = db.add_message(sid, "user", "Fix the parser and run the tests")
    meta = json.dumps({"parent_user_msg_id": uid})
    aid = db.add_message(sid, "assistant", "Fixed the parser.", metadata=meta)
    db.add_message(sid, "tool", "tests passed", metadata=meta)
    return sid, uid, aid


def _gate(passed: bool) -> CheckResult:
    return CheckResult(name="unit", command="pytest -q", passed=passed, exit_code=0 if passed else 1)


def test_derive_outcome_from_code_checkable_evidence():
    from core.turn_close import derive_outcome

    assert derive_outcome([_gate(True)]).verdict == "pass"
    assert derive_outcome([_gate(True)]).verification == "verified"
    r = derive_outcome([_gate(False)])
    assert (r.verdict, r.failure_cause, r.confidence) == ("retry", "agent", 1.0)
    r = derive_outcome([], {"flags": ["missing deliverable: out.md"], "deliverables_missing": ["out.md"]})
    assert r.verdict == "retry" and r.failure_kind == "worker_check"
    assert derive_outcome([], None, "budget_exhausted").verdict == "escalate"
    assert derive_outcome([], None, "stuck_loop").verdict == "retry"
    r = derive_outcome([], None, "complete")
    assert r.verdict == "unchecked" and r.verification == "unknown" and r.confidence == 0.0


def test_unchecked_turn_is_neither_a_win_nor_a_loss():
    from core import synthesis
    from core.turn_close import close_turn

    sid, uid, aid = _turn()
    payload_extra = {"bash": {"calls": 2, "failures": 0}}
    close_turn(
        sid, attempt=1, gate_results=[], termination_reason="complete", tool_summary=payload_extra, turn_user_msg_id=uid
    )
    pm = db.list_post_mortems(session_id=sid)[0]
    assert pm["verdict"] == "unchecked"
    pm = {
        **pm,
        "payload_json": json.dumps(
            {**json.loads(pm["payload_json"]), "agent_model": "m", "scout_summary": {"recommended_skills": ["s"]}}
        ),
    }
    attrs = synthesis.attribute(pm)
    assert {a.signal_type for a in attrs} == {"tool"}  # no skill or model credit or blame


def test_check_row_feeds_tool_counters_and_metrics():
    from core import synthesis
    from core.metrics import compute
    from core.turn_close import close_turn

    sid, uid, aid = _turn()
    summary = {"file_edit": {"calls": 2, "failures": 0}, "bash": {"calls": 3, "failures": 3}}
    r = close_turn(
        sid,
        attempt=1,
        gate_results=[_gate(True)],
        termination_reason="complete",
        tool_summary=summary,
        turn_user_msg_id=uid,
    )
    assert r is not None and r.reflect_model == ""
    pm = db.list_post_mortems(session_id=sid)[0]
    assert pm["outcome_source"] == "gate" and pm["verdict"] == "pass"
    assert json.loads(pm["payload_json"])["reflect_mode"] == "turn_close"

    attrs = synthesis.attribute(pm)
    tools = {a.subject: a for a in attrs if a.signal_type == "tool"}
    assert tools["file_edit"].delta_successes == 1
    assert tools["bash"].delta_failures == 1
    synthesis.run()
    assert not [p for p in db.list_unsynthesized_post_mortems(limit=500) if p["id"] == pm["id"]]

    assert compute(days=1).post_mortems_total >= 1


def test_thumbs_and_trust_no_longer_touch_post_mortems():
    import importlib.util

    from api.routers.trust import _snapshot

    assert importlib.util.find_spec("core.feedback") is None
    assert not hasattr(db, "set_post_mortem_user_signal")
    assert not hasattr(db, "list_post_mortems_since")
    assert set(_snapshot()) == {"canaries"}


async def test_post_task_hooks_write_the_turn_close_row(monkeypatch):
    from sessions import hooks
    from sessions.state import AgentSession

    monkeypatch.setattr(hooks, "_schedule_distill", lambda *a, **k: None)
    sid, uid, _ = _turn()
    db.update_session(sid, title="Named")
    obj = AgentSession(session_id=sid)
    obj.current_turn_user_msg_id = uid
    obj.termination_reason = "complete"
    obj.turn.tool_summary = {"file_read": {"calls": 1, "failures": 0}}
    await hooks.run_post_task_hooks(sid, session_obj=obj)
    pms = db.list_post_mortems(session_id=sid)
    assert len(pms) == 1 and pms[0]["outcome_source"] == "gate"
    assert json.loads(pms[0]["payload_json"])["turn_user_msg_id"] == uid
