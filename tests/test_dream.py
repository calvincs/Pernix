"""Dream add-on: pure rules + end-to-end drivers (temp DB, FakeLLMClient)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from core.dream import run_step
from core.dream.hypothesize import evidence_key, generate, is_banned_claim, parse_hypotheses
from core.dream.observe import build_pack, content_hash
from core.dream.validate import parse_judge, validate_one
from core.llm.types import ChatResponse, TokenUsage
from core.memory.store import MemoryStore
from db import models as db
from tests.conftest import FakeLLMClient


def _resp(content: str) -> ChatResponse:
    return ChatResponse(
        content=content,
        tool_calls=None,
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        model="test-model",
        provider="fake",
        finish_reason="stop",
    )


@pytest.fixture
def store(tmp_path):
    return MemoryStore(str(tmp_path / "memories"))


@pytest.fixture
def dream_on(monkeypatch):
    monkeypatch.setattr(config.settings, "dream_enabled", True)
    monkeypatch.setattr(config.settings, "background_model", "test-model")


def _never_cancelled():
    return False


# ---------------------------------------------------------------------------
# Pure layer
# ---------------------------------------------------------------------------


def test_parse_hypotheses_valid_and_fenced():
    payload = [
        {
            "kind": "contradiction",
            "statement": "Entry A and entry B disagree about the port.",
            "evidence": ["M1", "M2"],
            "confidence": 0.7,
        }
    ]
    assert parse_hypotheses(json.dumps(payload))[0]["kind"] == "contradiction"
    fenced = "```json\n" + json.dumps(payload) + "\n```"
    assert len(parse_hypotheses(fenced)) == 1
    # single dict coerced to list
    assert len(parse_hypotheses(json.dumps(payload[0]))) == 1


def test_parse_hypotheses_rejects_bad_shapes():
    assert parse_hypotheses("not json") == []
    assert (
        parse_hypotheses(json.dumps([{"kind": "bogus", "statement": "long enough statement here", "evidence": ["M1"]}]))
        == []
    )
    assert parse_hypotheses(json.dumps([{"kind": "contradiction", "statement": "short", "evidence": ["M1"]}])) == []
    assert (
        parse_hypotheses(
            json.dumps(
                [{"kind": "contradiction", "statement": "a statement without any evidence refs at all", "evidence": []}]
            )
        )
        == []
    )
    # confidence clamped
    h = parse_hypotheses(
        json.dumps(
            [
                {
                    "kind": "memory_stale",
                    "statement": "a perfectly reasonable stale-memory claim here",
                    "evidence": ["M1"],
                    "confidence": 7,
                }
            ]
        )
    )
    assert h[0]["confidence"] == 1.0


def test_banned_claim_filter():
    assert is_banned_claim("The timezone is not configured for this session.")
    assert is_banned_claim("No location is set up in the user profile.")
    assert is_banned_claim("SESSIONS.md shows the API key is missing.")
    assert not is_banned_claim("browse_web fails on JavaScript-heavy pages in the evening.")
    assert not is_banned_claim("Two entries disagree about which port the server uses.")


def test_evidence_key_is_order_free_and_memory_only():
    a = {"type": "memory", "file": "f", "epoch": 1, "hash": "h1"}
    b = {"type": "memory", "file": "f", "epoch": 2, "hash": "h2"}
    pm = {"type": "pm", "id": "p"}
    assert evidence_key([a, b, pm]) == evidence_key([b, a]) == "f@1#h1|f@2#h2"
    assert evidence_key([pm]) is None


def test_content_hash_normalizes_whitespace():
    assert content_hash("a  b\nc") == content_hash("a b c")
    assert content_hash("a b c") != content_hash("a b d")


def test_parse_judge():
    assert parse_judge('{"verdict": "holds", "note": "x"}')["verdict"] == "holds"
    assert parse_judge('```json\n{"verdict": "holds"}\n```')["verdict"] == "holds"
    assert parse_judge("nope") is None


# ---------------------------------------------------------------------------
# Observe + generate (end-to-end with FakeLLMClient)
# ---------------------------------------------------------------------------


def _seed_memory(store):
    store.add_entry(
        "The API server listens on port 8090 in production deployments.", file_name="pernix.config", epoch=1000
    )
    store.add_entry(
        "The API server listens on port 9090 according to the deploy script.",
        file_name="pernix.config",
        epoch=2000,
        skip_dedup=True,
    )


_PORT_CONFLICT_VERDICT = {
    "relation": "incompatible",
    "quote_a": "listens on port 8090",
    "quote_b": "listens on port 9090",
    "loser": "E1",
    "winner": "E2",
    "basis": "newer",
    "note": "8090 vs 9090",
}


def _seed_failed_session() -> str:
    sid = db.create_session(title="failed one")
    db.add_message(sid, "user", "Summarize the weekly report please")
    db.add_message(sid, "assistant", "I could not do that.")
    db.add_post_mortem(
        session_id=sid,
        attempt=1,
        verdict="retry",
        failure_cause="agent",
        confidence=0.9,
        reflect_model="m",
        reflect_latency_ms=5,
        scout_viability="verified",
        execution_mode="inline",
        payload_json=json.dumps({"what_failed": "agent never called the summarize tool"}),
    )
    return sid


async def test_build_pack_labels_and_cursors(store, dream_on):
    _seed_memory(store)
    _seed_failed_session()
    pack = await build_pack(store)
    ids = [i.ref_id for i in pack.items]
    assert "M1" in ids and "M2" in ids
    assert not [i for i in ids if i.startswith("P")], "post-mortems are no longer dream evidence"
    assert pack.seed_cursor and pack.backfill_cursor
    mem_ref = pack.refs_by_id()["M1"].ref
    assert mem_ref["file"] == "pernix.config" and mem_ref["hash"]


async def test_build_pack_excludes_dream_authored(store, dream_on):
    store.add_entry(
        "A dream-authored conclusion that must not be dreamed about again.", file_name="pernix.config", source="dream"
    )
    pack = await build_pack(store)
    assert not [i for i in pack.items if i.kind == "memory"]


async def test_generate_saves_filters_and_advances_cursors(store, dream_on, monkeypatch):
    _seed_memory(store)
    _seed_failed_session()
    good = {
        "kind": "contradiction",
        "statement": "Memory disagrees about the API port: 8090 vs 9090 for the same server.",
        "evidence": ["M1", "M2"],
        "confidence": 0.8,
    }
    banned = {
        "kind": "memory_stale",
        "statement": "The deploy port is not configured anywhere in settings.",
        "evidence": ["M1"],
        "confidence": 0.9,
    }
    ghost_refs = {
        "kind": "memory_stale",
        "statement": "A stale-memory claim citing evidence that was never offered to the model.",
        "evidence": ["M9"],
        "confidence": 0.9,
    }
    fake = FakeLLMClient(responses=[_resp(json.dumps([good, banned, ghost_refs]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    saved = await generate(store, _never_cancelled)
    assert saved == 1
    rows = db.list_dream_hypotheses()
    assert len(rows) == 1 and rows[0]["kind"] == "contradiction"
    evidence = json.loads(rows[0]["evidence_json"])
    assert {e["type"] for e in evidence} == {"memory"}
    assert all(e.get("quote") for e in evidence)
    assert db.get_snooze_state("dream_seed_cursor")

    # Second run with identical output: dedup blocks it.
    saved2 = await generate(store, _never_cancelled)
    assert saved2 == 0
    assert len(db.list_dream_hypotheses()) == 1


def _fake_pack_items():
    from core.dream.observe import EvidenceItem

    return [
        EvidenceItem(
            ref_id="P1",
            kind="pm",
            render="[P1] post-mortem: verdict=retry",
            ref={"id": "pm1", "session_id": "sess1"},
        ),
        EvidenceItem(
            ref_id="M1",
            kind="memory",
            render="[M1] a stored lesson entry",
            ref={"file": "pernix.config", "epoch": 1000, "hash": "abcdefabcdef"},
        ),
    ]


async def test_generate_drops_lesson_ineffective(store, dream_on, monkeypatch):
    """lesson_ineffective was validated by scout replay, which is removed."""
    from core.dream.observe import EvidencePack

    pack = EvidencePack(items=_fake_pack_items())

    async def fake_build_pack(_store):
        return pack

    monkeypatch.setattr("core.dream.observe.build_pack", fake_build_pack)
    lesson = {
        "kind": "lesson_ineffective",
        "statement": "A recorded failure keeps recurring despite the stored lesson about summaries.",
        "evidence": ["P1", "M1"],
        "confidence": 0.6,
    }
    fake = FakeLLMClient(responses=[_resp(json.dumps([lesson]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    assert await generate(store, _never_cancelled) == 0
    assert db.list_dream_hypotheses() == []


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _mem_evidence(store, file_name, epoch):
    from core.memory.format import parse_entries_from_markdown

    entry = next(e for e in parse_entries_from_markdown(file_name, store.read_file(file_name)) if e.epoch == epoch)
    return {
        "type": "memory",
        "file": file_name,
        "epoch": epoch,
        "hash": content_hash(entry.content),
        "quote": entry.content[:100],
    }


async def test_validate_contradiction_holds(store, dream_on, monkeypatch):
    _seed_memory(store)
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    hid = db.add_dream_hypothesis("contradiction", "Port claims conflict between two entries.", json.dumps(ev))
    verdict = {
        "relation": "incompatible",
        "quote_a": "listens on port 8090",
        "quote_b": "listens on   port 9090",  # whitespace-normalized match
        "loser": "E1",
        "winner": "E2",
        "basis": "newer",
        "note": "8090 vs 9090",
    }
    fake = FakeLLMClient(responses=[_resp(json.dumps(verdict))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    outcome, expired = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome == "validated" and expired == 0
    row = db.list_dream_hypotheses()[0]
    assert row["status"] == "validated"
    v = json.loads(row["validation_json"])
    assert v["method"] == "structured_judge"
    assert v["loser"]["epoch"] == 1000 and v["winner"]["epoch"] == 2000
    assert row["confidence"] >= 0.75


async def test_validate_expires_on_moved_evidence(store, dream_on, monkeypatch):
    _seed_memory(store)
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    ev[0]["hash"] = "deadbeef0000"  # entry "rewritten" since observation
    db.add_dream_hypothesis("contradiction", "Port claims conflict between two entries.", json.dumps(ev))
    fake = FakeLLMClient()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    outcome, expired = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome == "expired" and expired == 1
    assert fake.call_count == 0, "expired refs must not spend an LLM call"


async def test_validate_tool_pattern_expires_now_candor_is_retired(store, dream_on):
    """A pending tool_pattern rested on Candor evidence, which is retired: it
    can never be re-checked, so it expires on the first pass."""
    db.add_dream_hypothesis(
        "tool_pattern",
        "browse_web fails at night according to the ledger.",
        json.dumps([{"type": "candor", "pred": "tool_ok", "args": ["browse_web"], "quote": "x"}]),
    )

    out, expired = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert out == "expired" and expired == 1
    row = db.list_dream_hypotheses()[0]
    assert row["status"] == "expired"
    assert json.loads(row["validation_json"])["method"] == "retired_kind"


def test_contradiction_needs_two_memory_refs_at_parse():
    def _c(ev):
        return json.dumps(
            [{"kind": "contradiction", "statement": "Two entries disagree about the same setting.", "evidence": ev}]
        )

    assert parse_hypotheses(_c(["M1", "P1"])) == []
    assert parse_hypotheses(_c(["P1", "P2"])) == []
    assert parse_hypotheses(_c(["M1", "M1"])) == []
    assert len(parse_hypotheses(_c(["M1", "M2"]))) == 1
    assert len(parse_hypotheses(_c(["M1", "M3", "P1"]))) == 1


def test_generation_drops_open_question_at_the_parse_boundary():
    raw = json.dumps(
        [{"kind": "open_question", "statement": "Something unknown that is worth measuring later.", "evidence": ["M1"]}]
    )
    assert parse_hypotheses(raw) == []


def test_generation_drops_tool_pattern_at_the_parse_boundary():
    item = {"kind": "tool_pattern", "statement": "browse_web degrades badly at night lately.", "evidence": ["P1"]}
    assert parse_hypotheses(json.dumps([item])) == []


# ---------------------------------------------------------------------------
# Promotion: memory corrections apply directly; tool/lesson findings are
# report-only (the adaptive layer they used to feed was retired in 3.2)
# ---------------------------------------------------------------------------


def _validated_with_loser(store, kind="contradiction", file_name="demo.ports", winner_memory=True):
    store.add_entry("The demo API listens on port 7001 for all requests.", file_name=file_name, epoch=1000)
    store.add_entry(
        "After the config change the demo API listens on port 7002.", file_name=file_name, epoch=2000, skip_dedup=True
    )
    loser = _mem_evidence(store, file_name, 1000)
    winner = _mem_evidence(store, file_name, 2000)
    hid = db.add_dream_hypothesis(kind, "Two entries disagree about the demo API port.", json.dumps([loser, winner]))
    win_ref = {"file": file_name, "epoch": 2000, "hash": winner["hash"], "memory": True}
    if not winner_memory:
        win_ref = {"type": "pm", "id": "pm1", "session_id": "s1", "memory": False}
    v = {"loser": {k: loser[k] for k in ("file", "epoch", "hash")}, "winner": win_ref}
    db.update_dream_hypothesis(hid, status="validated", validation_json=json.dumps(v))
    return hid


@pytest.fixture
def live_store(store, monkeypatch):
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    monkeypatch.setattr("core.dream.journal.append_sync", lambda text: None)
    return store


async def test_promotion_archives_the_loser(live_store):
    """The loser leaves recall but stays in the file, archived and restorable;
    no note is written when the winner is a memory entry."""
    from core.dream.promote import promote_validated, send_daily_notice
    from core.memory.sweeps import unarchive_entries

    store = live_store
    hid = _validated_with_loser(store)
    assert await promote_validated(limit=5) == 1
    row = {r["id"]: r for r in db.list_dream_hypotheses(status="promoted", limit=10)}[hid]
    assert row["promoted_ref"] == "archived:demo.ports@1000"

    hits = [r.entry.epoch for r in store.search("demo API listens on port", mode="bm25", _track_hits=False)]
    assert 1000 not in hits and 2000 in hits
    raw = store.read_file("demo.ports")
    assert "port 7001" in raw and "<!-- @epoch: 1000 -->\n<!-- @archived: true -->" in raw
    assert raw.count("<!-- @epoch:") == 2, "no corrective note when the winner is a memory entry"

    assert send_daily_notice(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    notes = [n for n in db.list_notifications("log", None, None, 50) if n["category"] == "dream.corrections_applied"]
    assert len(notes) == 1 and "demo.ports@1000" in notes[0]["body"] and "memory_restore.py" in notes[0]["body"]

    assert unarchive_entries(store, "demo.ports", {1000}) == [1000]
    hits = [r.entry.epoch for r in store.search("demo API listens on port", mode="bm25", _track_hits=False)]
    assert 1000 in hits


async def test_promotion_writes_a_note_when_the_winner_is_a_post_mortem(live_store):
    from core.dream.promote import promote_validated

    store = live_store
    _validated_with_loser(store, kind="memory_stale", winner_memory=False)
    assert await promote_validated(limit=5) == 1
    raw = store.read_file("demo.ports")
    assert "archived demo.ports@1000" in raw


async def test_skill_change_winner_writes_the_note_only(live_store):
    """A skill-change notice says something changed, not what is true now:
    the entry stays live and only a naming note is written."""
    from core.dream.promote import promote_validated

    store = live_store
    hid = _validated_with_loser(store, kind="memory_stale")
    row = {r["id"]: r for r in db.list_dream_hypotheses(status="validated", limit=10)}[hid]
    v = json.loads(row["validation_json"])
    v["winner"] = {"type": "skill_change", "id": None, "session_id": None, "memory": False}
    db.update_dream_hypothesis(hid, validation_json=json.dumps(v))
    assert await promote_validated(limit=5) == 0
    row = {r["id"]: r for r in db.list_dream_hypotheses(status="promoted", limit=10)}[hid]
    assert row["promoted_ref"] == "noted:demo.ports@1000"
    raw = store.read_file("demo.ports")
    assert "<!-- @epoch: 1000 -->\n<!-- @archived: true -->" not in raw
    assert "demo.ports@1000 may be outdated" in raw
    hits = [r.entry.epoch for r in store.search("demo API listens on port", mode="bm25", _track_hits=False)]
    assert 1000 in hits


async def test_promotion_never_archives_in_user_files(live_store):
    from core.dream.promote import promote_validated, send_daily_notice

    store = live_store
    hid = _validated_with_loser(store, file_name="user.demo")
    assert await promote_validated(limit=5) == 0
    row = {r["id"]: r for r in db.list_dream_hypotheses(status="promoted", limit=10)}[hid]
    assert row["promoted_ref"] == "reported:user-file"
    assert "<!-- @archived: true -->" not in store.read_file("user.demo")
    assert send_daily_notice(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    notes = [n for n in db.list_notifications("log", None, None, 50) if n["category"] == "dream.corrections_applied"]
    assert "user.demo@1000" in notes[0]["body"]


async def test_promotion_skips_a_rewritten_loser(live_store):
    from core.dream.promote import promote_validated

    store = live_store
    hid = _validated_with_loser(store)
    store.update_entry("demo.ports", 1000, "The demo API listens on port 7003 since the latest change.")
    assert await promote_validated(limit=5) == 0
    row = {r["id"]: r for r in db.list_dream_hypotheses(status="promoted", limit=10)}[hid]
    assert row["promoted_ref"] == "reported:evidence-moved"
    assert "<!-- @archived: true -->" not in store.read_file("demo.ports")


async def test_validated_row_without_loser_is_reported(live_store):
    from core.dream.promote import promote_validated

    hid = db.add_dream_hypothesis("memory_stale", "entry about API v1 is outdated", "[]")
    db.update_dream_hypothesis(hid, status="validated")
    assert await promote_validated(limit=10) == 0
    row = db.list_dream_hypotheses(limit=5)[0]
    assert row["status"] == "promoted" and row["promoted_ref"] == "reported:no-effector"


async def test_retired_kind_findings_are_report_only(live_store, monkeypatch):
    from core.dream.promote import promote_validated

    fake = FakeLLMClient()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    ev = json.dumps([{"type": "memory", "file": "pernix.config", "epoch": 1}])
    h_tool = db.add_dream_hypothesis("tool_pattern", "http_get fails on js-heavy sites", ev)
    h_lesson = db.add_dream_hypothesis("lesson_ineffective", "lesson X never changes outcomes", ev)
    for hid in (h_tool, h_lesson):
        db.update_dream_hypothesis(hid, status="validated")

    assert await promote_validated(limit=10) == 0
    rows = {r["id"]: r for r in db.list_dream_hypotheses(status="promoted", limit=10)}
    assert rows[h_tool]["promoted_ref"] == "reported:report-only"
    assert rows[h_lesson]["promoted_ref"] == "reported:report-only"
    assert fake.call_count == 0
    assert db.list_dream_hypotheses(status="validated", limit=10) == []


async def test_pending_lesson_ineffective_expires_without_llm(store, dream_on, monkeypatch):
    fake = FakeLLMClient()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    db.add_dream_hypothesis(
        "lesson_ineffective",
        "The retry lesson does not change planning at all.",
        json.dumps([{"type": "pm", "id": "x", "session_id": "y"}]),
    )
    outcome, expired = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome == "expired" and expired == 1
    assert fake.call_count == 0


# ---------------------------------------------------------------------------
# Driver round-robin + flag off
# ---------------------------------------------------------------------------


async def test_run_step_disabled_is_inert(store):
    result = await run_step(_never_cancelled)
    assert result == {
        "dream_hypotheses": 0,
        "dream_validated": 0,
        "dream_refuted": 0,
        "dream_expired": 0,
    }
    assert db.get_snooze_state("dream_last_action") is None


async def test_run_step_alternates_validate_and_generate(store, dream_on, monkeypatch):
    _seed_memory(store)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    db.add_dream_hypothesis("contradiction", "Port claims conflict between two entries.", json.dumps(ev))
    fake = FakeLLMClient(responses=[_resp('{"verdict": "does_not_hold", "note": "same port really"}'), _resp("[]")])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    r1 = await run_step(_never_cancelled)  # last_action empty -> validate wins
    assert r1["dream_refuted"] == 1
    assert db.get_snooze_state("dream_last_action") == "validate"

    r2 = await run_step(_never_cancelled)  # round-robin -> generate
    assert db.get_snooze_state("dream_last_action") == "generate"
    assert r2["dream_validated"] == 0 and r2["dream_refuted"] == 0


async def test_open_questions_cannot_starve_the_validation_window(store, dream_on, monkeypatch):
    """Regression: the kind exclusion must window inside the query.

    open_question rows are never validated and never expire. When the
    exclusion ran as a comprehension over an already-LIMITed result, enough
    of them filled the window and the validator saw an empty queue — so it
    generated forever while real candidates sat unreachable behind them.
    """
    _seed_memory(store)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)

    # One real candidate, buried behind a window's worth of open questions.
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    db.add_dream_hypothesis("contradiction", "Port claims conflict between two entries.", json.dumps(ev))
    for i in range(250):
        db.add_dream_hypothesis("open_question", f"What is unmeasured about subsystem {i}?", "[]")

    # The query must reach past every open_question to the real candidate.
    window = db.list_dream_hypotheses(status="pending", limit=200, oldest_first=True, exclude_kinds=("open_question",))
    assert [r["kind"] for r in window] == ["contradiction"]

    fake = FakeLLMClient(responses=[_resp(json.dumps(_PORT_CONFLICT_VERDICT))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    result = await run_step(_never_cancelled)
    assert result["dream_validated"] == 1
    assert db.get_snooze_state("dream_last_action") == "validate"


def test_archive_stale_open_questions_is_scoped_and_terminal(store):
    """The TTL sweep retires only aged, pending rows of the named kind."""
    from db.database import connect_sessions

    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    fresh_oq = db.add_dream_hypothesis("open_question", "Recently raised open question.", "[]")
    aged_oq = db.add_dream_hypothesis("open_question", "Long-stale open question.", "[]")
    aged_other = db.add_dream_hypothesis("contradiction", "An aged contradiction row.", "[]")
    with connect_sessions() as conn:
        conn.execute("UPDATE dream_hypotheses SET created_at = ? WHERE id IN (?, ?)", (old, aged_oq, aged_other))

    assert db.archive_stale_dream_hypotheses("open_question", 14) == 1

    by_id = {r["id"]: r for r in db.list_dream_hypotheses(limit=50)}
    assert by_id[aged_oq]["status"] == "archived"  # aged + right kind
    assert by_id[fresh_oq]["status"] == "pending"  # inside the TTL
    assert by_id[aged_other]["status"] == "pending"  # has a validation path
    # Archived rows leave the validator's queue for good.
    assert db.count_dream_hypotheses(status="pending", kind="open_question") == 1


async def test_run_step_backpressure_pauses_generation(store, dream_on, monkeypatch):
    _seed_memory(store)
    monkeypatch.setattr("core.memory.store.get_memory_store", lambda: store)
    monkeypatch.setattr(config.settings, "dream_max_pending", 1)
    # Three stale-evidence rows: instant expiries, no LLM involved.
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    for i in range(3):
        bad = [dict(e) for e in ev]
        bad[0]["hash"] = f"deadbeef{i:04d}"
        db.add_dream_hypothesis(
            "contradiction", f"Conflicting port claims variant number {i} between entries.", json.dumps(bad)
        )
    db.set_snooze_state("dream_last_action", "validate")  # round-robin alone would generate next

    fake = FakeLLMClient()
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    result = await run_step(_never_cancelled)
    # Above the cap the step validates regardless of round-robin, and the
    # expiry pass drains all three in one cycle; generation stays paused.
    assert result["dream_expired"] == 3
    assert result["dream_hypotheses"] == 0
    assert fake.call_count == 0


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Journal
# ---------------------------------------------------------------------------


async def test_journal_creates_day_session_and_notices(store, dream_on):
    from core.dream import journal

    await journal.append("◐ line one")
    await journal.append("💭 line two")
    sessions = [s for s in db.list_sessions(limit=20) if s.get("session_type") == "snooze"]
    assert len(sessions) == 1, "one day-keyed journal session"
    sid = sessions[0]["id"]
    msgs = db.get_messages(sid)
    assert [m["role"] for m in msgs] == ["notice", "notice"]
    assert "line two" in msgs[-1]["content"]
    # Appends bump recency: without it the journal reads as dead in the
    # session list (and misleads liveness checks) while actively written.
    assert sessions[0]["updated_at"] > sessions[0]["created_at"]
    # Reused on subsequent appends, not re-created.
    await journal.append("third")
    assert len([s for s in db.list_sessions(limit=20) if s.get("session_type") == "snooze"]) == 1


async def test_journal_inert_when_dream_disabled(store):
    from core.dream import journal

    await journal.append("should not exist")
    assert not [s for s in db.list_sessions(limit=20) if s.get("session_type") == "snooze"]


async def test_journal_invisible_to_fts_and_distill(store, dream_on):
    from core.dream import journal

    await journal.append("a unique zanzibar journal narration line for search")
    assert db.search_messages_fts("zanzibar") == [], "journal must never enter cross-session search"
    assert db.get_unreviewed_sessions(min_age_minutes=0) == [], "journal must never be a distill candidate"


async def test_journal_prune_keeps_window_and_today(store, dream_on, monkeypatch):
    from core.dream import journal

    monkeypatch.setattr(config.settings, "dream_journal_retention_days", 2)
    await journal.append("today's line")
    old_sid = db.create_session(title="Dream journal — 2020-01-01", session_type="snooze")
    with db.connect_sessions() as conn:
        conn.execute("UPDATE sessions SET updated_at = '2020-01-02T00:00:00' WHERE id = ?", (old_sid,))
    deleted = journal.prune_old_journals_sync()
    assert deleted == 1
    remaining = [s for s in db.list_sessions(limit=50) if s.get("session_type") == "snooze"]
    assert len(remaining) == 1 and "2020" not in remaining[0]["title"]


def test_journal_listener_filters_routine_noise():
    from core.dream.journal import event_line

    # Routine ladder lines and healthy cycle completions stay out. The dream
    # step marker is written directly by the snooze cycle now (ordering),
    # so the listener must NOT also map it — that would double the line.
    assert event_line({"type": "snooze.start", "activity": "cycle"}) is None
    assert event_line({"type": "snooze.activity", "activity": "dedup", "detail": "x"}) is None
    assert event_line({"type": "snooze.activity", "activity": "dream", "detail": "Dreaming: x"}) is None
    assert event_line({"type": "snooze.done", "duration_ms": 1000, "outcome": "ran"}) is None
    # Anomalous outcomes are recorded.
    assert "yielded" in event_line({"type": "snooze.done", "duration_ms": 9000, "outcome": "yielded"})
    assert "backstop" in event_line({"type": "snooze.done", "duration_ms": 9000, "outcome": "backstop"})


async def test_chat_rejected_in_dream_journal_session():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from api.routers import chat as chat_router

    sid = db.create_session(title="Dream journal — 2026-07-31", session_type="snooze")
    app = FastAPI()
    app.include_router(chat_router.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/api/chat", json={"session_id": sid, "message": "hello?"})
        assert r.status_code == 400
        assert "read-only" in r.json()["detail"]
        r2 = await client.post("/api/chat/inject", json={"session_id": sid, "message": "context"})
        assert r2.status_code == 400


# ---------------------------------------------------------------------------
# Time-series rule (2026-08-19)
# ---------------------------------------------------------------------------


def test_prompts_carry_the_time_series_rule():
    """Dated snapshots of time-varying facts are records, not claims.

    Without this rule, every remembered market brief validated as
    contradiction/memory_stale — "S&P was X on May 6" vs "S&P was Y on May 31"
    — and 9 of the 18 findings validated on 2026-08-19 were this class, each
    one flowing through auto-approval into a weight-high corrective note in a
    memory file. The judge's old memory_stale rule ("newer evidence contradicts
    the entry") GUARANTEED a price series validates as stale.

    Pinned at both ends because generation adherence is best-effort on the
    background model; the judge is the enforcement point. This test is the
    contract that a future prompt edit cannot silently drop the rule.
    """
    from core.dream.hypothesize import DREAM_PROMPT
    from core.dream.validate import EVIDENCE_JUDGE_PROMPT

    for prompt in (DREAM_PROMPT, EVIDENCE_JUDGE_PROMPT):
        assert "time-varying" in prompt
        assert "supersede" in prompt  # supersedes / superseded
    assert "NEVER a contradiction" in DREAM_PROMPT
    # The judge must be told to refute BOTH noisy kinds, durability being the test.
    assert "refute those" in EVIDENCE_JUDGE_PROMPT
    assert "DURABLE" in EVIDENCE_JUDGE_PROMPT


async def test_validate_refutes_when_judge_does_not_hold(store, dream_on, monkeypatch):
    """does_not_hold → refuted, method recorded, and the row stays dead.

    The refute path had no direct test; it matters more now that it is the
    time-series enforcement point.
    """
    _seed_memory(store)
    ev = [_mem_evidence(store, "pernix.config", 1000), _mem_evidence(store, "pernix.config", 2000)]
    db.add_dream_hypothesis(
        "memory_stale",
        "The S&P level recorded on May 6 is stale relative to the May 31 close.",
        json.dumps(ev),
    )
    fake = FakeLLMClient(responses=[_resp('{"verdict": "does_not_hold", "note": "dated snapshots; newer supersedes"}')])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    outcome, expired = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome == "refuted" and expired == 0
    row = db.list_dream_hypotheses()[0]
    assert row["status"] == "refuted"
    assert json.loads(row["validation_json"])["method"] == "structured_judge"


# ---------------------------------------------------------------------------
# Promotion-side queue health (2026-08-19)
# ---------------------------------------------------------------------------


def test_promotion_health_alarms_on_stalled_validated_queue():
    """The pending-queue check cannot see this stall: on 2026-08-19 the
    validator was healthy while 55 VALIDATED rows sat parked for days behind
    the proposal cap and the 10/day veto-window drain, logging one INFO line
    per cycle and alarming nowhere."""
    from core.dream import _STALL_DAYS, _check_promotion_health
    from db.database import connect_sessions

    hid = db.add_dream_hypothesis("contradiction", "Old finding parked beyond the stall line.", "[]")
    db.update_dream_hypothesis(hid, status="validated")
    # Backdate created_at past the threshold (the update stamps updated_at
    # only). Timezone-aware ISO like production stamps — sqlite's
    # datetime('now') would write a naive string the age math cannot subtract.
    from datetime import datetime, timedelta, timezone

    backdated = (datetime.now(timezone.utc) - timedelta(days=_STALL_DAYS + 1)).isoformat()
    with connect_sessions() as conn:
        conn.execute("UPDATE dream_hypotheses SET created_at = ? WHERE id = ?", (backdated, hid))
    _check_promotion_health()
    # v42: dream.promotion_stalled is a log-tier category, so it lives in the activity log, not the bell.
    titles = [n.get("title", "") for n in db.list_notifications("log")]
    assert any("not reaching promotion" in t for t in titles)


def test_promotion_health_quiet_on_fresh_validated_rows():
    hid = db.add_dream_hypothesis("contradiction", "Fresh finding, still inside the window.", "[]")
    db.update_dream_hypothesis(hid, status="validated")
    from core.dream import _check_promotion_health

    _check_promotion_health()
    titles = [n.get("title", "") for n in db.list_notifications("log")]
    assert not any("not reaching promotion" in t for t in titles)


# ---------------------------------------------------------------------------
# Structured judge (fixture cases)
# ---------------------------------------------------------------------------

_CASES = json.loads((Path(__file__).parent / "fixtures" / "dream_cases.json").read_text())


@pytest.mark.parametrize("case", _CASES["judge_cases"], ids=lambda c: c["name"])
async def test_structured_judge_cases(store, dream_on, monkeypatch, case):
    for i, text in enumerate(case["entries"]):
        store.add_entry(text, file_name="demo.cases", epoch=1000 * (i + 1), skip_dedup=True)
    ev = [_mem_evidence(store, "demo.cases", 1000 * (i + 1)) for i in range(len(case["entries"]))]
    db.add_dream_hypothesis(case["kind"], case["statement"], json.dumps(ev))
    fake = FakeLLMClient(responses=[_resp(json.dumps(case["judge"]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    outcome, _ = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome == case["expect"]


def test_structured_verdict_mechanical_checks():
    from core.dream.validate import check_structured_verdict

    items = {
        "E1": {"text": "The cache expires after ten minutes.", "memory": True},
        "E2": {"text": "The cache now expires after one hour.", "memory": True},
        "E3": {"text": "post-mortem: cache expiry caused stale reads", "memory": False},
    }
    good = {
        "relation": "incompatible",
        "quote_a": "expires after ten minutes",
        "quote_b": "expires after one hour",
        "loser": "E1",
        "winner": "E2",
        "basis": "newer",
    }
    assert check_structured_verdict(good, items)[0]
    assert not check_structured_verdict({**good, "loser": "E2"}, items)[0]  # same item
    assert not check_structured_verdict({**good, "winner": "E9"}, items)[0]  # not cited
    assert not check_structured_verdict({**good, "loser": "E3", "winner": "E1"}, items)[0]  # loser not memory
    assert not check_structured_verdict({**good, "basis": "vibes"}, items)[0]
    assert not check_structured_verdict({**good, "quote_b": "expires after two hours"}, items)[0]
    assert not check_structured_verdict({**good, "relation": "different_scope"}, items)[0]
    assert not check_structured_verdict({"verdict": "holds"}, items)[0]
    # a post-mortem can be the winner (memory_stale)
    pm_win = {**good, "winner": "E3", "quote_b": "cache expiry caused stale reads"}
    assert check_structured_verdict(pm_win, items)[0]


def test_daily_notice_carries_the_metrics_line():
    from core.dream import _count_today, _day_metrics, _today
    from core.dream.promote import _record_applied, send_daily_notice

    _count_today({"dream_validated": 1, "dream_refuted": 2, "dream_promoted": 1})
    _record_applied(
        [{"id": "abcdef123456", "kind": "contradiction", "action": "archived", "target": "demo.x@5", "statement": "s"}]
    )
    day = _today()
    assert _day_metrics(day) == {"validated": 1, "refuted": 2, "archived": 1}
    assert send_daily_notice(day, _day_metrics(day))
    body = [n for n in db.list_notifications("log", None, None, 50) if n["category"] == "dream.corrections_applied"][0][
        "body"
    ]
    assert "1 validated, 2 refuted, 1 archived" in body


def test_probe_and_report_modules_are_gone():
    import importlib.util

    assert importlib.util.find_spec("core.dream.probe") is None
    assert importlib.util.find_spec("core.dream.report") is None
    assert not hasattr(config.settings, "dream_rlm_probe")
    assert not hasattr(config.settings, "dream_report_interval_days")


def _ledger_pack(store):
    from core.dream.observe import EvidenceItem, EvidencePack

    case = _CASES["ledger_cases"]
    items = []
    for i, text in enumerate(case["entries"], 1):
        store.add_entry(text, file_name=case["file"], epoch=100 * i, skip_dedup=True)
        items.append(
            EvidenceItem(
                ref_id=f"M{i}",
                kind="memory",
                render=f"[M{i}] {text}",
                ref={"file": case["file"], "epoch": 100 * i, "hash": content_hash(text)},
            )
        )
    return EvidencePack(items=items)


async def test_evidence_ledger_keeps_distinct_sets_and_drops_repeats(store, dream_on, monkeypatch):
    """Two contradictions in one file are both kept (the old kind+file dedup
    collapsed them); the same evidence set again is dropped at generation,
    so it never reaches the judge."""
    case = _CASES["ledger_cases"]
    pack = _ledger_pack(store)

    async def fake_build_pack(_store):
        return pack

    monkeypatch.setattr("core.dream.observe.build_pack", fake_build_pack)
    fake = FakeLLMClient(
        responses=[_resp(json.dumps([case["first"], case["second"]])), _resp(json.dumps([case["repeat"]]))]
    )
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)

    assert await generate(store, _never_cancelled) == 2
    assert await generate(store, _never_cancelled) == 0
    rows = db.list_dream_hypotheses()
    assert len(rows) == 2 and all(r["evidence_key"] for r in rows)

    # A refuted row still blocks its evidence set.
    for r in rows:
        db.update_dream_hypothesis(r["id"], status="refuted")
    fake2 = FakeLLMClient(responses=[_resp(json.dumps([case["repeat"]]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake2)
    assert await generate(store, _never_cancelled) == 0
    calls_before = fake2.call_count
    outcome, _ = await validate_one(store, db.list_dream_hypotheses(status="pending"), _never_cancelled)
    assert outcome is None and fake2.call_count == calls_before  # nothing reached the judge


def test_evidence_keys_backfill_for_old_rows():
    from core.dream.hypothesize import evidence_key_from_json

    ev = [{"type": "memory", "file": "f", "epoch": 1, "hash": "h"}]
    hid = db.add_dream_hypothesis("contradiction", "an old row without a key", json.dumps(ev))
    assert db.backfill_dream_evidence_keys(evidence_key_from_json) == 1
    assert db.dream_evidence_key_exists("f@1#h")
    assert db.list_dream_hypotheses()[0]["id"] == hid


# ---------------------------------------------------------------------------
# Observe: seeds + recall neighbours
# ---------------------------------------------------------------------------


def _mem_files(pack):
    return {(i.ref["file"], i.ref["epoch"]) for i in pack.items if i.kind == "memory"}


async def test_observe_reaches_entries_past_the_twelfth_and_across_files(store, dream_on):
    """The old pack showed the first 12 entries of one file. Backfill now
    walks every entry, and each seed brings neighbours from other files."""
    for i in range(1, 21):
        store.add_entry(f"Filler note number {i} about gardening chores and tools.", file_name="demo.big", epoch=i)
    store.add_entry("The nightly sync job uploads the archive at three.", file_name="demo.other", epoch=500)
    seen: set = set()
    for _ in range(15):
        pack = await build_pack(store)
        seen |= _mem_files(pack)
        pack.advance_cursors()
        if pack.backfill_done:
            break
    assert ("demo.big", 1) in seen and ("demo.big", 20) in seen
    assert db.get_snooze_state("dream_backfill_done") == "1"

    # A new entry becomes a seed and pulls its neighbour from another file.
    store.add_entry("The nightly sync job uploads the archive at four now.", file_name="demo.big", epoch=900)
    pack = await build_pack(store)
    assert ("demo.big", 900) in _mem_files(pack)
    assert ("demo.other", 500) in _mem_files(pack)


async def test_unchanged_corpus_after_backfill_makes_no_llm_call(store, dream_on, monkeypatch):
    for i in range(1, 4):
        store.add_entry(f"Short fact {i} about the demo service configuration.", file_name="demo.small", epoch=i)
    fake = FakeLLMClient(responses=[_resp("[]")] * 10)
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    for _ in range(5):
        await generate(store, _never_cancelled)
        if db.get_snooze_state("dream_backfill_done"):
            break
    assert db.get_snooze_state("dream_backfill_done") == "1"
    calls = fake.call_count
    assert await generate(store, _never_cancelled) == 0
    assert fake.call_count == calls


@pytest.mark.parametrize("case", _CASES["parse_cases"], ids=lambda c: c["name"])
def test_parse_cases(case):
    assert bool(parse_hypotheses(json.dumps([case["item"]]))) == case["kept"]


async def test_paraphrase_over_overlapping_entries_is_dropped(store, dream_on, monkeypatch):
    """A refuted conflict restated over an overlapping entry set (Jaccard >= 0.5
    on file+epoch) is dropped with no LLM call; a disjoint conflict is kept."""
    case = _CASES["ledger_cases"]
    pack = _ledger_pack(store)

    async def fake_build_pack(_store):
        return pack

    monkeypatch.setattr("core.dream.observe.build_pack", fake_build_pack)
    first = FakeLLMClient(responses=[_resp(json.dumps([case["first"]]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: first)
    assert await generate(store, _never_cancelled) == 1
    db.update_dream_hypothesis(db.list_dream_hypotheses()[0]["id"], status="refuted")

    paraphrase = {**case["repeat"], "evidence": ["M1", "M2", "M3"]}
    fake = FakeLLMClient(responses=[_resp(json.dumps([paraphrase, case["second"]]))])
    monkeypatch.setattr("core.llm.client.get_llm_client", lambda: fake)
    assert await generate(store, _never_cancelled) == 1
    pending = db.list_dream_hypotheses(status="pending")
    assert [r["statement"] for r in pending] == [case["second"]["statement"]]


def test_overlap_rule_is_jaccard_on_file_and_epoch():
    from core.dream.hypothesize import _entry_pairs, overlaps_settled

    settled = [_entry_pairs("f@1#a|f@2#b")]
    assert overlaps_settled("f@1#x|f@2#y", settled)  # same entries, new hashes
    assert overlaps_settled("f@1#a|f@2#b|f@3#c", settled)  # 2/3
    assert not overlaps_settled("f@1#a|f@3#c|f@4#d", settled)  # 1/4
    assert not overlaps_settled("f@3#c|f@4#d", settled)
