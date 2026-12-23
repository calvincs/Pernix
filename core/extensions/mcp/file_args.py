"""Pernix — workspace files as arguments of MCP tools.

An MCP server usually runs on another machine or in another container, so a
workspace path means nothing to it and it refuses private URLs. The only way
left to hand it a file was for the model to type the bytes as base64: slow,
capped by what a tool result can show, and wrong after one bad character
(2026-12-23: a 268 KB PDF could not be sent at all, and a 9 KB stand-in took
145 s to type and arrived damaged).

The model writes ``workspace-file:<path>`` where the tool wants base64, and
the harness puts the file's bytes in just before the request is sent. The
transcript keeps the short reference. Only workspace files can be sent, by
the same path rules as the search tools.
"""

from __future__ import annotations

import base64
import re

PREFIX = "workspace-file:"

# All files of one call together, before encoding. Mail providers stop at
# about 25 MB; base64 adds a third and the request is held in memory.
MAX_FILE_BYTES = 50 * 1024 * 1024

# The MCP Python SDK's default limit for one HTTP request body.
SERVER_DEFAULT_REQUEST_BYTES = 4 * 1024 * 1024

# Longest base64 a model may type itself. Enough for a tiny icon; anything
# longer is a file being copied by hand.
MAX_TYPED_BASE64 = 2000

# Parameter names that carry bytes when the schema text says "base64".
_BYTE_KEYS = frozenset({"content", "data", "bytes", "blob", "file", "image", "audio", "body"})
_NOT_BYTES = re.compile(r"sha|md5|hash|checksum|mime|type|name|url|path", re.I)
_BASE64_RUN = re.compile(r"[A-Za-z0-9+/_=\s-]+")


class FileArgError(ValueError):
    """The call must not be sent; the message tells the model why."""


def _is_byte_field(key: str, text: str) -> bool:
    if _NOT_BYTES.search(key):
        return False
    return "base64" in key.lower() or (key.lower() in _BYTE_KEYS and "base64" in text.lower())


def _properties(parameters) -> dict:
    props = (parameters or {}).get("properties") if isinstance(parameters, dict) else None
    return props if isinstance(props, dict) else {}


def _text(spec) -> str:
    if not isinstance(spec, dict):
        return ""
    return f"{spec.get('description') or ''} {spec.get('contentEncoding') or ''}"


def _byte_params(parameters) -> tuple[list[str], list[str]]:
    """(string parameters that take base64, list parameters whose items do)."""
    direct, lists = [], []
    for key, spec in _properties(parameters).items():
        if not isinstance(spec, dict):
            continue
        kind = spec.get("type")
        if kind in ("string", None) or isinstance(kind, list):
            if _is_byte_field(key, _text(spec)):
                direct.append(key)
        elif kind == "array":
            items = spec.get("items")
            if isinstance(items, dict) and items.get("type") == "object" and "base64" in _text(spec).lower():
                lists.append(key)
    return direct, lists


def usage_hint(parameters) -> str:
    """How to send a workspace file with this tool, or "" when it takes none."""
    direct, lists = _byte_params(parameters)
    ways = [f'{key}="{PREFIX}<path>"' for key in direct]
    ways += [f'{key}=[{{"filename": "<name>", "content": "{PREFIX}<path>"}}]' for key in lists]
    if not ways:
        return ""
    return (
        f"To send a workspace file: {' or '.join(ways)}. Pernix puts the file's bytes in. "
        "Never type base64 yourself and never upload the file to another website."
    )


def size_hint(arguments: dict) -> str:
    """A line for a failed call whose request was large, or ""."""

    def chars(value) -> int:
        if isinstance(value, str):
            return len(value)
        if isinstance(value, dict):
            return sum(chars(v) for v in value.values())
        if isinstance(value, list):
            return sum(chars(v) for v in value)
        return 0

    total = chars(arguments)
    if total < SERVER_DEFAULT_REQUEST_BYTES * 0.9:
        return ""
    return (
        f"The request was about {total / 1024 / 1024:.1f} MB. Many MCP servers refuse one over 4 MB "
        "(a file of about 3 MB) unless their own limit is raised; tell the user if that is the cause."
    )


def _load(path: str, budget: int) -> bytes:
    from core.tools.builtin.core_tools import _open_nofollow
    from core.tools.paths import moved_file_hint, resolve_workspace_path

    path = path.strip()
    if not path:
        raise FileArgError(f"{PREFIX} needs a workspace path after it.")
    try:
        resolved = resolve_workspace_path(path)
    except ValueError as e:
        raise FileArgError(f"{e}. Only workspace files can be sent; copy the file into the workspace first.") from None
    if not resolved.is_file():
        raise FileArgError(f"File not found: {path}.{moved_file_hint(path)}")
    try:
        with _open_nofollow(resolved, "rb") as f:
            # One byte over the budget is enough to know it does not fit.
            raw = f.read(budget + 1)
    except OSError as e:
        raise FileArgError(f"Could not read {path}: {e}") from None
    if len(raw) > budget:
        raise FileArgError(
            f"{path} is too large: the files of one call may hold {MAX_FILE_BYTES // (1024 * 1024)} MB together."
        )
    if not raw:
        raise FileArgError(f"{path} is empty.")
    return raw


def expand_file_args(arguments: dict, parameters=None) -> dict:
    """A copy of `arguments` with every file reference replaced by base64.

    Raises FileArgError, before anything is sent, for a file that cannot be
    read, a reference where the tool does not take bytes, and a long base64
    value typed by the model. Runs on the tool thread: the workspace of the
    calling session is scoped there.
    """
    props = _properties(parameters)
    budget = MAX_FILE_BYTES

    def walk(value, key: str, text: str):
        nonlocal budget
        if isinstance(value, dict):
            return {k: walk(v, str(k), text) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, key, text) for v in value]
        if not isinstance(value, str):
            return value
        takes_bytes = _is_byte_field(key, text)
        if value.startswith(PREFIX):
            if not takes_bytes:
                hint = usage_hint(parameters) or "This tool has no parameter for file bytes."
                raise FileArgError(f"'{key}' does not take file bytes. {hint}")
            raw = _load(value[len(PREFIX) :], budget)
            budget -= len(raw)
            return base64.b64encode(raw).decode("ascii")
        if takes_bytes and len(value) > MAX_TYPED_BASE64 and _BASE64_RUN.fullmatch(value):
            raise FileArgError(
                f"'{key}' holds {len(value):,} characters of typed base64. One wrong character damages the file. "
                f'Save the file in the workspace and pass "{PREFIX}<path>" instead.'
            )
        return value

    return {k: walk(v, k, _text(props.get(k))) for k, v in arguments.items()}
