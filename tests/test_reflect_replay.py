"""The reflect replay: fixture cases F1-F7 and the deterministic
session-wide grounding filter they measure."""

from core.grounding import reply_tokens, ungrounded
from scripts.reflect_replay import load_cases, run_deterministic, run_llm, score


def test_fixture_cases_cover_f1_to_f7():
    cases = {c["id"]: c for c in load_cases()}
    assert sorted(cases) == [f"F{i}" for i in range(1, 8)]
    assert {k for k, c in cases.items() if c["flag"]} == {"F1", "F2", "F4"}


def test_grounding_filter_on_the_cases():
    out = run_deterministic(load_cases())
    # F3 (id from an earlier turn), F5, F6 (args only) and F7 stay unflagged.
    for cid in ("F3", "F5", "F6", "F7"):
        assert out["cases"][cid]["flagged"] is False, cid
    # The prose failures carry no token to miss: the filter cannot see them.
    assert out["tp"] == 0 and out["fn"] == 3 and out["precision"] is None


def test_grounding_filter_flags_an_invented_token():
    msgs = [{"role": "tool", "content": "count\n1532\n"}]
    assert ungrounded("The table has 1532 rows.", msgs) == []
    assert ungrounded("The table has 1544 rows, see run 0a1b2c3d4e5f.", msgs) == ["0a1b2c3d4e5f", "1544"]
    assert "2026-11-28" in reply_tokens("created on 2026-11-28") and "2026" not in reply_tokens("on 2026-11-28")


def test_llm_variant_reports_untested_without_an_endpoint():
    assert run_llm(load_cases(), "", "m") == {"tested": False, "reason": "no LLM reachable at (none given)"}
    assert score([(True, True), (False, True), (True, False)])["precision"] == 0.5
