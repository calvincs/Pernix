"""The /turns payload carries the worker check results (2026-12-08).

The Verify card said "No verification ran" on every turn: the turn builder
dropped the `checks` dict the deterministic worker checks store on their
reflect row. Each reflect entry now carries `mode` and a mapped `checks`
object, and the turn says whether checks apply to the session at all.
"""

import json
from datetime import datetime, timezone

from db import models as db
from db.database import connect_sessions

T0 = 1_760_000_000_000


def _msg(sid, role, ms, content=""):
    mid = db.add_message(sid, role, content)
    stamp = datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    with connect_sessions() as conn:
        conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (stamp, mid))


def _checks(**kw):
    base = {
        "deliverables_found": {},
        "deliverables_missing": [],
        "deliverables_stale": {},
        "over_budget": [],
        "gates_failed": [],
        "gates_passed": 0,
        "ungrounded": [],
        "unverified_rows": [],
        "flags": [],
        "checked": False,
    }
    base.update(kw)
    return base


def _row(verdict, checks):
    return json.dumps({"verdict": verdict, "reasoning": "r", "reflect_mode": "checks", "checks": checks})


def _turn(session_type, reflect_bodies):
    sid = db.create_session(title="t", session_type=session_type)
    db.add_state_log(
        sid, turn_id=1, from_state="idle_ready", to_state="finalizing", reason="prompt-arrived", timestamp_ms=T0
    )
    _msg(sid, "user", T0 - 2, "go")
    for i, body in enumerate(reflect_bodies):
        _msg(sid, "reflect", T0 + 1000 * (i + 1), body)
    db.add_state_log(
        sid, turn_id=1, from_state="finalizing", to_state="idle_ready", reason="turn-complete", timestamp_ms=T0 + 60_000
    )
    (turn,) = db.get_turns(sid)["turns"]
    return turn


FLAGGED = _checks(
    deliverables_found={"out/a.md": "/w/out/a.md", "out/b.md": "/w/old/b.md"},
    deliverables_missing=["out/c.md"],
    deliverables_stale={"out/b.md": "/w/old/b.md"},
    over_budget=["out/a.md has 900 words, budget 500"],
    gates_passed=1,
    flags=["missing deliverable: out/c.md", "over stated size budget: out/a.md has 900 words, budget 500"],
    checked=True,
)
PASSED = _checks(deliverables_found={"out/a.md": "/w/out/a.md"}, gates_passed=2, checked=True)
UNCHECKED = _checks()


def test_a_worker_turn_maps_flagged_pass_and_unchecked_rows():
    turn = _turn("worker", [_row("flagged", FLAGGED), _row("pass", PASSED), _row("unchecked", UNCHECKED)])
    assert turn["checks_apply"] is True
    flagged, passed, unchecked = turn["reflect"]
    assert flagged["mode"] == "checks" and flagged["verdict"] == "flagged" and flagged["attempt"] == 1
    assert flagged["checks"] == {
        "checked": True,
        "flags": FLAGGED["flags"],
        "deliverables_found": ["out/a.md", "out/b.md"],
        "deliverables_missing": ["out/c.md"],
        "deliverables_stale": ["out/b.md"],
        "gates_passed": 1,
        "over_budget": ["out/a.md has 900 words, budget 500"],
    }
    assert passed["checks"]["checked"] is True and passed["checks"]["gates_passed"] == 2
    assert passed["checks"]["flags"] == [] and passed["checks"]["deliverables_found"] == ["out/a.md"]
    assert unchecked["checks"] == {
        "checked": False,
        "flags": [],
        "deliverables_found": [],
        "deliverables_missing": [],
        "deliverables_stale": [],
        "gates_passed": 0,
        "over_budget": [],
    }


def test_an_llm_era_row_and_a_malformed_row():
    old = json.dumps({"verdict": "pass", "reasoning": "fine", "diagnostic": "", "what_worked": "x"})
    first, second = _turn("worker", [old, "not json"])["reflect"]
    assert first["checks"] is None and first["mode"] is None and first["verdict"] == "pass"
    assert second == {"attempt": 2, "raw": "not json"}


def test_missing_keys_and_odd_shapes_degrade_and_caps_hold():
    body = json.dumps(
        {
            "verdict": "flagged",
            "reflect_mode": "checks",
            "checks": {
                "flags": ["x" * 1000] * 50,
                "over_budget": [{"path": "a", "size": 9}],
                "gates_passed": "nope",
            },
        }
    )
    (entry,) = _turn("worker", [body])["reflect"]
    c = entry["checks"]
    assert len(c["flags"]) == 20 and all(len(f) == 300 for f in c["flags"])
    assert c["over_budget"] == ["path: a; size: 9"]
    assert c["gates_passed"] == 0 and c["checked"] is False and c["deliverables_missing"] == []


def test_checks_apply_is_false_for_a_main_session():
    turn = _turn("normal", [json.dumps({"verdict": "pass"})])
    assert turn["checks_apply"] is False
