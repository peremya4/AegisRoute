import io
import json
from pathlib import Path
import shutil
import socket
import sys
import tomllib

import pytest
from typer.testing import CliRunner

from aegis.cli import app
from aegis.context.models import Conversation, Message, NormalizedConversation
from aegis.context.store import SQLiteStore
from aegis.mcp.server import AegisMCPServer, PROTOCOL_VERSION, render_mcp_client_config, resolve_mcp_command
from aegis.mcp import server as mcp_server
from aegis.orchestration.handoff import create_handoff_bundle
from aegis.orchestration import handoff as saved_handoffs
from aegis.context.safety import ContextError


def _seed(store_path: Path) -> str:
    record = NormalizedConversation(
        adapter="generic",
        namespace="demo",
        provider="anthropic",
        source_ref="export:claude.json",
        conversation=Conversation(
            id="session-42",
            title="MCP Architecture Review",
            project="AegisRoute",
            messages=[
                Message(id="m1", role="user", text="Design a zero-dependency stdio MCP server for local agent memory."),
                Message(id="m2", role="assistant", text="Expose memory_search, memory_get_conversation, build_handoff, and explain_route."),
            ],
        ),
    )
    SQLiteStore(store_path).ingest([record])
    return record.local_id


def test_mcp_protocol_tools_and_resources(tmp_path: Path):
    store_path = tmp_path / "context.sqlite3"
    cid = _seed(store_path)

    policy_file = tmp_path / "policies.yaml"
    policy_file.write_text(
        "schema_version: 1\nrules:\n  - id: ai-proxy\n    domains: [.openai.com]\n    action: PROXY\n    priority: 50\n    reason: test\n",
        encoding="utf-8",
    )
    server = AegisMCPServer(store_path=store_path, config_path=policy_file)

    init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init["result"]["protocolVersion"] == PROTOCOL_VERSION

    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}

    tools = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})["result"]["tools"]
    names = {t["name"] for t in tools}
    assert {"memory_search", "memory_list_conversations", "memory_get_conversation",
            "memory_status", "build_handoff", "explain_route", "check_proxy"} <= names

    # memory_list_conversations
    listed = server.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "memory_list_conversations", "arguments": {"project": "AegisRoute"}},
    })["result"]
    assert listed["isError"] is False
    listed_data = json.loads(listed["content"][0]["text"])
    assert listed_data["total"] == 1
    assert listed_data["conversations"][0]["conversation_id"] == cid

    # memory_get_conversation
    conv = server.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "memory_get_conversation", "arguments": {"conversation_id": cid}},
    })["result"]
    conv_data = json.loads(conv["content"][0]["text"])
    assert conv_data["total_messages"] == 2
    assert "zero-dependency stdio MCP server" in conv_data["messages"][0]["text"]

    # memory_search
    searched = server.handle_message({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "memory_search", "arguments": {"query": "stdio MCP server"}},
    })["result"]
    search_data = json.loads(searched["content"][0]["text"])
    assert len(search_data["results"]) >= 1
    assert any("zero-dependency stdio MCP server" in r["text"] for r in search_data["results"])

    # build_handoff
    handoff = server.handle_message({
        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
        "params": {"name": "build_handoff", "arguments": {"target": "codex", "task": "stdio MCP server"}},
    })["result"]
    assert handoff["isError"] is False
    assert "# AegisRoute context handoff" in handoff["content"][0]["text"]

    # explain_route
    route = server.handle_message({
        "jsonrpc": "2.0", "id": 8, "method": "tools/call",
        "params": {"name": "explain_route", "arguments": {"domain": "api.openai.com"}},
    })["result"]
    route_data = json.loads(route["content"][0]["text"])
    assert route_data["configured"] is True and route_data["action"] == "PROXY"

    # check_proxy against real local listener
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    try:
        port = sock.getsockname()[1]
        pcheck = server.handle_message({
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "check_proxy", "arguments": {"proxy_url": f"http://127.0.0.1:{port}"}},
        })["result"]
        pdata = json.loads(pcheck["content"][0]["text"])
        assert pdata["reachable"] is True and pdata["status"] == "reachable"
    finally:
        sock.close()

    # resources/list & resources/read
    res_list = server.handle_message({"jsonrpc": "2.0", "id": 10, "method": "resources/list"})["result"]["resources"]
    assert len(res_list) == 2
    res_status = server.handle_message({
        "jsonrpc": "2.0", "id": 11, "method": "resources/read",
        "params": {"uri": "aegis://memory/status"},
    })["result"]["contents"][0]
    assert json.loads(res_status["text"])["conversations"] == 1


def test_mcp_stdio_supports_newline_and_content_length_framing(tmp_path: Path):
    store_path = tmp_path / "context.sqlite3"
    _seed(store_path)
    server = AegisMCPServer(store_path=store_path)

    # Newline-delimited JSON-RPC
    req_line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8") + b"\n"
    out_nl = io.BytesIO()
    assert server.serve_stdio(io.BytesIO(req_line), out_nl) == 0
    assert json.loads(out_nl.getvalue().decode("utf-8")) == {"jsonrpc": "2.0", "id": 1, "result": {}}

    # Content-Length framing
    body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8")
    framed = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
    out_cl = io.BytesIO()
    assert server.serve_stdio(io.BytesIO(framed), out_cl) == 0
    raw = out_cl.getvalue()
    assert raw.startswith(b"Content-Length:")
    _, payload = raw.split(b"\r\n\r\n", 1)
    parsed = json.loads(payload.decode("utf-8"))
    assert parsed["id"] == 2 and len(parsed["result"]["tools"]) >= 7


@pytest.fixture
def saved_handoff(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("AEGIS_DATA_DIR", str(data_dir))
    source = tmp_path / "source.sqlite3"
    _seed(source)
    meta = create_handoff_bundle(target="codex", task="MCP review", store=source)
    server = AegisMCPServer(store_path=tmp_path / "unused.sqlite3")
    return server, meta, data_dir / "handoffs"


def _call_saved_tool(server, name, arguments=None):
    return server.handle_message({
        "jsonrpc": "2.0", "id": 20, "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    })["result"]


def _bundle_snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_mcp_saved_handoffs_are_listed_read_and_never_written(saved_handoff):
    server, meta, root = saved_handoff
    before = _bundle_snapshot(root)
    definitions = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    definitions = {tool["name"]: tool for tool in definitions}
    assert definitions["handoff_list"]["inputSchema"]["properties"]["limit"]["maximum"] == 200
    assert definitions["handoff_read"]["inputSchema"]["required"] == ["handoff_id"]
    listed = _call_saved_tool(server, "handoff_list", {"limit": 1})
    assert listed["isError"] is False
    assert json.loads(listed["content"][0]["text"]) == [meta]
    read = _call_saved_tool(server, "handoff_read", {"handoff_id": meta["handoff_id"]})
    assert read["isError"] is False
    bundle = json.loads(read["content"][0]["text"])
    assert bundle["meta"] == meta
    assert bundle["content"] == Path(meta["markdown_path"]).read_text(encoding="utf-8")
    assert _bundle_snapshot(root) == before
    assert not server.store_path.exists()


def test_mcp_saved_handoff_list_empty_does_not_create_directories(tmp_path, monkeypatch):
    data = tmp_path / "absent-data"
    monkeypatch.setenv("AEGIS_DATA_DIR", str(data))
    server = AegisMCPServer(store_path=tmp_path / "unused.sqlite3")
    result = _call_saved_tool(server, "handoff_list")
    assert result["isError"] is False
    assert json.loads(result["content"][0]["text"]) == []
    assert not data.exists()
    assert not server.store_path.exists()


def test_mcp_saved_handoff_list_honors_limit_boundaries(saved_handoff):
    server, meta, root = saved_handoff
    other = create_handoff_bundle(target="claude", task="Review empty archive", store=server.store_path)
    before = _bundle_snapshot(root)
    expected = sorted([meta, other], key=lambda item: item["handoff_id"], reverse=True)
    for limit in (1, 200):
        result = _call_saved_tool(server, "handoff_list", {"limit": limit})
        assert result["isError"] is False
        assert json.loads(result["content"][0]["text"]) == expected[:limit]
    assert _bundle_snapshot(root) == before
    assert not server.store_path.exists()


@pytest.mark.parametrize("limit", [0, 201, True, "2", 1.5, None])
def test_mcp_saved_handoff_list_rejects_invalid_limits(saved_handoff, limit):
    server, _meta, root = saved_handoff
    before = _bundle_snapshot(root)
    result = _call_saved_tool(server, "handoff_list", {"limit": limit})
    assert result["isError"] is True
    assert "limit" in json.loads(result["content"][0]["text"])["error"]
    assert _bundle_snapshot(root) == before


@pytest.mark.parametrize("handoff_id", [None, "", " ", "not-a-handoff-id", 42])
def test_mcp_saved_handoff_read_rejects_invalid_ids(saved_handoff, handoff_id):
    server, _meta, root = saved_handoff
    before = _bundle_snapshot(root)
    result = _call_saved_tool(server, "handoff_read", {"handoff_id": handoff_id})
    assert result["isError"] is True
    error = json.loads(result["content"][0]["text"])["error"]
    assert error == ("Invalid handoff ID format" if isinstance(handoff_id, str) and handoff_id.strip()
                     else "handoff_id must be a non-empty string")
    assert _bundle_snapshot(root) == before


def test_mcp_saved_handoff_read_preserves_integrity_verification(saved_handoff):
    server, meta, root = saved_handoff
    Path(meta["markdown_path"]).write_text("changed fixture", encoding="utf-8")
    before = _bundle_snapshot(root)
    result = _call_saved_tool(server, "handoff_read", {"handoff_id": meta["handoff_id"]})
    assert result["isError"] is True
    assert "SHA-256" in json.loads(result["content"][0]["text"])["error"]
    assert _bundle_snapshot(root) == before


def test_mcp_saved_handoff_read_missing_bundle_returns_tool_error(saved_handoff):
    server, _meta, root = saved_handoff
    before = _bundle_snapshot(root)
    result = _call_saved_tool(server, "handoff_read", {"handoff_id": "20000101T000000Z-00000000"})
    assert result["isError"] is True
    assert "not found" in json.loads(result["content"][0]["text"])["error"]
    assert _bundle_snapshot(root) == before


@pytest.mark.parametrize("name, helper, arguments, message", [
    ("handoff_list", "list_handoff_bundles", {}, "Unable to list saved handoff bundles"),
    ("handoff_read", "read_handoff_bundle", {"handoff_id": "20000101T000000Z-00000000"}, "Unable to read saved handoff bundle"),
])
def test_mcp_saved_handoff_io_errors_are_clean(saved_handoff, monkeypatch, name, helper, arguments, message):
    server, _meta, _root = saved_handoff
    def unreadable(*args, **kwargs):
        raise OSError("fixture detail must not be returned")
    monkeypatch.setattr(mcp_server, helper, unreadable)
    result = _call_saved_tool(server, name, arguments)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"]) == {"error": message}


@pytest.mark.parametrize("name, leaf", [
    ("handoff_list", ""), ("handoff_list", "meta.json"),
    ("handoff_read", "meta.json"), ("handoff_read", "handoff.md"),
])
def test_mcp_saved_handoffs_respect_path_guard_before_reading(saved_handoff, monkeypatch, name, leaf):
    server, meta, root = saved_handoff
    rejected = root / meta["handoff_id"]
    if leaf:
        rejected = rejected / leaf
    original = saved_handoffs.checked_path
    checked = []
    def guard(path):
        checked.append(path)
        if path == rejected:
            raise ContextError("Refused fixture path")
        return original(path)
    monkeypatch.setattr(saved_handoffs, "checked_path", guard)
    before = _bundle_snapshot(root)
    result = _call_saved_tool(server, name, {"handoff_id": meta["handoff_id"]})
    assert rejected in checked
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"]) == {"error": "Refused fixture path"}
    assert _bundle_snapshot(root) == before


@pytest.mark.parametrize("metadata", [[], None, "invalid", 42, True, {}])
def test_mcp_saved_handoff_bad_metadata_does_not_end_stdio(saved_handoff, metadata):
    server, meta, root = saved_handoff
    (root / meta["handoff_id"] / "meta.json").write_text(json.dumps(metadata), encoding="utf-8")
    before = _bundle_snapshot(root)
    request = {"jsonrpc": "2.0", "id": 30, "method": "tools/call",
               "params": {"name": "handoff_read", "arguments": {"handoff_id": meta["handoff_id"]}}}
    next_request = {"jsonrpc": "2.0", "id": 31, "method": "tools/list"}
    incoming = io.BytesIO((json.dumps(request) + "\n" + json.dumps(next_request) + "\n").encode())
    outgoing = io.BytesIO()
    assert server.serve_stdio(incoming, outgoing) == 0
    first, second = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert first["id"] == 30 and first["result"]["isError"] is True
    assert "metadata" in first["result"]["content"][0]["text"]
    assert second["id"] == 31 and second["result"]["tools"]
    assert _bundle_snapshot(root) == before


@pytest.mark.parametrize("framing", ["newline", "content-length"])
def test_mcp_saved_handoff_tools_over_stdio(saved_handoff, framing):
    server, meta, root = saved_handoff
    before = _bundle_snapshot(root)
    calls = [("handoff_list", {}), ("handoff_read", {"handoff_id": meta["handoff_id"]})]
    for name, arguments in calls:
        body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                           "params": {"name": name, "arguments": arguments}}).encode("utf-8")
        request = body + b"\n" if framing == "newline" else f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        output = io.BytesIO()
        assert server.serve_stdio(io.BytesIO(request), output) == 0
        raw = output.getvalue()
        if framing == "content-length":
            header, raw = raw.split(b"\r\n\r\n", 1)
            assert header == f"Content-Length: {len(raw)}".encode("ascii")
        response = json.loads(raw)
        assert response["id"] == 7
        assert response["result"]["isError"] is False
        payload = json.loads(response["result"]["content"][0]["text"])
        assert payload == [meta] if name == "handoff_list" else payload["meta"] == meta
    assert _bundle_snapshot(root) == before


def test_mcp_print_config_codex_toml_and_optional_flags(tmp_path: Path):
    store = tmp_path / "memory.sqlite3"
    policy = tmp_path / "policies.yaml"

    toml_bare = render_mcp_client_config("codex", executable="/opt/venv/bin/aegis-mcp")
    parsed_bare = tomllib.loads(toml_bare)
    assert parsed_bare == {
        "mcp_servers": {
            "aegis-route": {
                "command": "/opt/venv/bin/aegis-mcp",
                "args": [],
            }
        }
    }

    toml_full = render_mcp_client_config(
        "codex",
        store_path=store,
        config_path=policy,
        server_name="local_memory",
        executable=r"C:\Tools\Aegis Route\aegis-mcp.exe",
    )
    parsed_full = tomllib.loads(toml_full)
    assert parsed_full["mcp_servers"]["local_memory"]["command"] == r"C:\Tools\Aegis Route\aegis-mcp.exe"
    assert parsed_full["mcp_servers"]["local_memory"]["args"] == [
        "--store",
        str(store),
        "--config",
        str(policy),
    ]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("client", ["claude-code", "cursor", "generic"])
def test_mcp_print_config_json_clients_and_cli_read_only(tmp_path: Path, client: str):
    store = tmp_path / "nonexistent.sqlite3"
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["mcp", "print-config", "--client", client, "--store", str(store)],
    )
    assert result.exit_code == 0
    parsed = json.loads(result.stdout)
    entry = parsed["mcpServers"]["aegis-route"]
    assert isinstance(entry["command"], str) and entry["command"]
    assert entry["args"][-2:] == ["--store", str(store)]
    # Strictly read-only: must not create the nonexistent store or any other files
    assert list(tmp_path.iterdir()) == []


def test_mcp_resolve_command_falls_back_to_python_module(monkeypatch, tmp_path: Path):
    fake_python = tmp_path / "python"
    fake_python.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    command, args = resolve_mcp_command(store_path=tmp_path / "s.sqlite3")
    assert command == str(fake_python)
    assert args == ["-m", "aegis.mcp.server", "--store", str(tmp_path / "s.sqlite3")]


def test_mcp_print_config_rejects_invalid_client_or_name():
    runner = CliRunner()
    bad_client = runner.invoke(app, ["mcp", "print-config", "--client", "unknown"])
    assert bad_client.exit_code == 2

    bad_name = runner.invoke(app, ["mcp", "print-config", "--client", "codex", "--name", "bad name!"])
    assert bad_name.exit_code == 2

