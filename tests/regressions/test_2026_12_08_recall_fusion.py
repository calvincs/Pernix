"""Fused memory recall ranked below the vector channel alone.

2026-12-08, scripts/recall_eval.py over a live-sized store, 61 labelled
queries (rare names, paraphrases, short queries, task boilerplate):
- Rank fusion used k=60, which flattens rank: an entry at lexical #1 and
  semantic #20 beat the semantic #1, so fusion (MRR .78) lost to vector
  alone (.83). Now k=2 with the semantic channel weighted 1.5x (MRR .84,
  recall@3 .87 -> .93, recall@5 .90 -> .98).
- A trailing "(Put any files under tasks/x/)" clause matched every
  workspace-layout note; it is now stripped before both channels.
Reported scores keep the shared BM25 scale, so the 1.0 floor is unchanged.
"""

from __future__ import annotations

from core.memory.format import MemoryEntry
from core.memory.search import SearchResult, _rrf_fuse, strip_query_boilerplate, vector_to_scale


def _r(name, score, source):
    e = MemoryEntry(file_name=name, content=name, epoch=abs(hash(name)) % 10**9, entry_type="note", tags=[])
    return SearchResult(entry=e, score=score, source=source)


def test_semantic_top_hit_beats_a_lexical_top_hit_the_embedder_ranks_low():
    lex = [_r("tools-note", 4.0, "bm25")] + [_r(f"l{i}", 2.0, "bm25") for i in range(5)] + [_r("answer", 1.2, "bm25")]
    sem = (
        [_r("answer", 0.58, "vector")]
        + [_r(f"v{i}", 0.4, "vector") for i in range(18)]
        + [_r("tools-note", 0.3, "vector")]
    )
    out = _rrf_fuse(lex, sem, 10)
    assert out[0].entry.file_name == "answer"


def test_fusion_keeps_scores_on_the_shared_scale():
    lex = [_r("a", 1.7, "bm25")]
    sem = [_r("a", 0.45, "vector"), _r("b", 0.31, "vector")]
    out = {r.entry.file_name: r.score for r in _rrf_fuse(lex, sem, 5)}
    assert out["a"] == max(1.7, vector_to_scale(0.45))
    assert out["b"] == vector_to_scale(0.31)


def test_parenthetical_task_boilerplate_is_dropped():
    assert strip_query_boilerplate("which port does Zephyr use? (Put any files under tasks/z/)") == (
        "which port does Zephyr use?"
    )


def test_file_placement_and_report_back_sentences_are_dropped():
    q = "Larkspur crawl delay. Save the results in tasks/lark/ and report back."
    assert strip_query_boilerplate(q) == "Larkspur crawl delay."


def test_query_of_only_boilerplate_is_searched_as_written():
    q = "(Put any files under tasks/z/)"
    assert strip_query_boilerplate(q) == q


def test_plain_query_is_unchanged():
    assert strip_query_boilerplate("Zephyr dev server config setup") == "Zephyr dev server config setup"
