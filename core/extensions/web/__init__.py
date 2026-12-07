"""Pernix — Web extension: search_web, http_get, browse_web.

Tavily-only web search. browse_web uses Playwright + trafilatura for
JS-rendered page extraction.
"""

from __future__ import annotations

import asyncio as _asyncio_mod
import atexit
import logging
import os
import signal as _signal
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from config import settings
from core.tools.truncation import MAX_OUTPUT, acquisition_meta, acquisition_note, write_artifact

logger = logging.getLogger("pernix.ext.web")

# The memory + prior-session block search_web puts before the live results,
# capped like lookup's (1,800). Uncapped it ran 7-9K chars on 2026-11-04,
# so the web results the agent asked for came last and the grader's cut hid
# them.
SEARCH_WEB_MEMORY_CHARS = 1800

# Backend health tracking — fire a single notification on first Tavily fault
# rather than spamming the operator on every call.
_tavily_alert_lock = threading.Lock()
_tavily_alerted: bool = False


def _emit_backend_alert(category: str, title: str, body: str) -> None:
    """Push a one-shot operator notification when a search backend degrades.

    The category (system.tavily_key / system.tavily_limit) carries the tier.
    Best-effort: notices.notify never raises, because the alert is advisory —
    the wrapper still returns useful errors to the agent.
    """
    from core import notices

    notices.notify(category, title, body, link={"kind": "tab", "tab": "settings"})


# ---------------------------------------------------------------------------
# Browser lifecycle — async Playwright on the FastAPI loop.
#
# Playwright 1.58+ rejects sync_api use in any process where an asyncio loop
# is running. We run Playwright natively on the FastAPI loop using async_api,
# and bridge from the executor's worker thread (where sync tool functions
# execute) via asyncio.run_coroutine_threadsafe — the same pattern used by
# the model_mgmt, scheduling, and orchestration extensions.
# ---------------------------------------------------------------------------

_browser = None  # Playwright async Browser instance (lives on _browser_loop)
_playwright = None  # AsyncPlaywright context manager
_browser_headless = None  # tracks mode for recycling on setting change
_driver_pid = None  # Playwright node driver subprocess PID
_browser_loop = None  # asyncio.AbstractEventLoop the browser is bound to
_browser_init_lock = None  # asyncio.Lock — created lazily on the loop


def _ensure_init_lock():
    """Lazy-create the asyncio init lock on the loop. Must be called on the loop."""
    global _browser_init_lock
    if _browser_init_lock is None:
        import asyncio as _asyncio

        _browser_init_lock = _asyncio.Lock()
    return _browser_init_lock


async def _get_browser_async():
    """Get or lazily create the browser. Must run on the FastAPI loop."""
    global _browser, _playwright, _browser_headless, _driver_pid, _browser_loop
    import asyncio as _asyncio

    desired_headless = settings.browser_headless

    async with _ensure_init_lock():
        # Recycle if headless mode changed
        if _browser is not None and _browser_headless != desired_headless:
            logger.info(
                "Browser mode changed (headless=%s -> %s), recycling",
                _browser_headless,
                desired_headless,
            )
            old_browser, old_pw = _browser, _playwright
            _browser = None
            _playwright = None
            _browser_headless = None
            _driver_pid = None
            try:
                await old_browser.close()
                await old_pw.stop()
            except Exception as e:
                logger.warning("Error closing old browser during recycle: %s", e)

        if _browser is not None and _browser.is_connected():
            return _browser

        # Stale handle: clear so launch path runs cleanly
        if _browser is not None:
            _browser = None
            _playwright = None
            _driver_pid = None

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise RuntimeError(
                "Playwright is not installed. Install with: pip install playwright && playwright install chromium"
            )

        try:
            _playwright = await async_playwright().start()
            # Track driver subprocess PID for forceful cleanup on shutdown.
            # async_api wraps the impl in _impl_obj; sync_api exposes it directly.
            try:
                _driver_pid = _playwright._impl_obj._connection._transport._proc.pid
            except Exception:
                _driver_pid = None
            _browser = await _playwright.chromium.launch(
                headless=desired_headless,
                args=["--disable-blink-features=AutomationControlled"],
            )
            _browser_headless = desired_headless
            _browser_loop = _asyncio.get_running_loop()
            logger.info(
                "Playwright browser launched (headless=%s, driver_pid=%s)",
                desired_headless,
                _driver_pid,
            )
            return _browser
        except Exception as e:
            _playwright = None
            _browser = None
            _driver_pid = None
            _browser_loop = None
            err = str(e).lower()
            if "executable doesn't exist" in err or "browser" in err:
                raise RuntimeError(f"Chromium not installed. Run: playwright install chromium\nOriginal error: {e}")
            raise


def _kill_driver():
    """Forcefully kill and reap the Playwright node driver subprocess.

    Sync — safe to call from atexit. Safe to call multiple times.
    """
    global _driver_pid
    pid = _driver_pid
    if not pid:
        return
    _driver_pid = None
    # SIGTERM first
    try:
        os.kill(pid, _signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return  # already gone
    # Brief wait, then SIGKILL
    time.sleep(0.3)
    try:
        os.kill(pid, _signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass  # already gone
    # Reap zombie
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


async def _close_browser():
    """Shut down browser + Playwright. Must run on the loop the browser was bound to."""
    global _browser, _playwright, _browser_headless, _browser_loop
    try:
        from core.extensions.web.browser_session import forget_all

        forget_all()  # interactive pages die with the browser they live in
    except Exception:
        pass
    if _browser is not None:
        try:
            await _browser.close()
        except Exception as e:
            logger.debug("Error closing browser: %s", e)
        _browser = None
    if _playwright is not None:
        try:
            await _playwright.stop()
        except Exception as e:
            logger.warning("Error stopping Playwright: %s", e)
        _playwright = None
    _browser_headless = None
    _browser_loop = None
    _kill_driver()
    logger.info("Playwright browser closed")


# Safety net: ensure driver subprocess is killed even if lifespan shutdown
# doesn't complete (e.g. force-quit with second Ctrl+C).
atexit.register(_kill_driver)


def search_web(
    query: str,
    num_results: int = 5,
    consult_memory: bool = True,
    _context: dict | None = None,
) -> str:
    """Search the web using Tavily. Requires TAVILY_API_KEY.

    When `consult_memory` is True (default), persistent memory + prior-session
    hits for the same query are surfaced alongside the Tavily results so the
    agent can weigh internal knowledge against the live web. Set False only
    when the caller explicitly wants fresh external data (e.g. live prices,
    breaking news) without the internal recall preamble.
    """
    if not settings.web_search_enabled:
        return "Error: Web search is disabled. Enable it in Settings → Web → Web Search, then try again."
    if not query.strip():
        return "Error: Empty search query"

    try:
        num_results = int(num_results)
    except (ValueError, TypeError):
        num_results = 5
    num_results = min(max(num_results, 1), 10)

    tavily_key = os.environ.get("TAVILY_API_KEY", "")
    if not tavily_key:
        return (
            "Error: Web search requires a Tavily API key. "
            "Add yours in Settings → Web → Tavily API Key "
            "(free tier available at tavily.com)."
        )

    # Internal recall first: compose memory + cross-session FTS for the same
    # query. Always failure-quiet — the external search must still work if
    # the memory store is unreachable.
    internal_block = ""
    if consult_memory:
        try:
            from core.memory.internal_recall import format_for_tool_output, internal_recall

            sid = (_context or {}).get("session_id") if _context else None
            recall = internal_recall(query, current_session_id=sid)
            internal_block = format_for_tool_output(recall, max_chars=SEARCH_WEB_MEMORY_CHARS)
        except Exception as e:
            logger.debug("search_web internal recall skipped: %s", e)

    try:
        web_text = _tavily_search(query, num_results, tavily_key)
    except _TavilyKeyError:
        logger.warning("Tavily API key invalid")
        _alert_tavily_once(
            "system.tavily_key",
            "Tavily API key rejected",
            "TAVILY_API_KEY is invalid. Update it in Settings → Web → Tavily API Key.",
        )
        # On error paths, return the error directly so executor.py's
        # `result.startswith("Error:")` was_error detection still trips.
        # The internal-knowledge augmentation is a success-path enhancement;
        # if the agent wants memory after a search failure it can call
        # `recall()` / `search_sessions()` directly.
        return "Error: Tavily API key is invalid. Update it in Settings → Web → Tavily API Key."
    except _TavilyLimitError:
        logger.warning("Tavily usage limit exceeded")
        _alert_tavily_once(
            "system.tavily_limit",
            "Tavily plan limit reached",
            "TAVILY_API_KEY is over its usage limit. Upgrade your plan or wait for the monthly reset.",
        )
        return "Error: Tavily usage limit reached. Upgrade your plan or wait for the monthly reset."
    except Exception as e:
        logger.warning("Tavily search failed: %s", e)
        return f"Error: Web search failed: {e}"

    if internal_block:
        return f"{internal_block}\n\n=== WEB SEARCH RESULTS (Tavily) ===\n{web_text}"
    return web_text


def _alert_tavily_once(category: str, title: str, body: str) -> None:
    """One-shot alert; resets when key is rotated (env vars are idempotent)."""
    global _tavily_alerted
    with _tavily_alert_lock:
        if _tavily_alerted:
            return
        _tavily_alerted = True
    _emit_backend_alert(category, title, body)


def _tavily_search(query: str, num_results: int, api_key: str) -> str:
    """Search via Tavily API with proper error handling."""
    try:
        from tavily import TavilyClient
    except ImportError:
        raise RuntimeError("tavily-python not installed")

    try:
        client = TavilyClient(api_key=api_key)
        response = client.search(
            query=query,
            search_depth="basic",
            max_results=num_results,
            include_answer=True,
            timeout=20,
        )
    except Exception as e:
        err_str = str(e).lower()
        if "invalid" in err_str and "key" in err_str:
            raise _TavilyKeyError(str(e))
        if "limit" in err_str or "exceeded" in err_str:
            raise _TavilyLimitError(str(e))
        raise

    results = response.get("results", [])
    lines = []

    # Include AI-generated summary if available
    answer = response.get("answer")
    if answer:
        lines.append(f"**Summary:** {answer}")

    if not results and not answer:
        return f"No results found for: {query}"

    for r in results:
        title = r.get("title", "")
        url = r.get("url", "")
        snippet = r.get("content", "")[:300]
        lines.append(f"**{title}**\n{url}\n{snippet}")

    return "\n\n---\n\n".join(lines)


class _TavilyKeyError(Exception):
    pass


class _TavilyLimitError(Exception):
    pass


# A whole-exchange deadline for http_get. httpx's timeout is per-read, so a
# server that drips one byte at a time satisfies it forever while holding a
# tool-executor thread.
#
# This is the ONE number that governs the fetch, and the registration below
# derives its tool timeout from it rather than repeating it. They disagreed
# before — 15 registered against 60 internal — and the executor enforces the
# registered one, so a 25s fetch this deadline permitted was killed at 20s
# while the thread that had nearly finished it kept going unwatched.
_HTTP_GET_DEADLINE_S = 60.0

# Per-operation ceiling: connect, or one read. Bounded again by whatever is
# left of the total, so no single operation can outlive the deadline it is
# supposed to sit inside.
_HTTP_OP_TIMEOUT_S = 15.0


def _http_op_timeout(remaining: float) -> float | None:
    """The timeout for the next operation, or None when the total is spent."""
    if remaining <= 0:
        return None
    return min(_HTTP_OP_TIMEOUT_S, remaining)


def _fetch_cancelled(ctx: dict | None) -> bool:
    """Whether the dispatch that owns this call has asked it to stop.

    A worker thread cannot be cancelled from outside, and the executor's only
    lever — killing the call's subprocesses — does nothing for a pure-Python
    fetch. So the executor sets a flag and the acquisition loop reads it. This
    is the whole difference between "the model was told the call ended" and
    "the call ended".
    """
    ev = (ctx or {}).get("_cancel_event")
    return bool(ev is not None and ev.is_set())


# Content-Length headroom before refusing outright: the body is streamed and
# capped anyway, this just avoids starting an obviously hopeless download.
_OVERSIZE_FACTOR = 4

# Non-"text/*" types http_get will still read as text.
_TEXTUAL_CONTENT_TYPES = {
    "application/json",
    "application/xml",
    "application/xhtml+xml",
    "application/javascript",
    "application/ld+json",
    "application/rss+xml",
    "application/atom+xml",
    "application/x-ndjson",
    "application/yaml",
}


def _fetch_outcome(text: str, status: str, url: str, *, source_complete: bool, extra: dict | None = None):
    """Every http_get return, as (text, status).

    One structured channel instead of prefix-sniffing. "Error fetching X: ..."
    covered a transport failure, a policy refusal and a deadline alike, so the
    only way to tell a retryable timeout from a permanent content-type refusal
    was to read English. `fetch_status` is the fact; the prose stays for the
    model.
    """
    meta = {"fetch_status": status, "url": url, "source_complete": source_complete}
    if extra:
        meta.update(extra)
    return text, meta


def _finish_fetch(url: str, content: str, cap: int, stop_reason: str, stop_status: str, declared: str | None):
    """Clip a fetched body to the cap and say honestly what happened to it.

    A partial fetch also earns a durable artifact. Without one there is no
    handle to hand rlm_process, and the audit's route from "I fetched a long
    page" to "the RLM analysed the whole page" ran through a preview that had
    silently lost its tail.

    ``declared`` is the response's content-length, which for a chunked or
    streamed response is absent. That absence is reported as an unknown total
    rather than back-filled with the captured size.
    """
    kept = content[:cap]
    total: int | None = None
    if declared and str(declared).isdigit():
        total = int(declared)
    elif not stop_reason:
        # Read to EOF inside every limit: what arrived IS the whole source.
        total = len(content.encode("utf-8", "ignore"))

    meta = acquisition_meta(
        source=f"http_get {url}",
        captured=len(kept.encode("utf-8", "ignore")),
        source_total=total,
        unit="bytes",
        truncation_reason=stop_reason or "an acquisition cap",
    )
    if stop_reason:
        # acquisition_meta calls a fetch complete when captured >= total, but
        # a stop reason is direct evidence that the read ended early — a
        # deadline can fire on the last chunk of a body whose content-length
        # we already matched, and "complete" would then be a guess.
        meta["source_complete"] = False
        meta["truncation_reason"] = stop_reason
    if not meta["source_complete"] or len(kept) > MAX_OUTPUT:
        meta["artifact"] = write_artifact(kept, "http_get", meta=meta)
    note = acquisition_note(meta)
    return _fetch_outcome(
        kept + ("\n" + note if note else ""),
        stop_status or "ok",
        url,
        source_complete=bool(meta["source_complete"]),
        extra={"captured_bytes": meta["captured"], "artifact": meta.get("artifact", "")},
    )


def _clip_html_for_extraction(html: str, url: str, cap: int | None = None) -> tuple[str, dict]:
    """Bound the DOM handed to the extractor, and record what that cost.

    Extraction over 5 MB of markup is CPU the event loop cannot afford, so the
    cap stays. What changes is that the markdown produced from a clipped DOM
    no longer reads as a rendering of the whole page: the conclusion of a long
    article past the cap was simply absent, with nothing saying so.
    """
    limit = _MAX_HTML_BYTES if cap is None else cap
    if len(html) <= limit:
        return html, acquisition_meta(
            source=f"page HTML for {url}", captured=len(html), source_total=len(html), unit="chars"
        )
    logger.warning("HTML truncated to %d chars before extraction for %s", limit, url)
    return html[:limit], acquisition_meta(
        source=f"page HTML for {url}",
        captured=limit,
        source_total=len(html),
        unit="chars",
        truncation_reason=f"the {limit:,}-char pre-extraction cap",
    )


def _own_tls_verify(url: str):
    """The TLS `verify` value for one http_get hop.

    Pernix's own server, in network mode, serves HTTPS with a certificate a
    public CA bundle does not know (self-signed by default, SAN localhost /
    127.0.0.1). A fetch of exactly that server — https, host localhost or
    127.0.0.1, port == settings.port — is verified against Pernix's OWN
    certificate file: an SSL context whose only trust anchor is that cert,
    with hostname checking on. Every other URL gets True (the default CA
    bundle). Verification is never switched off; when the own certificate
    cannot be found, the default applies and the fetch fails loudly.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ("localhost", "127.0.0.1"):
        return True
    if not getattr(settings, "network_enabled", False) or parsed.port != getattr(settings, "port", None):
        return True
    from core import certs

    cert = settings.ssl_cert_path if settings.ssl_mode == "custom" else str(certs.SELF_SIGNED_CERT)
    if not cert or not os.path.isfile(cert):
        logger.warning("http_get: own certificate %r not found; using the default CA bundle", cert)
        return True
    import ssl

    ctx = ssl.create_default_context(cafile=cert)
    # The own certificate is often a leaf signed by a private CA that is not
    # in the file (a locally issued development certificate, for one). OpenSSL
    # only accepts a non-root certificate as a trust anchor with this flag;
    # without it every such fetch failed "unable to get local issuer
    # certificate". Trust is still exactly this one certificate, and the
    # hostname is still checked.
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


def http_get(url: str, _context: dict | None = None):
    """Fetch content from a URL. Returns (text, status), body max 100KB.

    The status dict carries `fetch_status` (ok / capped / deadline / cancelled
    / refused / error), `source_complete` and the final URL. Callers that need
    to know WHY a fetch ended read that, not the shape of the prose.
    """
    allow_loopback = _loopback_allowed()
    try:
        url = _validate_url(url, allow_loopback=allow_loopback, own_files=True)
    except ValueError as e:
        return _fetch_outcome(f"Error: {e}", "refused", url, source_complete=False)
    if _own_file_path(url) is not None:
        # The harness's own workspace file: read from disk, no network hop.
        return _own_file_fetch(url, _own_files_root(_context))
    import httpx

    from core.extensions.web import egress_proxy

    # Every hop goes through the egress proxy (own workspace files never get
    # here: they are read from disk above),
    # which resolves the name once and connects to the address it checked.
    # No proxy, no fetch: falling back to a direct connection would bring
    # back the check-then-connect gap the proxy exists to close.
    try:
        proxy_url = egress_proxy.ensure_started()
    except egress_proxy.EgressProxyError as e:
        return _fetch_outcome(f"Error: {e}; http_get is unavailable until it runs", "error", url, source_complete=False)

    try:
        # Follow redirects manually so every hop goes through _validate_url —
        # httpx's automatic following would happily land on a private/metadata
        # address after the initial URL passed the SSRF check.
        deadline = time.monotonic() + _HTTP_GET_DEADLINE_S
        cap = int(settings.max_fetch_size)
        for _ in range(10):
            if _fetch_cancelled(_context):
                return _fetch_outcome(
                    f"Error fetching {url}: cancelled before the request was sent",
                    "cancelled",
                    url,
                    source_complete=False,
                )
            # Each operation gets the smaller of its own ceiling and what
            # is left of the total. httpx's timeout is per-read, so a
            # single fixed value let a slow-drip server satisfy it forever
            # from inside an exchange the deadline had already ended.
            op = _http_op_timeout(deadline - time.monotonic())
            if op is None:
                return _fetch_outcome(
                    f"Error fetching {url}: exceeded the {_HTTP_GET_DEADLINE_S:.0f}s overall fetch deadline",
                    "deadline",
                    url,
                    source_complete=False,
                )
            # stream(), not get(): get() reads and decodes the ENTIRE body
            # before max_fetch_size is applied, so one `http_get` of a
            # multi-GB file took the whole container's memory with it.
            # One client per hop: TLS verification is chosen for the URL this
            # hop actually fetches (_own_tls_verify), so a redirect can never
            # carry the own-certificate trust over to another host.
            # An explicit proxy= replaces any HTTP(S)_PROXY / NO_PROXY from
            # the environment (httpx mounts it for all://), so nothing in the
            # environment can route a hop around the proxy. TLS still runs
            # end to end through the CONNECT tunnel: `verify` is unchanged.
            with (
                httpx.Client(
                    follow_redirects=False,
                    verify=_own_tls_verify(url),
                    proxy=proxy_url,
                ) as client,
                client.stream("GET", url, timeout=op) as resp,
            ):
                if resp.headers.get("x-pernix-egress") == "refused":
                    reason = resp.read().decode("utf-8", "replace").strip()[:400]
                    return _fetch_outcome(f"Error: {reason}", "refused", url, source_complete=False)
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        break
                    url = _validate_url(urljoin(url, location), allow_loopback=allow_loopback, own_files=True)
                    if _own_file_path(url) is not None:
                        return _own_file_fetch(url, _own_files_root(_context))
                    continue
                resp.raise_for_status()

                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > cap * _OVERSIZE_FACTOR:
                    return _fetch_outcome(
                        f"Error fetching {url}: response is {int(declared)} bytes, over the fetch cap",
                        "refused",
                        url,
                        source_complete=False,
                    )

                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if ctype and not (ctype.startswith("text/") or ctype in _TEXTUAL_CONTENT_TYPES):
                    return _fetch_outcome(
                        f"Error fetching {url}: content-type {ctype} is not text",
                        "refused",
                        url,
                        source_complete=False,
                    )

                chunks: list[bytes] = []
                total = 0
                # Which limit stopped the read, not merely that one did.
                # Both branches used to end in the same "[truncated at
                # {cap} bytes]" line, so a 3 KB body cut short by the
                # whole-exchange deadline claimed it had filled the 100 KB
                # cap — a fetch that should be retried reading as a fetch
                # that returned everything worth having.
                stop_reason = ""
                stop_status = ""
                for chunk in resp.iter_bytes():
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > cap:
                        stop_reason, stop_status = f"the {cap:,}-byte fetch cap", "capped"
                        break
                    if time.monotonic() > deadline:
                        stop_reason = f"the {_HTTP_GET_DEADLINE_S:.0f}s whole-exchange deadline"
                        stop_status = "deadline"
                        break
                    if _fetch_cancelled(_context):
                        # Checked every chunk, so the thread unwinds within
                        # one read of the cancel rather than running the
                        # body out with nobody awaiting it.
                        stop_reason = "cancellation by the dispatcher"
                        stop_status = "cancelled"
                        break
                raw = b"".join(chunks)
                content = raw.decode(resp.encoding or "utf-8", errors="replace")

            if len(content) > cap and not stop_reason:
                stop_reason, stop_status = f"the {cap:,}-byte fetch cap", "capped"
            return _finish_fetch(url, content, cap, stop_reason, stop_status, declared)
        return _fetch_outcome(f"Error fetching {url}: too many redirects", "error", url, source_complete=False)
    except ValueError as e:
        return _fetch_outcome(f"Error: redirect blocked: {e}", "refused", url, source_complete=False)
    except httpx.ProxyError as e:
        # A refused CONNECT (https) comes back as the proxy's status line.
        refused = str(e).startswith("403")
        return _fetch_outcome(
            f"Error fetching {url}: blocked by the egress guard: {e}" if refused else f"Error fetching {url}: {e}",
            "refused" if refused else "error",
            url,
            source_complete=False,
        )
    except Exception as e:
        if _fetch_cancelled(_context):
            # A socket torn down by our own unwind is a cancellation, not a
            # fetch failure: say so.
            return _fetch_outcome(
                f"Error fetching {url}: cancelled during acquisition ({e})", "cancelled", url, source_complete=False
            )
        status = "deadline" if isinstance(e, httpx.TimeoutException) else "error"
        return _fetch_outcome(f"Error fetching {url}: {e}", status, url, source_complete=False)


# ---------------------------------------------------------------------------
# browse_web — Playwright-based page rendering + trafilatura extraction
# ---------------------------------------------------------------------------


def _emit_browse_event(ctx: dict | None, event: dict) -> None:
    """Emit a browse event from the tool thread. Safe: emit_event uses threading.Lock."""
    if not ctx:
        return
    sid = ctx.get("session_id")
    if not sid:
        return
    try:
        from sessions.manager import get_manager

        session = get_manager().get(sid)
        if session:
            session.emit_event(event)
    except Exception:
        pass  # non-critical — don't break browsing if event emission fails


_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
# The DNS64/NAT64 well-known prefix: an address here is an IPv4 address the
# network translates, so 64:ff9b::a00:1 IS 10.0.0.1 on a NAT64 network.
_NAT64 = None


def _ip_blocked(ip, allow_loopback: bool = False) -> bool:
    """True when an agent's request must not reach this address.

    Anything not globally routable is refused: private ranges, link-local
    (cloud metadata lives there), the shared address space 100.64.0.0/10 that
    carrier NAT and overlay VPNs hand out, documentation and benchmark ranges,
    multicast, the unspecified address (0.0.0.0 connects to this machine on
    Linux) and the NAT64 prefix. An IPv4 address wrapped in IPv6
    (::ffff:10.0.0.1) is judged as the IPv4 address it is. Loopback alone is
    the caller's choice, through allow_loopback.
    """
    import ipaddress

    global _NAT64
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%", 1)[0])
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return _ip_blocked(ip.ipv4_mapped, allow_loopback)
        if _NAT64 is None:
            _NAT64 = ipaddress.ip_network("64:ff9b::/96")
        if ip in _NAT64:
            return True
    if ip.is_loopback:
        return not allow_loopback
    if ip.is_multicast or ip.is_unspecified or ip.is_reserved or ip.is_link_local or ip.is_private:
        return True
    return not ip.is_global


def _is_blocked_host(hostname: str, allow_loopback: bool = False) -> bool:
    """Check if a hostname resolves to a private/internal IP (SSRF protection).

    When allow_loopback=True, loopback addresses (127.0.0.0/8, ::1, "localhost")
    are permitted — appropriate for localhost-mode where the agent needs to
    browse its own workspace server. Every other non-public address stays
    blocked regardless (see _ip_blocked).

    This is the early check that gives the agent a readable refusal. It is
    not the enforcement: the name is resolved again when the connection is
    made, so the egress proxy re-checks the address it actually connects to.
    """
    import socket

    blocked_hosts = {"metadata.google.internal", "metadata.goog"}

    low = hostname.lower().rstrip(".")
    if low in blocked_hosts:
        return True
    if low in _LOOPBACK_NAMES:
        return not allow_loopback

    try:
        # Resolve DNS to check actual IP. Any blocked answer blocks the name.
        for info in socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM):
            if _ip_blocked(info[4][0], allow_loopback=allow_loopback):
                return True
    except (OSError, UnicodeError, ValueError):
        # Fail-secure: block on DNS failure. Playwright resolves DNS independently
        # and may succeed where Python's resolver fails (split-horizon, transient).
        logger.warning("SSRF check: DNS resolution failed for %s — blocking", hostname)
        return True

    return False


def _loopback_allowed() -> bool:
    """Agent-originated fetches may hit loopback only in localhost (single-user) mode.

    In network mode the server binds 0.0.0.0 with shared auth, so loopback
    could reach co-tenant services — keep the block on. In localhost mode the
    agent is already OS-sandboxed and needs to browse its own /workspace/ view.
    The harness's own API stays out of reach in both modes (_own_server_target).
    """
    return not getattr(settings, "network_enabled", False)


def _is_self_loopback(hostname: str, port: int | None) -> bool:
    """True iff the host:port names the harness's own listen address by a
    loopback name (localhost, 127.x, ::1) and its own port.

    This alone grants nothing any more: _own_server_target also requires the
    path to be under /workspace/. Other loopback ports may be co-tenant
    services and stay blocked in network mode.
    """
    own_port = getattr(settings, "port", None)
    if own_port is None or port != own_port:
        return False
    low = hostname.lower()
    if low in _LOOPBACK_NAMES:
        return True
    try:
        import ipaddress

        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}


def _is_workspace_path(raw_path: str) -> bool:
    """True only for a path the server will route to /workspace/<file>.

    Judged on what the server would actually see, and refusing when in doubt:
    the path is percent-decoded until it stops changing (a server decodes
    once, a client may decode %2e%2e into a dot segment first), and any dot
    segment, doubled slash, backslash or control character refuses it, since
    those are exactly the shapes that make a client and a server disagree
    about where /workspace/../api/... ends up.
    """
    from urllib.parse import unquote

    if not raw_path.startswith("/workspace/"):
        return False
    path = raw_path
    for _ in range(4):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    else:
        return False  # still decoding after four rounds: not a real file path
    if "\\" in path or "//" in path or any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        return False
    if not path.startswith("/workspace/"):
        return False
    return not any(seg in (".", "..") for seg in path.split("/"))


def _resolves_to_this_machine(hostname: str) -> bool:
    """True when the name answers with a loopback or unspecified address."""
    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError):
        return False  # unresolvable: the private-address check refuses it anyway
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except ValueError:
            continue
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_unspecified:
            return True
    return False


def _own_server_target(url: str) -> str:
    """Whether a URL is aimed at the harness's own server, and if so whether
    it may go there.

    Returns "" (not the own server), "workspace" (the own server, at a
    /workspace/ path, by a loopback name — the one thing the agent may reach
    there), or "refused" (the own server at any other path, or by any other
    name for this machine). The server trusts loopback clients without a
    token, and its API can read the access token and do everything else the
    UI can, so without the path rule one http_get could take the token and a
    second could send it anywhere. The carve-out exists only so the agent can
    look at workspace files it wrote. Raises ValueError for a bad port.
    """
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    own = getattr(settings, "port", None)
    port = parts.port or _DEFAULT_PORTS.get((parts.scheme or "").lower())
    if own is None or port != own:
        return ""
    host = (parts.hostname or "").rstrip(".")
    if not host:
        return ""
    if _is_self_loopback(host, port):
        return "workspace" if _is_workspace_path(parts.path) else "refused"
    # 127.1, 0.0.0.0, a DNS name that answers 127.0.0.1: the same server by
    # another name. None of those get the direct route, so refuse them all.
    return "refused" if _resolves_to_this_machine(host) else ""


def _own_server_refusal(url: str) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    port = getattr(settings, "port", None)
    return (
        f"Blocked: {parts.hostname}:{port}{parts.path or '/'} is the harness's own server. "
        f"Only /workspace/ paths on its own address are reachable: http_get, browse_web and browser open "
        f"localhost:{port}/workspace/<file> (http or https); its API and other pages are not."
    )


def _own_tunnel_error(url: str) -> str | None:
    """The browser's error for an https URL on the harness's own address.

    The egress proxy refuses a CONNECT tunnel to the own port, and Chromium
    reports that as a bare tunnel failure that reads like a network fault.
    Workspace files never reach the tunnel (the browser serves them from disk,
    _own_file_path), so this names the form that works. Returns None for any
    other URL, a workspace file included.
    """
    try:
        if urlparse(url).scheme != "https" or not _own_server_target(url) or _own_file_path(url) is not None:
            return None
    except ValueError:
        return None
    return f"Error: {_own_server_refusal(url)} For a file's text, use file_read or view_image."


# --- Workspace files in the browser ------------------------------------------
# The web tools cannot reach their own server's files over the network: in
# network mode the server speaks only TLS and the egress proxy refuses a tunnel
# to it (it cannot see the path inside one), and every .html page redirects to
# a /wsview/<grant>/ link that the proxy refuses as well. So the web tools
# answer /workspace/<file> and /wsview/<grant>/<file> on the own origin
# themselves, from disk (the browsers with a context route, http_get before
# its hop): the request never leaves the process, so no grant and no network
# path is needed. Resolution and checks
# are file_read's (the session's workspace root, no escape, protected names),
# and the headers are the server's, so a page behaves here as it does there.

_OWN_FILE_CAP = 64 * 1024 * 1024
_VIEW_PREFIX = "/wsview/"


# service_workers="block" makes Playwright run a script that reads
# navigator.serviceWorker. In a sandboxed page (an opaque origin, which own
# workspace pages are) that read throws. The error comes from the tool's own
# setup, not the page, and a user's browser never shows it, so it is not
# reported to the agent.
_OWN_SW_BLOCK_ERROR = "Failed to read the 'serviceWorker' property from 'Navigator'"


def is_own_harness_pageerror(text: str) -> bool:
    """True for a page error the browser tool's own setup causes."""
    return _OWN_SW_BLOCK_ERROR in (text or "") and "sandboxed" in (text or "")


def _own_file_path(url: str) -> str | None:
    """The workspace-relative path a browser request for an own-server file
    names, or None when the URL is anything else.

    Own server: http or https, a loopback name, the harness's port. Paths:
    /workspace/<file> and /wsview/<grant>/<file>, judged like any /workspace/
    path (_is_workspace_path: no dot segments, doubled slashes, backslashes or
    control characters, after decoding). The grant is not checked: the request
    is answered from the session's own workspace and never reaches the server.
    """
    from urllib.parse import unquote, urlsplit

    try:
        parts = urlsplit(url)
        if (parts.scheme or "").lower() not in ("http", "https"):
            return None
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())
    except ValueError:
        return None
    host = (parts.hostname or "").rstrip(".")
    if not host or not _is_self_loopback(host, port):
        return None
    raw = parts.path
    if raw.startswith("/workspace/"):
        rest = raw[len("/workspace/") :]
    elif raw.startswith(_VIEW_PREFIX):
        grant, sep, rest = raw[len(_VIEW_PREFIX) :].partition("/")
        if not sep or not grant:
            return None
    else:
        return None
    if not rest or not _is_workspace_path("/workspace/" + rest):
        return None
    return unquote(rest)


def _own_files_root(ctx: dict | None = None):
    """What own-server file requests from this tool call are answered from:
    the files the server itself serves (_OwnFiles). Call on the tool's
    thread."""
    return _OwnFiles((ctx or {}).get("session_id", "") or "")


class _OwnFiles:
    """Own-server file requests, answered from the same files the server
    serves for the same URL (api/routers/workspace.py).

    The server serves /workspace/<file> from the shared workspace, or from an
    incognito session's own folder when the URL names that session
    (?session_id=); /wsview/<grant>/<file> from the folder the signed grant
    names. A sandbox a session works in (workspace_override) is never served,
    so it is never the root here: resolving against it answered 404 for a
    page the server serves (2026-12-07). The calling session reaches its own
    incognito folder and no other session's.
    """

    def __init__(self, session_id: str = ""):
        self.session_id = session_id or ""

    def _served_root(self, sid: str):
        from pathlib import Path

        if sid:
            from core import incognito

            private = incognito.session_workspace(sid)
            if private is not None:
                if incognito.root_of(sid) != incognito.root_of(self.session_id or None):
                    return None
                return private.resolve()
        return Path(settings.workspace_dir).resolve()

    def response(self, url: str, cap: int | None = None) -> dict:
        """status / headers / body for one own-server URL. Blocking."""
        from urllib.parse import parse_qs, urlsplit

        rel = _own_file_path(url)
        if rel is None:
            return _own_file_refusal(404, f"Not found: {url}")
        parts = urlsplit(url)
        if parts.path.startswith(_VIEW_PREFIX):
            from fastapi import HTTPException

            from api.routers.workspace import _check_view_grant

            grant = parts.path[len(_VIEW_PREFIX) :].partition("/")[0]
            try:
                sid, folder = _check_view_grant(grant)
            except HTTPException as e:
                return _own_file_refusal(e.status_code, f"Refused: {e.detail}")
            root = self._served_root(sid)
            if root is None:
                return _own_file_refusal(404, f"Not found: /workspace/{rel}")
            try:
                scope = (root / folder).resolve()
                target = (root / rel).resolve()
            except OSError:
                return _own_file_refusal(404, f"Not found: /workspace/{rel}")
            if not scope.is_relative_to(root) or not target.is_relative_to(scope):
                return _own_file_refusal(403, f"Refused: /workspace/{rel} is outside this page's folder.")
        else:
            sid = (parse_qs(parts.query).get("session_id") or [""])[0]
            root = self._served_root(sid)
            if root is None:
                return _own_file_refusal(404, f"Not found: /workspace/{rel}")
        return _own_file_response(root, rel, cap)


def _own_url_response(files, url: str) -> dict:
    """files: an _OwnFiles, or a fixed root Path (tests)."""
    if isinstance(files, _OwnFiles):
        return files.response(url)
    return _own_file_response(files, _own_file_path(url) or "")


def _own_file_headers(suffix: str) -> dict:
    """Content type plus the security headers the server sends with a
    workspace file (api/routers/workspace.py _serve_sandboxed)."""
    import mimetypes

    from api.routers.workspace import _CONTENT_TYPES, WORKSPACE_SANDBOX_CSP

    ctype = _CONTENT_TYPES.get(suffix) or mimetypes.guess_type("x" + suffix)[0] or "application/octet-stream"
    if ctype.startswith("text/") and "charset" not in ctype:
        ctype += "; charset=utf-8"
    headers = {
        "Content-Type": ctype,
        "Content-Security-Policy": WORKSPACE_SANDBOX_CSP,
        "Cross-Origin-Embedder-Policy": "credentialless",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    if suffix == ".pdf":
        # As on the server: Chrome's PDF viewer will not run sandboxed.
        del headers["Content-Security-Policy"]
    return headers


def _own_file_refusal(status: int, text: str) -> dict:
    return {
        "status": status,
        "headers": {
            "Content-Type": "text/plain; charset=utf-8",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
        "body": text.encode(),
    }


def _own_file_response(root, rel: str, cap: int | None = None) -> dict:
    """status / headers / body for one own-server file request. Blocking."""
    from core.tools import paths

    cap = _OWN_FILE_CAP if cap is None else cap
    try:
        root = root.resolve()
        target = (root / rel).resolve()
        if not target.is_relative_to(root):
            return _own_file_refusal(403, f"Refused: /workspace/{rel} is outside the workspace.")
        paths.check_protected(target, [root])
    except ValueError as e:
        return _own_file_refusal(403, f"Refused: {e}")
    except OSError:
        return _own_file_refusal(404, f"Not found: /workspace/{rel}")
    try:
        if not target.is_file():
            return _own_file_refusal(404, f"Not found: /workspace/{rel}")
        size = target.stat().st_size
        if size > cap:
            return _own_file_refusal(
                413,
                f"Refused: /workspace/{rel} is {size:,} bytes, over the web tools' {cap:,}-byte cap "
                "for workspace files. Check it with file_read or bash instead.",
            )
        with open(target, "rb") as fh:
            body = fh.read(cap + 1)
    except OSError as e:
        return _own_file_refusal(404, f"Not found: /workspace/{rel} ({e.strerror or e})")
    if len(body) > cap:  # grew after the stat
        return _own_file_refusal(413, f"Refused: /workspace/{rel} is over the web tools' {cap:,}-byte cap.")
    return {"status": 200, "headers": _own_file_headers(target.suffix.lower()), "body": body}


def _own_file_fetch(url: str, root):
    """http_get's answer for an own-server workspace file, from disk.

    Same checks as the browsers (_own_file_response), then the same rules as
    a network response: non-text types are refused, the body is clipped to
    the fetch cap with the usual acquisition note.
    """
    resp = _own_url_response(root, url)
    if resp["status"] != 200:
        reason = resp["body"].decode("utf-8", "replace")
        return _fetch_outcome(
            f"Error fetching {url}: {reason}",
            "error" if resp["status"] == 404 else "refused",
            url,
            source_complete=False,
        )
    ctype = resp["headers"]["Content-Type"].split(";")[0].strip().lower()
    if not (ctype.startswith("text/") or ctype in _TEXTUAL_CONTENT_TYPES or ctype == "image/svg+xml"):
        return _fetch_outcome(
            f"Error fetching {url}: content-type {ctype} is not text; use view_image for a picture",
            "refused",
            url,
            source_complete=False,
        )
    body = resp["body"]
    cap = int(settings.max_fetch_size)
    stop_reason, stop_status = "", ""
    if len(body) > cap:
        stop_reason, stop_status = f"the {cap:,}-byte fetch cap", "capped"
        body = body[: cap + 1]
    return _finish_fetch(url, body.decode("utf-8", "replace"), cap, stop_reason, stop_status, str(len(resp["body"])))


async def _fulfill_own_file(route, root, url: str) -> None:
    """Answer a routed own-server file request from disk."""
    resp = await _asyncio_mod.to_thread(_own_url_response, root, url)
    await route.fulfill(status=resp["status"], headers=resp["headers"], body=resp["body"])


def _request_refused(url: str, allow_loopback: bool, cache: dict | None = None) -> bool:
    """The browser's per-request check (navigations, subresources, WebSockets).

    The early, well-worded check: the egress proxy is what actually enforces
    both rules. It alone resolves the name it connects to, and it alone sees
    every redirect hop, which this route is never shown.
    """
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if (parts.scheme or "").lower() in ("data", "blob", "about"):
        return False
    host = parts.hostname or ""
    if not host:
        return False
    try:
        target = _own_server_target(url)
    except ValueError:
        return True
    if target == "workspace":
        return False
    if target == "refused":
        return True
    if cache is None:
        return _is_blocked_host(host, allow_loopback=allow_loopback)
    key = f"{host}:{parts.port}"
    if key not in cache:
        cache[key] = _is_blocked_host(host, allow_loopback=allow_loopback)
    return cache[key]


def _browser_proxy(proxy_url: str) -> dict:
    """Playwright proxy settings for a browsing context.

    Everything goes through the egress proxy, the harness's own port
    included. Playwright (1.58) adds `<-loopback>` to every context's bypass
    list, which makes Chromium send loopback through the proxy too, and no
    bypass is added back. The own port must not go direct: the request route
    is not shown redirect hops, so a page could reach the API by bouncing a
    request off a redirect. The proxy sees every hop and keeps the
    /workspace/ rule itself.
    """
    return {"server": proxy_url}


def _validate_url(url: str, *, allow_loopback: bool = False, own_files: bool = False) -> str:
    """Validate and normalize URL. Raises ValueError for invalid/dangerous URLs.

    own_files: the caller is a browser tool that answers own-server workspace
    files from disk (_own_file_path), so those URLs pass, /wsview/ ones too.
    """
    url = url.strip()
    if not url:
        raise ValueError("Empty URL")
    # Block dangerous schemes before adding default
    _lower = url.lower()
    for bad in ("file:", "data:", "javascript:", "vbscript:", "ftp:", "blob:"):
        if _lower.startswith(bad):
            raise ValueError(f"Blocked URL scheme: {bad}")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme}. Only http/https allowed.")
    if not parsed.netloc:
        raise ValueError("Invalid URL: missing domain")

    if own_files and _own_file_path(url) is not None:
        return url
    # The harness's own server first: its /workspace/ files are reachable in
    # both modes, everything else on it is refused in both modes (localhost
    # mode allows loopback, but has no token at all in front of the API).
    target = _own_server_target(url)
    if target == "workspace":
        return url
    if target == "refused":
        raise ValueError(_own_server_refusal(url))
    # SSRF protection — block internal/private IPs (loopback conditionally allowed).
    hostname = parsed.hostname or ""
    if _is_blocked_host(hostname, allow_loopback=allow_loopback):
        raise ValueError(f"Blocked: {hostname} resolves to a private/internal address")

    return url


# Max HTML size to pass to trafilatura (5MB)
_MAX_HTML_BYTES = 5_000_000


async def _browse_and_extract_async(
    url: str, allow_loopback: bool, ctx: dict | None, proxy_url: str = "", files_root=None
) -> str:
    """Full nav + content extraction as one coroutine. Runs on the FastAPI loop.

    files_root: the workspace own-server file requests are answered from
    (_own_files_root, worked out on the tool's thread, where the session's
    workspace is known).
    """
    if files_root is None:
        files_root = _own_files_root(ctx)
    if not proxy_url:
        from core.extensions.web import egress_proxy

        try:
            proxy_url = egress_proxy.ensure_started()
        except egress_proxy.EgressProxyError as e:
            return f"Error: {e}; browse_web is unavailable until it runs"
    browser = await _get_browser_async()
    timeout_ms = settings.browser_timeout * 1000
    context = None
    page = None
    console_msgs: list[str] = []
    page_errors: list[str] = []
    html = ""
    title = ""
    final_url = url
    try:
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            proxy=_browser_proxy(proxy_url),
            # A service worker's own fetches can slip past page routing, so
            # the pages this tool opens do not get to install one.
            service_workers="block",
        )
        page = await context.new_page()

        # Console + runtime-error capture so agents iterating on local HTML
        # get direct feedback instead of guessing from silent renders.
        def _on_console(msg):
            try:
                t = getattr(msg, "type", "") or ""
                if t in ("error", "warning"):
                    text = getattr(msg, "text", "") or ""
                    if len(console_msgs) < 50:
                        console_msgs.append(f"[{t}] {text[:500]}")
            except Exception:
                pass

        def _on_pageerror(exc):
            try:
                if is_own_harness_pageerror(str(exc)):
                    return
                if len(page_errors) < 20:
                    page_errors.append(str(exc)[:1000])
            except Exception:
                pass

        try:
            page.on("console", _on_console)
            page.on("pageerror", _on_pageerror)
        except Exception:
            pass

        # SSRF: intercept requests to block navigation to internal hosts.
        # The harness's own port answers only workspace files, from disk
        # (_own_file_path), so a workspace page's subresources load and a
        # fetch to its API does not. On the context, so a popup is covered.
        async def _ssrf_route_handler(route, request):
            if _own_file_path(request.url) is not None:
                await _fulfill_own_file(route, files_root, request.url)
            elif _request_refused(request.url, allow_loopback):
                await route.abort("blockedbyclient")
            else:
                await route.continue_()

        await context.route("**/*", _ssrf_route_handler)

        response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if response is not None and response.status >= 400 and _own_file_path(url) is not None:
            try:
                reason = (await response.text()).strip()[:400]
            except Exception:
                reason = f"HTTP {response.status}"
            return f"Error: {reason}"
        try:
            await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 10_000))
        except Exception:
            pass

        final_url = page.url
        if _own_file_path(final_url) is None:
            try:
                if _own_server_target(final_url) == "refused":
                    return f"Error: {_own_server_refusal(final_url)}"
            except ValueError:
                return f"Error: Redirect to blocked address: {final_url[:200]}"
            if _request_refused(final_url, allow_loopback):
                return f"Error: Redirect to blocked internal address: {urlparse(final_url).hostname}"

        html = await page.content()
        title = await page.title()
    except Exception as e:
        err = str(e)
        if "timeout" in err.lower():
            return f"Error: Page load timed out after {settings.browser_timeout}s for {url}"
        own = _own_tunnel_error(url)
        if own:
            return own
        return f"Error navigating to {url}: {err}"
    finally:
        if page:
            try:
                await page.close()
            except Exception:
                pass
        if context:
            try:
                await context.close()
            except Exception:
                pass

    diag: list[str] = []
    for e in page_errors:
        diag.append(f"[pageerror] {e}")
    diag.extend(console_msgs)

    # Cap HTML size before extraction to prevent OOM. The extracted markdown
    # inherits whatever this clip cost — the extractor cannot report a section
    # it was never shown.
    html, html_meta = _clip_html_for_extraction(html, url)

    # Trafilatura — pure CPU over up to 5MB of DOM, on the event loop until
    # now. A heavy page froze every SSE stream, state transition and API
    # route for seconds; the comment here used to say "if profiling shows
    # blocking, wrap in to_thread", and it does, so it is.
    content = None
    try:
        import trafilatura

        content = await _asyncio_mod.to_thread(
            trafilatura.extract,
            html,
            output_format="markdown",
            include_links=True,
            include_images=False,
            include_tables=True,
            favor_recall=True,
        )
    except ImportError:
        logger.warning("trafilatura not installed, falling back to raw text extraction")
    except Exception as e:
        logger.warning("trafilatura extraction failed: %s, falling back to raw text", e)

    if not content:
        try:

            class _TextExtractor(HTMLParser):
                def __init__(self):
                    super().__init__()
                    self.parts = []
                    self._skip = False

                def handle_starttag(self, tag, attrs):
                    if tag in ("script", "style", "noscript"):
                        self._skip = True

                def handle_endtag(self, tag):
                    if tag in ("script", "style", "noscript"):
                        self._skip = False

                def handle_data(self, data):
                    if not self._skip:
                        t = data.strip()
                        if t:
                            self.parts.append(t)

            def _extract_text(raw: str) -> str:
                ex = _TextExtractor()
                ex.feed(raw)
                return "\n".join(ex.parts)

            # Same reasoning as trafilatura above: HTMLParser over 5MB is
            # CPU-bound and must not run on the loop.
            content = await _asyncio_mod.to_thread(_extract_text, html)
        except Exception:
            content = "(Failed to extract content)"

    max_size = settings.max_fetch_size
    extract_meta = acquisition_meta(
        source=f"extracted text for {final_url}",
        captured=min(len(content), max_size),
        source_total=len(content),
        unit="chars",
        truncation_reason=f"the {max_size:,}-char extracted-text cap",
    )
    if len(content) > max_size:
        content = content[:max_size]
    if not extract_meta["source_complete"] or not html_meta["source_complete"]:
        # A partial page is exactly the input a whole-source analysis must not
        # be run over unannounced, so give it a handle with its status
        # attached rather than a bare "[truncated]" line.
        extract_meta["artifact"] = write_artifact(content, "browse_web", meta=extract_meta)

    notes = "\n".join(n for n in (acquisition_note(html_meta), acquisition_note(extract_meta)) if n)
    if notes:
        content = content + "\n\n" + notes

    header = f"# {title}\n**URL:** {final_url}\n\n---\n\n" if title else f"**URL:** {final_url}\n\n---\n\n"

    diag_section = ""
    if diag:
        joined = "\n".join(f"- {line}" for line in diag[:60])
        diag_section = f"\n\n---\n\n## Console Output\n\n{joined}\n"

    _emit_browse_event(ctx, {"type": "browse.done", "url": final_url, "title": title or ""})
    return header + content + diag_section


def browse_web(url: str, _context: dict | None = None) -> str:
    """Navigate to a URL with a real browser, extract clean content as markdown.

    Stays sync to fit the tool registry signature. Internally bridges from the
    executor's worker thread to the FastAPI asyncio loop via
    asyncio.run_coroutine_threadsafe — async Playwright runs on the loop.
    """
    if not settings.browser_enabled:
        return (
            "Error: Browser is disabled. Enable it in Settings → Web / Browser → "
            "Enable Browser (Playwright), then try again. No restart required."
        )

    allow_loopback = _loopback_allowed()

    try:
        url = _validate_url(url, allow_loopback=allow_loopback, own_files=True)
    except ValueError as e:
        return f"Error: {e}"
    files_root = _own_files_root(_context)

    # Started here, on the tool's worker thread, so the first start never
    # blocks the server's loop. No proxy, no browsing (see http_get).
    from core.extensions.web import egress_proxy

    try:
        proxy_url = egress_proxy.ensure_started()
    except egress_proxy.EgressProxyError as e:
        return f"Error: {e}; browse_web is unavailable until it runs"

    _emit_browse_event(_context, {"type": "browse.start", "url": url})

    import asyncio as _asyncio
    import concurrent.futures as _futures

    loop = (_context or {}).get("_loop")
    if loop is None:
        return "Error: browse_web requires the event loop context. Internal error."

    coro = _browse_and_extract_async(url, allow_loopback, _context, proxy_url, files_root)
    try:
        fut = _asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError as e:
        return f"Error: browser unavailable (loop not running): {e}"

    # Inner timeout = browser_timeout + 10s grace; the executor's outer timeout
    # (registered tool timeout) is the upper bound.
    try:
        result = fut.result(timeout=settings.browser_timeout + 10)
    except _futures.TimeoutError:
        fut.cancel()
        result = f"Error: browse_web timed out after {settings.browser_timeout}s for {url}"
    except _futures.CancelledError:
        return "Error: browse_web was cancelled"
    except Exception as e:
        result = f"Error navigating to {url}: {e}"
    return result


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(reg) -> None:
    """Register web extension tools."""
    if settings.web_search_enabled:
        reg.register(
            name="search_web",
            func=search_web,
            description=(
                "Search the web for information using Tavily. Requires TAVILY_API_KEY "
                "set in Settings → Web. Returns titles, URLs, and snippets. "
                "Also surfaces matching entries from persistent memory and prior "
                "sessions alongside Tavily results — review those internal hits "
                "before treating external results as the source of truth. Set "
                "consult_memory=False to suppress the internal-knowledge preamble "
                "when you explicitly want fresh external data (live prices, "
                "breaking news, etc.)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "num_results": {"type": "integer", "description": "Number of results (default 5, max 10)"},
                    "consult_memory": {
                        "type": "boolean",
                        "description": (
                            "Surface matching memory + prior-session hits alongside "
                            "web results. Default true. Set false only when you "
                            "specifically want fresh external data without the "
                            "internal-knowledge preamble."
                        ),
                    },
                },
                "required": ["query"],
            },
            category="web",
            tags=["search", "web", "internet", "find", "lookup", "research", "google", "information"],
            timeout=60,
            parallel_safe=True,
            source="extension",
            safety_level="dangerous",
        )

    reg.register(
        name="http_get",
        func=http_get,
        description=("Fetch content from a URL. Returns plain text. Max 100KB. Follows redirects."),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL to fetch"},
            },
            "required": ["url"],
        },
        category="web",
        tags=["http", "fetch", "url", "get", "download", "web", "page", "content"],
        # Derived, never retyped: the executor enforces this number and the
        # fetch obeys _HTTP_GET_DEADLINE_S, so a literal here can only drift
        # into the shape the audit found — 15 registered against 60 internal,
        # killing valid fetches at 20s and abandoning the threads still making
        # them. _resolve_timeout adds its grace on top, so the fetch's own
        # deadline still fires first and the model gets its diagnostic.
        timeout=int(_HTTP_GET_DEADLINE_S),
        parallel_safe=True,
        source="extension",
        safety_level="safe",
    )

    # Register browse_web if playwright is installed and browser_enabled is set
    try:
        import playwright  # noqa: F401

        if not settings.browser_enabled:
            logger.info("browse_web tool not registered (browser_enabled=False)")
            return

        reg.register(
            name="browse_web",
            func=browse_web,
            description=(
                "Navigate to a URL with a full browser engine (renders JavaScript). "
                "Extracts clean markdown content from the page and appends a "
                "'## Console Output' section with any JS errors/warnings the page "
                "logged (empty if none). Use this for JS-heavy sites, SPAs, or "
                "pages http_get returns garbled content for. "
                "You can browse workspace files yourself at "
                "localhost:<port>/workspace/<file> (http or https; port in "
                "[SERVER CONTEXT]; read from the workspace directly) to verify "
                "rendering and catch console errors without spinning up your own "
                "server. That localhost address is for you only: when sharing a "
                "file with the user, write a relative link like "
                "[Frog pond](frog-pond/frog-pond.html), never localhost or file://. "
                "Slower than http_get (~2-10s) but much more reliable for modern websites. "
                "Requires browser_enabled=True in settings. "
                "For research questions, prefer search_web first — it surfaces "
                "matching memory and prior-session hits alongside web results."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to navigate to (http/https only)"},
                },
                "required": ["url"],
            },
            category="web",
            tags=[
                "browse",
                "browser",
                "web",
                "page",
                "javascript",
                "render",
                "navigate",
                "playwright",
                "content",
                "fetch",
                "url",
                "validate",
                "test",
                "verify",
                "html",
                "console",
                "debug",
            ],
            timeout=60,
            parallel_safe=True,
            source="extension",
            safety_level="dangerous",
        )
        logger.info("browse_web tool registered (playwright available)")

        from core.extensions.web.browser_session import register_browser

        register_browser(reg)
    except ImportError:
        logger.info("playwright not installed — browse_web tool not available")
