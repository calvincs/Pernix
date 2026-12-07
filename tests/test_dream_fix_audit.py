"""Classifier contract for scripts/dream_fix_audit.py.

REMOVE needs BOTH signals — a named market quantity and point-in-time
evidence. Either alone is a keeper: the VIX-source recommendation conflict
names VIX but records no level, and it is exactly the class dream is for.
"""

from scripts.dream_fix_audit import ORIGIN_REF_RE, classify


def test_market_snapshot_corrections_are_remove():
    assert (
        classify(
            "STALE-INFO CORRECTION (human-approved via adaptive review, dream:ab12cd34ef56): "
            "The market context and specific price points (S&P 500 at 7,259.22 and NASDAQ at "
            "25,326.13 as of May 6) are stale and contradicted by newer operational data."
        )
        == "REMOVE"
    )
    assert classify("Oil prices rallied above $114/barrel, contradicting Brent at $105.") == "REMOVE"
    assert classify("The S&P 500 hit an all-time high while consumer sentiment dropped.") == "REMOVE"


def test_operational_corrections_are_keep():
    # Names a quantity, but the finding is about SOURCES — no snapshot evidence.
    assert (
        classify(
            "CONTRADICTION RESOLVED: The VIX data source recommendation conflicts between "
            "FRED and Yahoo Finance/CBOE across entries."
        )
        == "KEEP"
    )
    assert (
        classify(
            "The daily brief job schedule described in older entries is contradicted by newer "
            "entries listing 'daily-morning-brief' as the active job."
        )
        == "KEEP"
    )
    assert (
        classify(
            "One record mandates using Friday session memory for weekend briefs while another "
            "recommends live web search."
        )
        == "KEEP"
    )


def test_dollar_amount_without_market_quantity_is_keep():
    # Snapshot evidence alone (a price in a cost estimate) is not a market snapshot.
    assert classify("Build cost estimates conflict: $8-25M versus $2M-$5M plus hardware.") == "KEEP"


def test_origin_ref_extraction():
    m = ORIGIN_REF_RE.search("(human-approved via adaptive review, dream:0a1b2c3d4e5f): text")
    assert m and m.group(1) == "0a1b2c3d4e5f"
    assert ORIGIN_REF_RE.search("no ref in this note") is None


def test_djia_alias_is_covered():
    # Found live: a DJIA closing-value note fell to KEEP because the regex
    # knew "Dow" but not "DJIA".
    assert classify("Inconsistent DJIA closing values, with one entry citing 51,561.93 on June 4.") == "REMOVE"


def test_exact_dupes_collect_keeps_oldest(monkeypatch):
    """Grouping contract for scripts/memory_exact_dupes.py: same-file,
    whitespace-normalized identity; oldest copy survives."""
    import core.memory.format as fmt
    from scripts.memory_exact_dupes import collect

    class _Entry:
        def __init__(self, epoch, content, source="distill"):
            self.epoch, self.content, self.source = epoch, content, source

    class _File:
        name = "market.snapshots"

    class _Store:
        def list_files(self):
            return [_File()]

        def read_file(self, name):
            return "nonempty"

    entries = [
        _Entry(100, "Dow at 49,499.27  (-0.31%)"),
        _Entry(101, "Dow at 49,499.27 (-0.31%)"),  # whitespace-only difference
        _Entry(102, "S&P closed at 7,230.12"),
    ]
    monkeypatch.setattr(fmt, "parse_entries_from_markdown", lambda name, md: entries)

    groups = collect(_Store())
    assert len(groups) == 1
    assert groups[0]["keep_epoch"] == 100
    assert groups[0]["delete_epochs"] == [101]


def test_overhaul_cleanup_plan_and_apply(tmp_path):
    """Dry run changes nothing; apply archives open questions, deletes the
    notes of the known-bad origins, and re-queues the other promoted ones."""
    from core.memory.store import MemoryStore
    from db import models as db
    from db.database import connect_sessions
    from scripts.dream_fix_audit import BAD_ORIGINS, apply_overhaul, plan_overhaul

    store = MemoryStore(str(tmp_path / "memories"))
    oq = db.add_dream_hypothesis("open_question", "an old open question row", "[]")
    good = db.add_dream_hypothesis("contradiction", "a promoted finding to re-judge", "[]")
    db.update_dream_hypothesis(good, status="promoted", promoted_ref="correction:demo.a")
    bad = db.add_dream_hypothesis("contradiction", "a promoted finding known to be wrong", "[]")
    db.update_dream_hypothesis(bad, status="promoted", promoted_ref="correction:demo.a")
    with connect_sessions() as conn:
        conn.execute("UPDATE dream_hypotheses SET id = ? WHERE id = ?", (BAD_ORIGINS[0] + "0000", bad))
    store.add_entry(
        f"CONTRADICTION RESOLVED (dream:{good[:12]}): demo note one", file_name="demo.a", source="dream_fix"
    )
    store.add_entry(
        f"CONTRADICTION RESOLVED (dream:{BAD_ORIGINS[0]}): demo note two",
        file_name="demo.a",
        source="dream_fix",
        skip_dedup=True,
    )

    plan = plan_overhaul(store, db)
    assert plan["archive_open_questions"] == [oq]
    assert [n["origin_id"] for n in plan["delete_notes"]] == [BAD_ORIGINS[0]]
    assert plan["requeue"] == [good]
    assert db.count_dream_hypotheses(status="pending", kind="open_question") == 1  # dry run is read-only

    assert apply_overhaul(plan, store, db) == {"archived": 1, "deleted": 1, "requeued": 1}
    assert "demo note two" not in store.read_file("demo.a")
    assert "demo note one" in store.read_file("demo.a")
    rows = {r["id"]: r["status"] for r in db.list_dream_hypotheses(limit=10)}
    assert rows[oq] == "archived" and rows[good] == "pending"
