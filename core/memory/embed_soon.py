"""Pernix — embed freshly written memory entries within seconds.

Corpus embedding used to run only from snooze's index reconciliation, which
needs an idle cycle. During a busy stretch every entry written since the
last idle cycle had no vector, so the semantic channel could not see it and
a new fact lost to an older note on shared keywords (2026-12-08: four
entries written that day, zero vectors, newest vector three hours old).

Every index write now calls `schedule(store)`. A single daemon thread waits
for writes to settle (_DEBOUNCE_S after the last one, at most _MAX_WAIT_S
after the first), then embeds up to _MAX_ENTRIES pending entries and stores
the vectors. The writer never waits: schedule() only sets an event. Store
writes happen in worker threads (asyncio.to_thread) with no event loop, so
this path calls the embed endpoint synchronously, like the per-query embed
(embeddings.embed_query_sync) — one bounded call per batch. Any failure
leaves the entries pending; the snooze sweep stays the safety net.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger("pernix.memory.embed_soon")

_DEBOUNCE_S = 5.0
_MAX_WAIT_S = 15.0
_MAX_ENTRIES = 64
_TIMEOUT_S = 30.0
# Off switch for the test suite, where a fake model name must not reach the network.
_ENABLED = True

_lock = threading.Lock()
_wake = threading.Event()
_stores: dict[str, object] = {}
_first_at: float = 0.0
_last_at: float = 0.0
_thread: threading.Thread | None = None


def schedule(store) -> None:
    """Note that `store` has new or changed entries. Never blocks, never raises."""
    global _first_at, _last_at, _thread
    try:
        from core.llm import embeddings as emb

        if not _ENABLED or not emb.enabled():
            return
        now = time.monotonic()
        with _lock:
            _stores[str(getattr(store, "_dir", id(store)))] = store
            if not _first_at:
                _first_at = now
            _last_at = now
            if _thread is None or not _thread.is_alive():
                _thread = threading.Thread(target=_run, name="memory-embed-soon", daemon=True)
                _thread.start()
        _wake.set()
    except Exception as e:  # a write must never fail on this
        logger.debug("embed-soon schedule failed: %s", e)


def _due() -> float:
    """Seconds until the pending batch is due (<= 0: now)."""
    now = time.monotonic()
    return min(_last_at + _DEBOUNCE_S, _first_at + _MAX_WAIT_S) - now


def _run() -> None:
    global _first_at, _last_at
    while True:
        _wake.wait()
        while True:
            with _lock:
                wait = _due()
            if wait <= 0:
                break
            time.sleep(min(wait, 1.0))
        with _lock:
            stores = list(_stores.values())
            _stores.clear()
            _first_at = _last_at = 0.0
            _wake.clear()
        for store in stores:
            try:
                n = embed_now(store)
                if n:
                    logger.info("Embedded %d new memory entr%s", n, "y" if n == 1 else "ies")
            except Exception as e:
                logger.info("Embedding new memory entries failed (snooze will retry): %s", e)


def embed_now(store, max_entries: int = _MAX_ENTRIES) -> int:
    """Embed up to `max_entries` pending entries synchronously. Returns count stored."""
    pending = store.pending_embeddings(limit=max_entries)
    if not pending:
        return 0
    vectors = _embed_sync([p["text"] for p in pending])
    if not vectors or len(vectors) != len(pending):
        return 0
    rows = [(p["file_name"], p["epoch"], p["content_hash"], v) for p, v in zip(pending, vectors)]
    return store.store_embeddings(rows)


def _embed_sync(texts: list[str]) -> list[list[float]] | None:
    from config import settings
    from core.llm import embeddings as emb

    if emb.degraded():
        from core.llm import local_embed

        return local_embed.embed(texts)
    import httpx

    out: list[list[float]] = []
    batch = max(1, int(settings.embedding_batch_size))
    for i in range(0, len(texts), batch):
        resp = httpx.post(
            f"{emb._native_base()}/api/embed",
            json={"model": settings.embedding_model, "input": texts[i : i + batch]},
            timeout=_TIMEOUT_S,
        )
        resp.raise_for_status()
        got = resp.json().get("embeddings") or []
        if len(got) != len(texts[i : i + batch]):
            return None
        out.extend(got)
    return out
