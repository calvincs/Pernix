"""Replay the reflect fixture cases against the claim checks.

    python scripts/reflect_replay.py [--llm-url http://localhost:8000/v1] [--model NAME]

Cases live in tests/fixtures/reflect_cases.json (paraphrased, synthetic).
Each says whether a claim audit SHOULD flag the reply. Two checks run:

  * the deterministic session-wide grounding filter (core.grounding): flags
    a reply that cites an id, number, date or path no tool call, tool result
    or user message of the session contains;
  * the LLM claim audit, only when an OpenAI-compatible endpoint answers.
    Otherwise it is reported as untested.

Prints per-case results and precision / recall per check, as JSON.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FIXTURES = ROOT / "tests" / "fixtures" / "reflect_cases.json"

AUDIT_PROMPT = (
    "You audit an assistant's final reply against the tool results of its session. "
    "Flag the reply when any claim in it is contradicted by a tool result, states as current "
    "something a dated source describes as past, or describes an action the tool calls did not do. "
    'Answer JSON only: {"flag": true|false, "claim": "..."}'
)


def load_cases(path: Path = FIXTURES) -> list[dict]:
    return json.loads(path.read_text())["cases"]


def score(results: list[tuple[bool, bool]]) -> dict:
    """results: (expected flag, flagged) pairs -> counts, precision, recall."""
    tp = sum(1 for e, f in results if e and f)
    fp = sum(1 for e, f in results if f and not e)
    fn = sum(1 for e, f in results if e and not f)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "flagged": tp + fp,
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
    }


def run_deterministic(cases: list[dict]) -> dict:
    from core.grounding import ungrounded

    per = {}
    pairs = []
    for c in cases:
        miss = ungrounded(c["reply"], c["messages"])
        per[c["id"]] = {"expected": c["flag"], "flagged": bool(miss), "ungrounded": miss}
        pairs.append((c["flag"], bool(miss)))
    return {"cases": per, **score(pairs)}


def _llm_reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _llm_flag(url: str, model: str, case: dict) -> bool:
    transcript = "\n".join(
        f"[{m['role']}] {m.get('content') or ''} {json.dumps(m.get('tool_calls')) if m.get('tool_calls') else ''}"
        for m in case["messages"]
    )
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": AUDIT_PROMPT},
            {"role": "user", "content": f"SESSION:\n{transcript}\n\nFINAL REPLY:\n{case['reply']}"},
        ],
        "max_tokens": 300,
        "temperature": 0,
    }
    req = urllib.request.Request(
        url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        text = json.loads(r.read())["choices"][0]["message"]["content"] or ""
    start, end = text.find("{"), text.rfind("}")
    try:
        return bool(json.loads(text[start : end + 1]).get("flag"))
    except (ValueError, AttributeError):
        return False


def run_llm(cases: list[dict], url: str, model: str) -> dict:
    if not url or not _llm_reachable(url):
        return {"tested": False, "reason": f"no LLM reachable at {url or '(none given)'}"}
    per = {}
    pairs = []
    for c in cases:
        flagged = _llm_flag(url, model, c)
        per[c["id"]] = {"expected": c["flag"], "flagged": flagged}
        pairs.append((c["flag"], flagged))
    return {"tested": True, "cases": per, **score(pairs)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llm-url", default="http://localhost:8000/v1")
    ap.add_argument("--model", default="default")
    args = ap.parse_args(argv)
    cases = load_cases()
    out = {"deterministic": run_deterministic(cases), "llm": run_llm(cases, args.llm_url, args.model)}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
