#!/usr/bin/env python3
"""Week-one metrics for the dream overhaul and the turn close. Counts only.

Usage:
    python scripts/dream_reflect_metrics.py                       # last 7 days
    python scripts/dream_reflect_metrics.py --since 2026-12-07T19:00:00
    python scripts/dream_reflect_metrics.py --days 30 --json
    python scripts/dream_reflect_metrics.py --db /path/to/sessions.db

What it reports, for rows inside the window:

  dream judge        hypotheses the structured judge ruled on, and how many of
                     those ended in an applied archive of a memory entry
  dream statuses     how the hypotheses the window touched ended
                     (validated, refuted, expired, promoted, archived, pending)
  evidence keys      evidence sets cited by more than one hypothesis. The
                     ledger exists to keep this at zero
  open questions     open_question hypotheses created (expected 0: the kind
                     is no longer generated)
  reflect grades     post-mortems that carry a grader model or any mode other
                     than turn_close, and reflect transcript rows that are not
                     worker-check rows (expected 0: no model grades turns).
                     token_usage has no purpose column, so a model grade is
                     recognised by the row it leaves, not by its tokens
  turn outcomes      verdict mix of the post-mortems written at turn close
  source stamps      tool results that end in the "describes the past" note,
                     by tool (file_read, bash for shell reads, recall)

Read-only: the database is opened with mode=ro, there is no model call and
nothing is written. It prints numbers and never row text.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# The fixed text of core/source_stamp.py's note line.
STAMP_LIKE = "%Note: this % was written %; it describes the past.%"
_MEMORY_TOOLS = ("recall", "deep_recall")


def _norm(ts: str) -> str:
    """'YYYY-MM-DD HH:MM:SS' in UTC, the one form both timestamp styles in
    the database (ISO with 'T' and offset, SQLite CURRENT_TIMESTAMP) compare
    against once their 'T' is replaced."""
    text = ts.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _since(col: str) -> str:
    return f"substr(replace({col}, 'T', ' '), 1, 19) >= ?"


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _pairs(conn: sqlite3.Connection, sql: str, params: tuple) -> dict[str, int]:
    return {str(r[0] if r[0] is not None else ""): int(r[1]) for r in conn.execute(sql, params)}


def collect(conn: sqlite3.Connection, since: str) -> dict:
    """Every count in the report. `since` is any ISO timestamp."""
    cut = _norm(since)
    have = _tables(conn)
    out: dict = {"since_utc": cut}

    if "dream_hypotheses" in have:
        rows = conn.execute(
            f"SELECT status, validation_json, promoted_ref FROM dream_hypotheses WHERE {_since('updated_at')}",
            (cut,),
        ).fetchall()
        judged = archived = 0
        methods: dict[str, int] = {}
        for status, validation_json, promoted_ref in rows:
            try:
                v = json.loads(validation_json or "{}")
            except (TypeError, ValueError):
                v = {}
            method = str(v.get("method") or "") if isinstance(v, dict) else ""
            if method:
                methods[method] = methods.get(method, 0) + 1
            if method == "structured_judge":
                judged += 1
                if str(promoted_ref or "").startswith("archived:"):
                    archived += 1
        out["dream_judge"] = {"judge_calls": judged, "ended_in_applied_archive": archived}
        out["dream_validation_methods"] = dict(sorted(methods.items()))
        out["dream_statuses"] = _pairs(
            conn,
            f"SELECT status, COUNT(*) FROM dream_hypotheses WHERE {_since('updated_at')} GROUP BY status ORDER BY status",
            (cut,),
        )
        repeated = conn.execute(
            f"""SELECT COUNT(*), COALESCE(SUM(n), 0) FROM (
                    SELECT COUNT(*) AS n FROM dream_hypotheses
                     WHERE COALESCE(evidence_key, '') != '' AND {_since('created_at')}
                     GROUP BY evidence_key HAVING COUNT(*) > 1)""",
            (cut,),
        ).fetchone()
        out["evidence_keys"] = {"repeated_keys": int(repeated[0]), "rows_sharing_a_key": int(repeated[1])}
        out["open_question_rows_created"] = int(
            conn.execute(
                f"SELECT COUNT(*) FROM dream_hypotheses WHERE kind = 'open_question' AND {_since('created_at')}",
                (cut,),
            ).fetchone()[0]
        )

    if "post_mortems" in have:
        out["turn_outcomes"] = _pairs(
            conn,
            f"SELECT verdict, COUNT(*) FROM post_mortems WHERE {_since('created_at')} GROUP BY verdict ORDER BY verdict",
            (cut,),
        )
        out["turn_outcome_sources"] = _pairs(
            conn,
            f"""SELECT COALESCE(outcome_source, ''), COUNT(*) FROM post_mortems
                 WHERE {_since('created_at')} GROUP BY 1 ORDER BY 1""",
            (cut,),
        )
        graded = conn.execute(
            f"""SELECT COUNT(*), COALESCE(SUM(reflect_latency_ms), 0) FROM post_mortems
                 WHERE {_since('created_at')}
                   AND (COALESCE(reflect_model, '') != ''
                        OR COALESCE(json_extract(payload_json, '$.reflect_mode'), 'turn_close') != 'turn_close')""",
            (cut,),
        ).fetchone()
        reflect_rows = 0
        if "messages" in have:
            reflect_rows = int(
                conn.execute(
                    f"""SELECT COUNT(*) FROM messages
                         WHERE role = 'reflect' AND {_since('created_at')}
                           AND (NOT json_valid(content)
                                OR COALESCE(json_extract(content, '$.reflect_mode'), '') != 'checks')""",
                    (cut,),
                ).fetchone()[0]
            )
        out["reflect_grades"] = {
            "post_mortems_from_a_model": int(graded[0]),
            "grader_latency_ms": int(graded[1]),
            "reflect_rows_not_from_worker_checks": reflect_rows,
        }

    if "messages" in have:
        by_tool = _pairs(
            conn,
            f"""SELECT COALESCE(json_extract(metadata, '$.tool'), ''), COUNT(*) FROM messages
                 WHERE role = 'tool' AND {_since('created_at')} AND content LIKE ?
                   AND (metadata IS NULL OR json_valid(metadata))
                 GROUP BY 1 ORDER BY 1""",
            (cut, STAMP_LIKE),
        )
        total_tool_rows = int(
            conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE role = 'tool' AND {_since('created_at')}", (cut,)
            ).fetchone()[0]
        )
        out["source_stamps"] = {
            "total": sum(by_tool.values()),
            "file_read": by_tool.get("file_read", 0),
            "shell_read": by_tool.get("bash", 0),
            "recall": sum(by_tool.get(t, 0) for t in _MEMORY_TOOLS),
            "other": sum(n for t, n in by_tool.items() if t not in ("file_read", "bash", *_MEMORY_TOOLS)),
            "tool_results_in_window": total_tool_rows,
        }
    return out


def format_report(report: dict) -> str:
    lines = [f"Dream and turn-close metrics since {report['since_utc']} UTC (counts only)"]
    for section, value in report.items():
        if section == "since_utc":
            continue
        if isinstance(value, dict):
            body = ", ".join(f"{k}={v}" for k, v in value.items()) or "none"
            lines.append(f"  {section}: {body}")
        else:
            lines.append(f"  {section}: {value}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dream and turn-close metrics (read-only, counts only)")
    parser.add_argument("--days", type=int, default=7, help="Lookback window in days (ignored if --since given)")
    parser.add_argument("--since", type=str, default=None, help="Window start (ISO8601, UTC when no offset)")
    parser.add_argument("--db", type=str, default=None, help="Path to sessions.db (default: the configured one)")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of plaintext")
    args = parser.parse_args(argv)

    db_path = args.db
    if not db_path:
        from config import settings

        db_path = settings.db_path
    since = args.since or (datetime.now(timezone.utc) - timedelta(days=max(args.days, 0))).isoformat()
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    try:
        report = collect(conn, since)
    finally:
        conn.close()
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
