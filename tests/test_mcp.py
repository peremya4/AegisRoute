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
from aegis.orchestration.handoff import create_handoff_bundle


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
    assert {(r["uri"], r["mimeType"]) for r in res_list} >= {
        ("aegis://memory/status", "application/json"),
        ("aegis://memory/conversations", "application/json"),
        ("aegis://handoffs/list", "application/json"),
    }
    res_status = server.handle_message({
        "jsonrpc": "2.0", "id": 11, "method": "resources/read",
        "params": {"uri": "aegis://memory/status"},
    })["result"]["contents"][0]
    assert json.loads(res_status["text"])["conversations"] == 1


def test_mcp_handoff_list_resource(tmp_path: Path):
    handoffs_dir = tmp_path / "handoffs"
    server = AegisMCPServer(store_path=tmp_path / "unused.sqlite3", handoffs_dir=handoffs_dir)
    uri = "aegis://handoffs/list"

    def read_index():
        result = server.handle_message({
            "jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": uri},
        })
        assert "error" not in result, result
        (entry,) = result["result"]["contents"]
        assert entry["uri"] == uri and entry["mimeType"] == "application/json"
        return json.loads(entry["text"])

    assert read_index() == {"handoffs": [], "count": 0}
    assert not handoffs_dir.exists()

    # Fixed IDs put the fixtures in a deterministic order, even within the same second.
    metadata = []
    for i in range(51):
        hid = f"20261214T101500Z-{i:08x}"
        directory = handoffs_dir / hid
        directory.mkdir(parents=True)
        meta = {"handoff_id": hid, "target": "codex"}
        (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        metadata.append(meta)
    assert read_index() == {"handoffs": list(reversed(metadata[1:])), "count": 50}
    assert not server.store_path.exists()


def test_mcp_handoff_list_resource_scan_failure(tmp_path: Path, monkeypatch):
    handoffs_dir = tmp_path / "handoffs"
    handoffs_dir.mkdir()
    server = AegisMCPServer(store_path=tmp_path / "unused.sqlite3", handoffs_dir=handoffs_dir)

    def deny_scan(path):
        raise PermissionError(f"Access denied: {path}")

    monkeypatch.setattr(Path, "iterdir", deny_scan)
    response = server.handle_message({
        "jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "aegis://handoffs/list"},
    })
    assert response["error"]["message"] == "Could not list local handoff bundles"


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


def test_mcp_handoff_list_and_read_verify_sha256_and_stay_read_only(tmp_path: Path):
    store_path = tmp_path / "context.sqlite3"
    _seed(store_path)
    handoffs_dir = tmp_path / "handoffs"
    server = AegisMCPServer(store_path=store_path, handoffs_dir=handoffs_dir)

    tools = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert {"handoff_list", "handoff_read"} <= tool_names

    # Listing when directory does not exist yet must succeed and must not create it.
    empty = server.handle_message({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "handoff_list", "arguments": {}},
    })["result"]
    assert empty["isError"] is False
    assert json.loads(empty["content"][0]["text"]) == {"handoffs": [], "count": 0}
    assert not handoffs_dir.exists()

    # Persist two local bundles and verify list + limit + read.
    first = create_handoff_bundle(
        target="codex",
        task="stdio MCP server",
        store=store_path,
        handoffs_dir=handoffs_dir,
    )
    second = create_handoff_bundle(
        target="claude",
        task="memory_search",
        store=store_path,
        handoffs_dir=handoffs_dir,
    )

    listed = server.handle_message({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "handoff_list", "arguments": {"limit": 1}},
    })["result"]
    assert listed["isError"] is False
    listed_data = json.loads(listed["content"][0]["text"])
    assert listed_data["count"] == 1
    assert listed_data["handoffs"][0]["handoff_id"] in {first["handoff_id"], second["handoff_id"]}

    listed_all = server.handle_message({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "handoff_list", "arguments": {"limit": 20}},
    })["result"]
    all_ids = {item["handoff_id"] for item in json.loads(listed_all["content"][0]["text"])["handoffs"]}
    assert all_ids == {first["handoff_id"], second["handoff_id"]}

    # Read verified bundle over stdio framing (newline-delimited JSON-RPC).
    req = json.dumps({
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "handoff_read", "arguments": {"handoff_id": first["handoff_id"]}},
    }).encode("utf-8") + b"\n"
    out = io.BytesIO()
    assert server.serve_stdio(io.BytesIO(req), out) == 0
    resp = json.loads(out.getvalue().decode("utf-8"))["result"]
    assert resp["isError"] is False
    bundle = json.loads(resp["content"][0]["text"])
    assert bundle["meta"]["handoff_id"] == first["handoff_id"]
    assert bundle["meta"]["sha256"] == first["sha256"]
    assert "# AegisRoute context handoff" in bundle["content"]

    # Tampering with handoff.md must fail SHA-256 verification cleanly.
    tampered_path = Path(first["markdown_path"])
    tampered_path.write_text("tampered content", encoding="utf-8")
    tampered_res = server.handle_message({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": "handoff_read", "arguments": {"handoff_id": first["handoff_id"]}},
    })["result"]
    assert tampered_res["isError"] is True
    assert "SHA-256" in json.loads(tampered_res["content"][0]["text"])["error"]

    # Path traversal, invalid IDs, missing bundle, and invalid limits must return isError=True.
    for bad_id in ("../secret", "..\\secret", "not-a-valid-id", "", "20261214T101500Z-00000000"):
        err_res = server.handle_message({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "handoff_read", "arguments": {"handoff_id": bad_id}},
        })["result"]
        assert err_res["isError"] is True

    for bad_limit in (0, 201, True, "5"):
        err_limit = server.handle_message({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "handoff_list", "arguments": {"limit": bad_limit}},
        })["result"]
        assert err_limit["isError"] is True


