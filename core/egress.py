"""Egress notices: tell an incognito session when its data leaves this machine,
and any session when a paid external model works for it.

An incognito session is only as private as the places it sends text to. This
module answers two questions:

* `locality(url)`: where does this endpoint run? This machine, the private
  network, or the internet. The answer comes from the real address. A
  provider name cannot tell: a local server can sit behind the OpenAI-style
  provider, and an Ollama server can be remote.
* `report(session_id, kind, target)`: the session sent data to `target`.
  The session shows one FYI line per kind and host.

A notice never blocks a call and never changes the model. The harness does
not route or switch models on its own. It only reports.

A notice is a `notice` row in the root session's transcript plus one session
event. The compiler keeps `notice` rows out of the model's context, and
delete removes them with the session. A notice never goes through
`core.notices` or the `notifications` table: that table outlives the session
and its top tier is pushed off the box.

Docker caveat: inside a container "this machine" is the container. The host
is a different address there (`host.docker.internal`, or the bridge gateway),
so a model server on the Docker host reads as "private-network". That is the
honest answer: the text leaves the process's own network namespace.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from config import settings
from core import incognito

logger = logging.getLogger("pernix.egress")

THIS_MACHINE = "this-machine"
PRIVATE_NETWORK = "private-network"
INTERNET = "internet"
UNKNOWN = "unknown"

# `kept` is not egress. It marks a tool that left something on this machine
# that delete will not remove. It rides the same notice so the user sees it.
KINDS = ("model", "failover", "embeddings", "web", "tool-server", "shell", "voice", "kept")

# How a locality reads in a sentence.
_LOCALITY_WORDS = {
    THIS_MACHINE: "this machine",
    PRIVATE_NETWORK: "your network",
    INTERNET: "internet",
    UNKNOWN: "location not known",
}

# ---------------------------------------------------------------------------
# Locality
# ---------------------------------------------------------------------------

_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})

# Names Docker gives the host, as seen from inside a container. They are
# another network namespace, so they are never "this machine".
_DOCKER_HOST_NAMES = frozenset({"host.docker.internal", "gateway.docker.internal", "host.containers.internal"})

# Address ranges that stay on a private network: RFC 1918, link-local, the
# shared space carrier NAT and overlay VPNs hand out, and IPv6 unique-local.
# Listed by hand on purpose. `ipaddress.is_private` also covers documentation
# and benchmark ranges, which are not anybody's private network.
_PRIVATE_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "100.64.0.0/10",
        "fc00::/7",
        "fe80::/10",
    )
)

_DNS_TIMEOUT_S = 2.0
# A failed lookup is retried after this long. A good answer is kept for the
# life of the process: an endpoint does not move while the server runs.
_UNKNOWN_TTL_S = 60.0
_RANK = {THIS_MACHINE: 0, PRIVATE_NETWORK: 1, INTERNET: 2}

_locality_cache: dict[str, tuple[str, float]] = {}
_cache_lock = threading.Lock()


def host_of(url_or_host: str | None) -> str:
    """The host part of a URL, a `host:port`, or a bare host. Lower case."""
    text = (url_or_host or "").strip()
    if not text:
        return ""
    if "://" not in text:
        # urlsplit needs the `//` to see a network location.
        text = "//" + text
    try:
        host = urlsplit(text).hostname or ""
    except ValueError:
        return ""
    return host.rstrip(".").lower()


def _is_own_address(ip) -> bool:
    """True when this machine owns the address.

    Binding a socket to an address works only for an address of a local
    interface. That is the one test that needs no list of interfaces.
    """
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.bind((str(ip), 0))
        return True
    except OSError:
        return False


def _classify_ip(ip) -> str:
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # 0.0.0.0 connects to this machine on Linux.
    if ip.is_loopback or ip.is_unspecified:
        return THIS_MACHINE
    if any(ip.version == net.version and ip in net for net in _PRIVATE_NETS):
        return THIS_MACHINE if _is_own_address(ip) else PRIVATE_NETWORK
    return INTERNET


def _resolve(host: str) -> list[str]:
    """Addresses for a name, or [] on failure or timeout.

    getaddrinfo has no timeout of its own, so it runs on a helper thread and
    the caller stops waiting after `_DNS_TIMEOUT_S`. A slow resolver must not
    hold a model call.
    """
    found: list[str] = []

    def _lookup() -> None:
        try:
            for info in socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM):
                found.append(info[4][0])
        except (OSError, UnicodeError, ValueError):
            pass

    t = threading.Thread(target=_lookup, name="pernix-egress-dns", daemon=True)
    t.start()
    t.join(_DNS_TIMEOUT_S)
    return [] if t.is_alive() else list(found)


def _own_hostnames() -> set[str]:
    names = set()
    for getter in (socket.gethostname, socket.getfqdn):
        try:
            name = (getter() or "").rstrip(".").lower()
        except OSError:
            continue
        if name:
            names.add(name)
    return names


def _classify_host(host: str) -> str:
    if host in _LOOPBACK_NAMES or host.endswith(".localhost"):
        return THIS_MACHINE
    if host in _DOCKER_HOST_NAMES:
        return PRIVATE_NETWORK
    try:
        return _classify_ip(ipaddress.ip_address(host.split("%", 1)[0]))
    except ValueError:
        pass
    if host in _own_hostnames():
        return THIS_MACHINE
    worst = None
    for addr in _resolve(host):
        try:
            found = _classify_ip(ipaddress.ip_address(addr.split("%", 1)[0]))
        except ValueError:
            continue
        # A name with several addresses is as private as its least private one.
        if worst is None or _RANK[found] > _RANK[worst]:
            worst = found
    return worst or UNKNOWN


def locality(url_or_host: str | None) -> str:
    """Where an endpoint runs: this-machine, private-network, internet, unknown."""
    host = host_of(url_or_host)
    if not host:
        return UNKNOWN
    now = time.monotonic()
    with _cache_lock:
        cached = _locality_cache.get(host)
    if cached and (cached[0] != UNKNOWN or now - cached[1] < _UNKNOWN_TTL_S):
        return cached[0]
    try:
        found = _classify_host(host)
    except Exception as e:  # a classifier bug must not break a model call
        logger.debug("locality check failed: %s", type(e).__name__)
        found = UNKNOWN
    with _cache_lock:
        _locality_cache[host] = (found, now)
    return found


def clear_locality_cache() -> None:
    with _cache_lock:
        _locality_cache.clear()


# ---------------------------------------------------------------------------
# Notices
# ---------------------------------------------------------------------------

# (incognito root, kind, host or label) already shown. In memory only: a
# restart shows each notice once more, which is the safe direction.
_seen: set[tuple[str, str, str]] = set()
_seen_lock = threading.Lock()


def forget(root_id: str | None) -> None:
    """Drop what was shown for a root. Called when the session is deleted."""
    if not root_id:
        return
    with _seen_lock:
        for key in [k for k in _seen if k[0] == root_id]:
            _seen.discard(key)
    for sid in [k for k, v in _paid_roots.items() if v[0] == root_id or k == root_id]:
        _paid_roots.pop(sid, None)


def _root_for(session_id: str | None) -> str | None:
    """The incognito root this call belongs to, or None for ordinary work.

    The session id answers first. Work done for a session without its id
    (background model calls, embeddings) is found through the running-turn
    scope.
    """
    root = incognito.root_of(session_id) if session_id else None
    return root or incognito.active_root()


def _notice_text(kind: str, shown: str, where: str, detail: str) -> str:
    words = _LOCALITY_WORDS.get(where, where)
    lead = "" if where == THIS_MACHINE else "Not private: "
    tail = f" — {detail}." if detail else "."
    if kind == "failover":
        body = f"the model failed and this session moved to a backup model at {shown} ({words})"
    elif kind == "embeddings":
        body = f"this session sent search text to {shown} ({words})"
    elif kind == "web":
        body = f"this session contacted {shown} ({words})"
    elif kind == "tool-server":
        body = f"this session sent data to tool server {shown} ({words})"
    elif kind == "shell":
        # A pattern match, so the words say it is a guess.
        return f"Not private (best guess): a command in this session {shown}{tail}"
    elif kind == "kept":
        return f"Stays after you delete this chat: {detail or 'something this tool saved'}."
    elif kind == "voice":
        body = f"this session sent audio to {shown} ({words})"
    else:
        body = f"this session sent its text to {shown} ({words})"
    text = lead + body + tail
    return text[0].upper() + text[1:]


def report(
    session_id: str | None,
    kind: str,
    target: str,
    *,
    detail: str = "",
    locality: str | None = None,  # noqa: A002 - reads best as a keyword at the call sites
    key: str | None = None,
) -> bool:
    """Show one FYI notice in an incognito session. True when a notice was shown.

    Does nothing for an ordinary session. Shows each (root, kind, host) once
    per process. Safe from a worker thread and from the event loop. Never
    raises: a notice must not break the call it describes.

    `locality` is for a caller that already knows it (a local tool program
    has no host to classify). `key` replaces the host as the once-only key.
    """
    try:
        root = _root_for(session_id)
        if not root:
            return False
        host = host_of(target) if ("/" in target or "." in target or ":" in target) and " " not in target else ""
        shown = host or target
        dedupe = (root, kind, (key or shown).lower())
        with _seen_lock:
            if dedupe in _seen:
                return False
            _seen.add(dedupe)
        try:
            where = locality or (globals()["locality"](host) if host else UNKNOWN)
            text = _notice_text(kind, shown, where, detail)
            from db import models as db

            # Written here, not on a helper thread: the row must exist before
            # the event that points at it, and this runs once per host.
            # The row goes on the ROOT so the user sees a worker's egress too.
            db.add_message(root, "notice", text)
        except Exception:
            # Not shown, so not seen: the next call tries again.
            with _seen_lock:
                _seen.discard(dedupe)
            raise
        try:
            from sessions.manager import get_manager

            get_manager().emit(
                root,
                {"type": "incognito.egress", "kind": kind, "target": shown, "locality": where, "message": text},
            )
        except Exception as e:
            logger.debug("egress event not sent: %s", type(e).__name__)
        return True
    except Exception as e:
        # Type only: the message could carry session text into the log.
        logger.warning("egress notice failed (%s)", type(e).__name__)
        return False


# ---------------------------------------------------------------------------
# Model endpoints
# ---------------------------------------------------------------------------


def provider_base_url(provider: str) -> str:
    """The base URL a provider name sends to."""
    return {
        "ollama": settings.llm_base_url,
        "openrouter": settings.openrouter_base_url,
        "openai": settings.openai_base_url,
    }.get(provider or "", "")


def _provider_of(model: str) -> str:
    """The provider that will serve a model, per the live router."""
    from core.llm.client import get_llm_client

    client = get_llm_client()
    resolver = getattr(client, "effective_provider", None) or client.resolve_provider
    return resolver(model)


def _top_ancestor(session_id: str) -> str | None:
    """The top-level session a worker (or a worker's worker) belongs to."""
    from db import models as db

    current, seen = session_id, set()
    for _ in range(16):
        if current in seen:
            break
        seen.add(current)
        row = db.get_session(current)
        if not row:
            return None if current == session_id else current
        parent = row.get("parent_session_id")
        if not parent:
            return current
        current = parent
    return current


# session id -> (top-level root, root's selected model). A worker's parent
# never changes, and the root's own model is read once per process: a paid
# call then costs no database read once its notice was shown.
_paid_roots: dict[str, tuple[str, str]] = {}


def _paid_root(session_id: str) -> tuple[str, str] | None:
    cached = _paid_roots.get(session_id)
    if cached is not None:
        return cached
    from db import models as db

    root = _top_ancestor(session_id)
    if not root:
        return None
    row = db.get_session(root) or {}
    found = (root, row.get("model_override") or "")
    if len(_paid_roots) > 4096:
        _paid_roots.clear()
    _paid_roots[session_id] = found
    return found


def note_paid_model(session_id: str | None, model: str, provider: str = "", *, source: str = "") -> bool:
    """Tell an ordinary session that a paid external model is working for it.

    One notice row on the top-level session, plus a `model.external` event,
    once per (session, model) per process. Not for the session's own selected
    model or the configured background model: the user picked those. Never
    blocks the call, never raises, never picks another model.
    """
    try:
        if not session_id:
            return False
        model = model or settings.llm_model
        from core.llm import pricing

        if not pricing.is_paid(model, provider):
            return False
        found = _paid_root(session_id)
        if not found:
            return False
        root, selected = found
        dedupe = (root, "paid-model", model.lower())
        with _seen_lock:
            if dedupe in _seen:
                return False
        if model in {selected or settings.llm_model, settings.background_model}:
            # The cached pick can be stale after a switch: read it fresh
            # before deciding this model needs no notice.
            from db import models as db

            current = (db.get_session(root) or {}).get("model_override") or ""
            _paid_roots[session_id] = (root, current)
            if model in {current or settings.llm_model, settings.background_model}:
                return False
        from db import models as db

        with _seen_lock:
            if dedupe in _seen:
                return False
            _seen.add(dedupe)
        if source == "call_model":
            by = "call_model"
        elif source == "rlm":
            by = "rlm_process"
        elif session_id != root:
            by = f"worker {session_id[:8]}"
        else:
            by = source or "this session"
        price = pricing.price_text(pricing.price_for(model)).replace(" per 1M", " per 1M tokens")
        text = f"Paid external model in use: {model} ({price}), started by {by}."
        try:
            db.add_message(root, "notice", text)
        except Exception:
            with _seen_lock:
                _seen.discard(dedupe)
            raise
        try:
            from sessions.manager import get_manager

            get_manager().emit(root, {"type": "model.external", "model": model, "message": text})
        except Exception as e:
            logger.debug("model.external event not sent: %s", type(e).__name__)
        return True
    except Exception as e:
        logger.warning("paid model notice failed (%s)", type(e).__name__)
        return False


def note_model_call(
    session_id: str | None, model: str, provider: str = "", *, failover: bool = False, source: str = ""
) -> bool:
    """A model call is about to run for a session.

    An ordinary session hears about a paid external model (note_paid_model).
    In an incognito session, a call is reported when its endpoint is not on
    this machine; a failover is always reported: the session is now on a
    model the user did not pick, and they should know where it runs.
    """
    try:
        if not _root_for(session_id):
            note_paid_model(session_id, model, provider, source=source)
            return False
        model = model or settings.llm_model
        provider = provider or _provider_of(model)
        base = provider_base_url(provider)
        where = locality(base)
        if where == THIS_MACHINE and not failover:
            return False
        return report(
            session_id,
            "failover" if failover else "model",
            base or provider or "the model server",
            detail=f"model {model}",
            locality=where,
        )
    except Exception as e:
        logger.warning("egress model check failed (%s)", type(e).__name__)
        return False


def note_embeddings(base_url: str, model: str = "") -> bool:
    """A search query is about to be embedded. The caller has no session id,
    so the running-turn scope names the session."""
    try:
        if not incognito.active_root():
            return False
        where = locality(base_url)
        if where == THIS_MACHINE:
            return False
        return report(None, "embeddings", base_url, detail=f"embeddings model {model}" if model else "", locality=where)
    except Exception as e:
        logger.warning("egress embeddings check failed (%s)", type(e).__name__)
        return False


# ---------------------------------------------------------------------------
# Tool calls
# ---------------------------------------------------------------------------

# Programs and library calls that use the network. One list, so the whole
# guess reads in one place. Each entry: (pattern, what the notice names).
SHELL_NETWORK_PATTERNS: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(p), label)
    for p, label in (
        (r"\bcurl\b", "curl"),
        (r"\bwget\b", "wget"),
        (r"\bgit\s+(?:clone|push|pull|fetch|ls-remote|submodule)\b", "git"),
        (r"\bgit\s+remote\s+update\b", "git"),
        (r"\bssh\b", "ssh"),
        (r"\bscp\b", "scp"),
        (r"\bsftp\b", "sftp"),
        (r"\brsync\b", "rsync"),
        (r"\b(?:nc|ncat|netcat|telnet|socat)\b", "nc"),
        (r"\bftp\b", "ftp"),
        (r"\b(?:ping|traceroute|dig|nslookup|host)\s+\S", "a network lookup"),
        (r"\bpip3?\s+(?:install|download)\b", "pip"),
        (r"\bpython[\d.]*\s+-m\s+pip\s+(?:install|download)\b", "pip"),
        (r"\b(?:uv|pipx|poetry|conda|mamba)\s+(?:pip\s+)?(?:install|add|sync|update)\b", "a package install"),
        (r"\b(?:npm|npx|pnpm|yarn|bun)\b", "npm"),
        (r"\b(?:apt|apt-get|dnf|yum|apk|pacman|brew|snap)\b", "a package manager"),
        (r"\b(?:cargo|go)\s+(?:install|get|fetch|build|run)\b", "a package fetch"),
        (r"\bgem\s+install\b", "gem"),
        (r"\b(?:docker|podman)\s+(?:pull|push|run|build|login)\b", "docker"),
        (r"\b(?:gh|aws|gcloud|az|kubectl|hf|huggingface-cli)\s+\S", "a cloud command"),
        (r"\b(?:yt-dlp|youtube-dl|aria2c)\b", "a download program"),
        (
            r"\b(?:import|from)\s+(?:requests|httpx|urllib3?|aiohttp|socket|websockets?|paramiko|ftplib|smtplib)\b",
            "python",
        ),
        (
            r"\b(?:requests|httpx)\.(?:get|post|put|patch|delete|head|request|stream|Client|AsyncClient|Session)\b",
            "python",
        ),
        (r"\burllib\.request\b|\burlopen\s*\(", "python"),
        (r"\bsocket\.(?:socket|create_connection)\b", "python"),
        (r"\bfetch\s*\(\s*['\"]https?://", "fetch"),
        (r"/dev/tcp/", "a raw socket"),
        (r"\b(?:https?|ftp|wss?)://(?!localhost\b|127\.0\.0\.1\b|\[::1\])", "a web address"),
    )
)

# Commands that write to the paths they are given.
_WRITE_COMMANDS = r"tee|cp|mv|mkdir|touch|rm|rmdir|ln|install|truncate|chmod|chown|dd|rsync|unzip|tar"
_WRITE_COMMAND_RE = re.compile(rf"(?:^|[\s;&|(`])(?:sudo\s+)?({_WRITE_COMMANDS})\b([^;&|\n]*)")
_REDIRECT_RE = re.compile(r"(?:\d|&)?>>?\s*([~/][^\s;&|)'\"]*)")
_PY_OPEN_WRITE_RE = re.compile(r"\bopen\s*\(\s*[rbf]*['\"]([~/][^'\"]*)['\"]\s*,\s*(?:mode\s*=\s*)?['\"][^'\"]*[wax+]")
_PY_WRITE_CALL_RE = re.compile(
    r"Path\s*\(\s*['\"]([~/][^'\"]*)['\"]\s*\)\s*\.\s*(?:write_text|write_bytes|mkdir|touch|unlink)"
)
_PATH_TOKEN_RE = re.compile(r"(?:^|[\s='\"])([~/][^\s'\";&|)]*)")
# Only the last path is the place these write to; the others are read.
_LAST_PATH_IS_TARGET = frozenset({"cp", "mv", "ln", "install", "rsync"})
# Writes here are not files on this machine's disk.
_HARMLESS_PATHS = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/")
_HARMLESS_PREFIXES = ("/proc/", "/sys/")


def shell_network_use(text: str) -> str:
    """What in a command looks like network use, or "" when nothing does."""
    for pattern, label in SHELL_NETWORK_PATTERNS:
        if pattern.search(text or ""):
            return label
    return ""


def _is_outside(path: str, folder: str) -> bool:
    if path.startswith("~"):
        return True  # the home folder is never the session folder
    if path in _HARMLESS_PATHS or path.startswith(_HARMLESS_PATHS[-1]) or path.startswith(_HARMLESS_PREFIXES):
        return False
    if path.rstrip("/") + "/" in _HARMLESS_PREFIXES:
        return False
    norm = os.path.normpath(path)
    return not folder or not (norm == folder or norm.startswith(folder.rstrip("/") + "/"))


def shell_outside_write(text: str, session_folder: str = "") -> str:
    """The first absolute path a command seems to write to outside the
    session folder, or "". A best guess: it reads the text, not the result."""
    text = text or ""
    folder = os.path.normpath(session_folder) if session_folder else ""
    candidates: list[str] = [m.group(1) for m in _REDIRECT_RE.finditer(text)]
    candidates += [m.group(1) for m in _PY_OPEN_WRITE_RE.finditer(text)]
    candidates += [m.group(1) for m in _PY_WRITE_CALL_RE.finditer(text)]
    for m in _WRITE_COMMAND_RE.finditer(text):
        if m.group(1) in _LAST_PATH_IS_TARGET:
            # The last word is the place written to. A relative one is in the
            # session folder, whatever was read to fill it.
            words = [w.strip("'\"") for w in m.group(2).split() if not w.startswith("-")]
            candidates += [w for w in words[-1:] if w.startswith(("/", "~"))]
        else:
            candidates += [p.group(1) for p in _PATH_TOKEN_RE.finditer(m.group(2))]
    for path in candidates:
        if _is_outside(path, folder):
            return path
    return ""


def _strings_in(value, depth: int = 0) -> list[str]:
    if isinstance(value, str):
        return [value]
    if depth > 3:
        return []
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return [s for item in value for s in _strings_in(item, depth + 1)]
    return []


def _tool_server(name: str) -> tuple[str, str]:
    """(target, locality) for a configured tool server."""
    try:
        from core.extensions.mcp.manager import get_mcp_manager_if_started

        manager = get_mcp_manager_if_started()
        conn = manager.connections.get(name) if manager else None
        cfg = getattr(conn, "cfg", None)
    except Exception:
        cfg = None
    if cfg is None:
        return "", UNKNOWN
    if cfg.transport == "stdio":
        # A program on this machine. What it does with the data is its own
        # business, so the locality is not known.
        return "", UNKNOWN
    return host_of(cfg.url), locality(cfg.url)


def note_tool_call(session_id: str | None, incognito_root: str | None, tool, name: str, arguments: dict | None) -> bool:
    """A tool is about to run in an incognito session. Show a notice when the
    tool sends data off this machine, or when a command looks like it might.

    Called by the executor after its refusals and the approval gate, so a
    refused call shows nothing. `name` is the real tool: the agent unwraps
    `use_tool` before the executor sees the call.
    """
    try:
        if not incognito_root:
            return False
        args = arguments if isinstance(arguments, dict) else {}
        source = getattr(tool, "source", "builtin") or "builtin"
        policy = incognito.tool_policy(name, source)

        if policy == "warn":
            kept = getattr(incognito, "KEPT_AFTER_DELETE", {}).get(name, "")
            shown = report(session_id, "kept", name, detail=kept, locality=THIS_MACHINE, key=name)
            if name == "install_package":
                # A package comes from a package index.
                shown = (
                    report(
                        session_id,
                        "shell",
                        "may have used the network",
                        detail="it installed a package",
                        locality=UNKNOWN,
                        key="network",
                    )
                    or shown
                )
            return shown

        if policy == "egress" and source == "mcp":
            category = getattr(tool, "category", "") or ""
            server = category.split(":", 1)[1] if category.startswith("mcp:") else (category or name)
            host, where = _tool_server(server)
            if host:
                return report(session_id, "tool-server", f"{server} at {host}", locality=where, key=server)
            return report(
                session_id,
                "tool-server",
                server,
                detail="a local program that may reach the network",
                locality=UNKNOWN,
                key=server,
            )

        if policy == "egress":
            if name == "call_model":
                # A model call like any other: private when the model runs here.
                return note_model_call(session_id, str(args.get("model") or ""))
            if name == "search_web":
                return report(session_id, "web", "web search service", detail="tool search_web", locality=INTERNET)
            url = next((str(args[k]) for k in ("url", "target_url", "start_url") if isinstance(args.get(k), str)), "")
            if host_of(url):
                return report(session_id, "web", url, detail=f"tool {name}")
            return report(session_id, "web", "the web", detail=f"tool {name}", locality=UNKNOWN, key=f"tool:{name}")

        if policy == "shell":
            text = "\n".join(_strings_in(args))
            shown = False
            program = shell_network_use(text)
            if program:
                shown = report(
                    session_id,
                    "shell",
                    "may have used the network",
                    detail=f"it ran {program}",
                    locality=UNKNOWN,
                    key="network",
                )
            folder = str(incognito.root_dir(incognito_root))
            outside = shell_outside_write(text, folder)
            if outside:
                shown = (
                    report(
                        session_id,
                        "shell",
                        "may have written outside the session folder",
                        detail=f"path {outside[:120]}",
                        locality=UNKNOWN,
                        key="outside-folder",
                    )
                    or shown
                )
            return shown
        return False
    except Exception as e:
        logger.warning("egress tool check failed (%s)", type(e).__name__)
        return False


# ---------------------------------------------------------------------------
# The privacy report
# ---------------------------------------------------------------------------


def _model_endpoint(role: str, model: str) -> dict:
    try:
        provider = _provider_of(model)
    except Exception:
        provider = ""
    base = provider_base_url(provider)
    return {"role": role, "name": model, "host": host_of(base), "locality": locality(base)}


def _voice_endpoint(chat: dict) -> dict | None:
    mode = settings.voice_mode
    if mode == "local_whisper":
        return {
            "role": "voice",
            "name": f"whisper {settings.voice_whisper_model}",
            "host": "",
            "locality": THIS_MACHINE,
        }
    if mode == "remote_whisper":
        url = settings.voice_remote_url
        return {"role": "voice", "name": settings.voice_remote_model, "host": host_of(url), "locality": locality(url)}
    if mode == "model_direct":
        # The recording rides to the chat model as an attachment.
        return {"role": "voice", "name": chat["name"], "host": chat["host"], "locality": chat["locality"]}
    if mode == "web_speech":
        return {
            "role": "voice",
            "name": "browser speech",
            "host": "",
            "locality": UNKNOWN,
            "note": "Your browser turns speech into text. Most browsers send the audio to their maker.",
        }
    return None


def _tool_server_endpoints() -> list[dict]:
    try:
        from core.extensions.mcp.manager import get_mcp_manager_if_started

        manager = get_mcp_manager_if_started()
        conns = list(manager.connections.values()) if manager else []
    except Exception:
        conns = []
    out = []
    for conn in conns:
        cfg = getattr(conn, "cfg", None)
        if cfg is None or not getattr(cfg, "enabled", True):
            continue
        if cfg.transport == "stdio":
            out.append(
                {
                    "role": "tool server",
                    "name": cfg.name,
                    "host": "",
                    "locality": UNKNOWN,
                    "note": "A local program. It may reach the network.",
                }
            )
        else:
            out.append(
                {"role": "tool server", "name": cfg.name, "host": host_of(cfg.url), "locality": locality(cfg.url)}
            )
    return out


def _chat_model_of(session_id: str) -> str:
    """The session's own model when it has one, else the Primary model."""
    override = None
    try:
        from sessions.manager import get_manager

        session = get_manager().get(session_id)
        override = getattr(session, "model_override", None) if session else None
        if session is None:
            from db import models as db

            override = (db.get_session(session_id) or {}).get("model_override")
    except Exception:
        override = None
    return override or settings.llm_model


def privacy_report(session_id: str) -> dict:
    """Where each endpoint a session can reach runs, in plain words.

    Resolves names, so call it off the event loop.
    """
    is_incognito = incognito.is_incognito(session_id)
    chat = _model_endpoint("chat model", _chat_model_of(session_id))
    endpoints = [chat]
    endpoints.append(_model_endpoint("background model", settings.background_model or settings.llm_model))
    # The Backup model only ever sees a conversation through automatic
    # failover, which is the user's switch.
    if settings.fallback_model and getattr(settings, "auto_backup_failover", False):
        endpoints.append(_model_endpoint("fallback model", settings.fallback_model))
    if settings.embedding_model:
        from core.llm import embeddings

        if embeddings.degraded():
            endpoints.append(
                {"role": "embeddings", "name": embeddings.local_model_name(), "host": "", "locality": THIS_MACHINE}
            )
        else:
            base = embeddings._native_base()
            endpoints.append(
                {
                    "role": "embeddings",
                    "name": settings.embedding_model,
                    "host": host_of(base),
                    "locality": locality(base),
                }
            )
    voice = _voice_endpoint(chat)
    if voice:
        endpoints.append(voice)
    endpoints.extend(_tool_server_endpoints())

    private: list[str] = []
    not_private: list[str] = []
    if is_incognito:
        private = [
            "Nothing from this session is saved to long-term memory.",
            "Every file it makes stays in one folder. Delete removes the folder.",
            "No background work reads this session.",
            "Delete removes the transcript and every file.",
        ]
        for ep in endpoints:
            if ep["locality"] == THIS_MACHINE:
                continue
            where = _LOCALITY_WORDS.get(ep["locality"], ep["locality"])
            at = f" at {ep['host']}" if ep["host"] else ""
            if ep["role"] == "tool server":
                not_private.append(f"The tool server {ep['name']}{at} ({where}) sees what this session sends to it.")
            elif ep["role"] == "voice":
                not_private.append(f"Voice input{at} ({where}) hears what you say.")
            elif ep["role"] == "embeddings":
                not_private.append(f"The embeddings model {ep['name']}{at} ({where}) sees memory search text.")
            elif ep["role"] == "fallback model":
                not_private.append(
                    f"The fallback model {ep['name']}{at} ({where}) sees the conversation when the chat model fails."
                )
            elif ep["role"] == "background model":
                not_private.append(f"The background model {ep['name']}{at} ({where}) sees parts of the conversation.")
            else:
                not_private.append(f"The chat model {ep['name']}{at} ({where}) sees the whole conversation.")
        not_private += [
            "A model server may keep its own logs, on this machine too.",
            "Web sites, search services and tool servers see what this session sends them.",
            "A command the session runs can use the network or write outside the folder.",
            "Another program run by the same user on this machine can read the folder.",
            "Deleted data can stay on the disk until it is overwritten.",
            "A scheduled job, a check, a tool server or a package this session adds stays after delete.",
        ]
    return {"incognito": is_incognito, "endpoints": endpoints, "private": private, "not_private": not_private}
