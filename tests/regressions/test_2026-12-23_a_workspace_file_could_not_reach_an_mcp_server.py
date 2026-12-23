"""A workspace PDF could not be attached to mail or put in cloud storage.

The MCP server ran in another container: paths did not resolve there, private
URLs were refused, and the tool's base64 parameter could only be filled by the
model typing the bytes. A 268 KB file did not fit; a 9 KB stand-in arrived
damaged. `workspace-file:<path>` now lets the harness send the bytes.
"""

import asyncio
import base64
import os
from types import SimpleNamespace

import pytest

from core.extensions.mcp import bridge, file_args
from core.extensions.mcp.file_args import FileArgError, expand_file_args, usage_hint

UPLOAD = {
    "type": "object",
    "properties": {
        "file_name": {"type": "string", "description": "Name. Its extension sets the format of 'base64_content'."},
        "content": {"type": "string", "description": "Text to write to the file."},
        "fileUrl": {"type": "string", "description": "URL to fetch."},
        "base64_content": {"type": "string", "description": "Standard base64-encoded file bytes."},
        "base64_sha256": {"type": "string", "description": "SHA-256 of decoded base64_content."},
    },
}
MAIL = {
    "type": "object",
    "properties": {
        "body": {"type": "string", "description": "The text."},
        "attachments": {
            "type": "array",
            "items": {"type": "object"},
            "description": 'Each has "path" OR "content" (standard base64) + "filename".',
        },
    },
}
READER = {
    "type": "object",
    "properties": {
        "return_base64": {"type": "boolean", "description": "Return standard base64."},
        "body_format": {"type": "string", "description": "'raw' returns base64url-decoded content."},
    },
}


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr("core.tools.paths.workspace", lambda: root.resolve())
    return root


def test_bytes_arrive_unchanged(ws):
    raw = os.urandom(300_000)
    (ws / "guide.pdf").write_bytes(raw)
    args = {"file_name": "guide.pdf", "base64_content": "workspace-file:guide.pdf"}
    out = expand_file_args(args, UPLOAD)
    assert base64.b64decode(out["base64_content"], validate=True) == raw
    assert args["base64_content"] == "workspace-file:guide.pdf"  # the caller's copy is untouched


def test_attachment_content_is_filled(ws):
    (ws / "a.pdf").write_bytes(b"%PDF-1")
    out = expand_file_args({"attachments": [{"filename": "a.pdf", "content": "workspace-file:a.pdf"}]}, MAIL)
    assert out["attachments"] == [{"filename": "a.pdf", "content": base64.b64encode(b"%PDF-1").decode()}]


@pytest.mark.parametrize("key", ["content", "fileUrl", "file_name", "base64_sha256"])
def test_reference_in_a_field_that_takes_no_bytes_is_refused(ws, key):
    # `content` is the dangerous one: the server would store the base64 text.
    (ws / "a.pdf").write_bytes(b"x")
    with pytest.raises(FileArgError, match="base64_content"):
        expand_file_args({key: "workspace-file:a.pdf"}, UPLOAD)


def test_only_workspace_files(ws, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("s")
    (ws / "link.txt").symlink_to(outside)
    for path in (str(outside), "../secret.txt", "link.txt", "missing.pdf", ""):
        with pytest.raises(FileArgError):
            expand_file_args({"base64_content": f"workspace-file:{path}"}, UPLOAD)


def test_size_limit_covers_all_files_of_a_call(ws, monkeypatch):
    monkeypatch.setattr(file_args, "MAX_FILE_BYTES", 10)
    (ws / "a").write_bytes(b"123456")
    one = {"filename": "a", "content": "workspace-file:a"}
    expand_file_args({"attachments": [one]}, MAIL)
    with pytest.raises(FileArgError, match="too large"):
        expand_file_args({"attachments": [one, one]}, MAIL)


def test_long_typed_base64_is_refused_and_plain_text_is_not(ws):
    typed = base64.b64encode(b"x" * 9000).decode()
    with pytest.raises(FileArgError, match="workspace-file:"):
        expand_file_args({"base64_content": typed}, UPLOAD)
    with pytest.raises(FileArgError):
        expand_file_args({"attachments": [{"filename": "a", "content": typed}]}, MAIL)
    text = {"content": "word " * 2000}
    assert expand_file_args(text, UPLOAD) == text
    short = {"base64_content": "aGk="}
    assert expand_file_args(short, UPLOAD) == short


def test_hint_only_on_tools_that_take_bytes():
    assert 'base64_content="workspace-file:<path>"' in usage_hint(UPLOAD)
    assert "sha256" not in usage_hint(UPLOAD) and "file_name" not in usage_hint(UPLOAD)
    assert "attachments=[" in usage_hint(MAIL)
    assert usage_hint(READER) == "" and usage_hint(None) == ""


async def test_the_bridge_sends_the_bytes_and_a_bad_reference_sends_nothing(ws, monkeypatch):
    from mcp import types as t

    monkeypatch.setattr("config.settings.mcp_enabled", True)
    (ws / "a.pdf").write_bytes(b"%PDF-1")
    sent = []

    class Conn:
        call_timeout = 5
        fail = False

        async def call_tool(self, name, arguments, cancel_check=None):
            sent.append(arguments)
            return t.CallToolResult(content=[t.TextContent(type="text", text="done")], is_error=self.fail)

    conn = Conn()
    manager = SimpleNamespace(connections={"g": conn}, started=True, _loop=asyncio.get_running_loop())
    fn = bridge.make_tool_fn(manager, "g", "create", UPLOAD)

    out = await asyncio.to_thread(fn, base64_content="workspace-file:a.pdf")
    assert out[0] == "done" and base64.b64decode(sent[0]["base64_content"]) == b"%PDF-1"

    out = await asyncio.to_thread(fn, base64_content="workspace-file:nope.pdf")
    assert out.startswith("Error:") and "Nothing was sent" in out and len(sent) == 1

    conn.fail = True
    out = await asyncio.to_thread(fn, fileUrl="https://localhost/a.pdf")
    assert out[0].startswith("Error:") and "workspace-file:" in out[0]


def test_a_large_failed_request_names_the_server_limit():
    assert file_args.size_hint({"base64_content": "A" * 1000}) == ""
    assert "4 MB" in file_args.size_hint({"attachments": [{"content": "A" * (5 * 1024 * 1024)}]})


def test_lookup_names_every_parameter_of_a_cut_schema(monkeypatch):
    from core.tools.builtin import lookup_tools

    params = {"type": "object", "properties": {**UPLOAD["properties"]}, "required": ["file_name"]}
    params["properties"]["last_one"] = {"type": "string", "description": "x" * 900}
    line = lookup_tools._schema_line(params)
    assert "last_one" in line and "required: file_name" in line
    assert "workspace-file:" in lookup_tools._file_hint(SimpleNamespace(source="mcp", parameters=UPLOAD))
    assert lookup_tools._file_hint(SimpleNamespace(source="builtin", parameters=UPLOAD)) == ""
