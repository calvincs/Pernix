"""Offline recall-ranking eval: labelled query -> expected-entry pairs.

Builds a throwaway memory store (a copy of --memory-dir, plus the entries
in --corpus), embeds it through an Ollama /api/embed endpoint, then runs
each labelled query through the ranking variants and reports MRR@10,
recall@1/3/5 and the score the right answer got. Nothing is written
outside a temp dir; the source memory dir is only read.

    python -m scripts.recall_eval \
        --corpus tests/fixtures/recall_eval/corpus.jsonl \
        --cases tests/fixtures/recall_eval/cases.json \
        --embed-url http://<ollama-host>:11434 --embed-model nomic-embed-text-v2-moe:latest

Without --embed-url only the lexical channel is measured. A case matches
when the content of a result contains any of its "expect" substrings
(case-insensitive), so paraphrased duplicates all count.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

Variant = Callable[..., list]  # (conn, query, limit) -> list[SearchResult]


def _embed(url: str, model: str, texts: list[str]) -> list[list[float]]:
    import httpx

    out: list[list[float]] = []
    for i in range(0, len(texts), 16):
        resp = httpx.post(
            f"{url.rstrip('/')}/api/embed", json={"model": model, "input": texts[i : i + 16]}, timeout=120
        )
        resp.raise_for_status()
        out.extend(resp.json()["embeddings"])
    return out


def build_store(memory_dir: str | None, corpus: str | None, workdir: Path):
    import config
    from config import settings
    from core.memory.store import MemoryStore
    from db.database import init_db

    mem = workdir / "memories"
    if memory_dir:
        shutil.copytree(memory_dir, mem)
    else:
        mem.mkdir(parents=True)
    # Every path the store touches points into the temp dir.
    config.SETTINGS_PATH = workdir / "settings.json"
    settings.memory_dir = str(mem)
    settings.db_path = str(workdir / "sessions.db")
    settings.workspace_dir = str(workdir / "workspace")
    init_db()
    store = MemoryStore(str(mem))
    if corpus:
        for line in Path(corpus).read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                store.add_entry(
                    row["content"], file_name=row.get("file"), entry_type=row.get("type", "note"), skip_dedup=True
                )
    return store


def embed_store(store, url: str, model: str) -> int:
    done = 0
    while True:
        pending = store.pending_embeddings(limit=256)
        if not pending:
            return done
        vecs = _embed(url, model, [p["text"] for p in pending])
        done += store.store_embeddings(
            [(p["file_name"], p["epoch"], p["content_hash"], v) for p, v in zip(pending, vecs)]
        )


def _hit_rank(results, expect: list[str]) -> int:
    needles = [e.lower() for e in expect]
    for i, r in enumerate(results):
        text = (r.entry.content or "").lower()
        if any(n in text for n in needles):
            return i + 1
    return 0


def evaluate(
    store, cases: list[dict], variants: dict[str, Variant], qvec_for: Callable[[str], list | None], k: int = 10
):
    """Run every case through every variant. Returns {variant: summary}."""
    from core.llm import embeddings as emb

    summary: dict[str, dict] = {}
    conn = store._connect()
    try:
        for name, fn in variants.items():
            rows = []
            for c in cases:
                vec = qvec_for(c["q"])
                orig = emb.embed_query_sync
                emb.embed_query_sync = lambda _q, _v=vec: _v
                try:
                    results = fn(conn, c["q"], k)
                finally:
                    emb.embed_query_sync = orig
                rank = _hit_rank(results, c["expect"])
                score = results[rank - 1].score if rank else 0.0
                rows.append({"q": c["q"], "kind": c.get("kind", ""), "rank": rank, "score": score})
            n = len(rows) or 1
            summary[name] = {
                "mrr": sum(1 / r["rank"] for r in rows if r["rank"]) / n,
                "r1": sum(1 for r in rows if 0 < r["rank"] <= 1) / n,
                "r3": sum(1 for r in rows if 0 < r["rank"] <= 3) / n,
                "r5": sum(1 for r in rows if 0 < r["rank"] <= 5) / n,
                "rows": rows,
            }
    finally:
        conn.close()
    return summary


def default_variants() -> dict[str, Variant]:
    from core.memory.search import search_bm25, search_hybrid, search_vector

    def vector_only(conn, q, k):
        from core.llm import embeddings as emb

        v = emb.embed_query_sync(q)
        return search_vector(conn, v, limit=k) if v else []

    return {
        "hybrid": lambda conn, q, k: search_hybrid(conn, q, limit=k),
        "bm25": lambda conn, q, k: search_bm25(conn, q, limit=k),
        "vector": vector_only,
    }


def print_summary(summary: dict, verbose: bool = False) -> None:
    print(f"{'variant':<22} {'MRR':>6} {'R@1':>6} {'R@3':>6} {'R@5':>6}  hit-score p50")
    for name, s in summary.items():
        scores = sorted(r["score"] for r in s["rows"] if r["rank"])
        p50 = scores[len(scores) // 2] if scores else 0.0
        print(f"{name:<22} {s['mrr']:6.3f} {s['r1']:6.3f} {s['r3']:6.3f} {s['r5']:6.3f}  {p50:5.2f}")
    if verbose:
        for name, s in summary.items():
            print(f"\n== {name}")
            for r in s["rows"]:
                print(f"  rank={r['rank']:<2} score={r['score']:5.2f} [{r['kind']}] {r['q']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--memory-dir", help="memories dir to copy (read-only) as the base corpus")
    ap.add_argument("--corpus", help="JSONL of extra entries {file,type,content}")
    ap.add_argument("--cases", required=True, help="JSON list of {q, expect[], kind}")
    ap.add_argument("--embed-url", help="Ollama base URL; omit for lexical-only")
    ap.add_argument("--embed-model", default="nomic-embed-text-v2-moe:latest")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    from config import settings
    from core.llm import embeddings as emb

    settings.embedding_model = args.embed_model if args.embed_url else ""
    cases = json.loads(Path(args.cases).read_text())
    with tempfile.TemporaryDirectory() as td:
        store = build_store(args.memory_dir, args.corpus, Path(td))
        cache: dict[str, list | None] = {}

        def qvec_for(q: str):
            if not args.embed_url:
                return None
            if q not in cache:
                cache[q] = _embed(args.embed_url, args.embed_model, [emb.query_text(q)])[0]
            return cache[q]

        if args.embed_url:
            embed_store(store, args.embed_url, args.embed_model)
        variants = default_variants()
        if not args.embed_url:
            variants.pop("vector")
        print_summary(evaluate(store, cases, variants, qvec_for), args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
