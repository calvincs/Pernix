"""Deleting a normal session keeps its usage rows (2026-12-05).

token_usage.session_id is ON DELETE SET NULL, so a deleted session's rows
stay with a NULL session id. The daily pruner then deleted every NULL row,
so a session's paid calls vanished from the usage totals a day after the
session was deleted. The pruner now applies only the age rule.

Incognito sessions are unchanged: their purge still removes their rows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from db import models as db


def _usage_rows(where: str = "1=1", params: tuple = ()) -> list[dict]:
    with db.connect_sessions() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM token_usage WHERE {where}", params).fetchall()]


def _age_row(row_id: int, days: int) -> None:
    old = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with db.connect_sessions() as conn:
        conn.execute("UPDATE token_usage SET created_at = ? WHERE id = ?", (old, row_id))


def test_deleted_normal_session_keeps_its_paid_row():
    sid = db.create_session(title="paid work")
    bystander = db.create_session(title="other")
    db.add_token_usage(
        session_id=sid,
        model="paid-model",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
        cost_estimate=0.42,
    )
    db.add_token_usage(session_id=bystander, model="local-model", total_tokens=10)
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    db.delete_session(sid)
    db.prune_orphaned_token_usage(max_age_days=400)

    rows = _usage_rows("model = ?", ("paid-model",))
    assert len(rows) == 1
    assert rows[0]["session_id"] is None
    assert rows[0]["cost_estimate"] == 0.42
    by_model = [r for r in db.token_usage_by_model_since(since) if r["model"] == "paid-model"]
    assert sum(r["total"] for r in by_model) == 150
    assert len(_usage_rows("session_id = ?", (bystander,))) == 1


def test_rows_past_retention_are_pruned_and_live_goal_rows_are_not():
    sid = db.create_session(title="old work")
    goal_id = db.create_goal(sid, "long goal")
    db.add_token_usage(session_id=sid, model="old-model", total_tokens=1)
    db.add_token_usage(session_id=sid, model="goal-model", total_tokens=1, goal_id=goal_id)
    db.add_token_usage(session_id=sid, model="fresh-model", total_tokens=1)
    for r in _usage_rows("model IN ('old-model', 'goal-model')"):
        _age_row(r["id"], days=500)

    removed = db.prune_orphaned_token_usage(max_age_days=400)

    assert removed == 1
    models = {r["model"] for r in _usage_rows("session_id = ?", (sid,))}
    assert models == {"goal-model", "fresh-model"}


def test_incognito_purge_still_removes_its_rows():
    sid = db.create_session(title="private", incognito=True)
    db.add_token_usage(session_id=sid, model="private-model", total_tokens=5)

    db.delete_session(sid)

    assert _usage_rows("model = ?", ("private-model",)) == []


def test_retention_of_zero_keeps_the_ledger_forever(monkeypatch):
    from maintenance import MaintenanceRunner

    monkeypatch.setattr("config.settings.token_usage_retention_days", 0, raising=False)
    sid = db.create_session(title="ancient")
    db.add_token_usage(session_id=sid, model="ancient-model", total_tokens=1)
    _age_row(_usage_rows("model = ?", ("ancient-model",))[0]["id"], days=5000)

    MaintenanceRunner()._duty_prune_hygiene()

    assert len(_usage_rows("model = ?", ("ancient-model",))) == 1
