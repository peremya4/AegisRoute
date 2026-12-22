"""Zero-dependency Model Context Protocol (MCP) JSON-RPC 2.0 server over stdio.

Connects AegisRoute's local-first AI conversation archive, cross-agent handoff
generator, and optional routing/proxy inspector directly to MCP-compatible clients
(Codex, Claude Code, Claude Desktop, Cursor, Antigravity, etc.).

All exposed tools are strictly local and read-only (no outbound provider requests,
no shell execution, no mutation of the local SQLite store).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any, BinaryIO

from aegis import __version__
from aegis.config.loader import ConfigError, load_policy
from aegis.context.safety import ContextError
from aegis.context.store import SQLiteStore, default_store
from aegis.context.transfer import handoff as build_handoff_markdown
from aegis.orchestration.handoff import list_handoff_bundles, read_handoff_bundle
from aegis.proxy.client import check_proxy_reachable
from aegis.routing.engine import explain as explain_domain

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "aegis-route", "version": __version__}
SUPPORTED_MCP_CLIENTS = ("codex", "claude-code", "cursor", "generic")
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "memory_search",
        "description": "Search local AI conversation memory (Codex, Claude Code, Claude Desktop, official exports, repo docs) using offline SQLite FTS5 with provenance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search terms or question"},
                "project": {"type": "string", "description": "Optional project label filter"},
                "topic": {"type": "string", "description": "Optional topic filter"},
                "provider": {"type": "string", "description": "Optional provider filter (e.g. openai, anthropic)"},
                "workspace": {"type": "string", "description": "Optional exact recorded origin workspace path"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
                "budget": {"type": "integer", "minimum": 256, "maximum": 100000, "default": 12000},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_list_conversations",
        "description": "List recent conversations stored in the local AegisRoute archive with provider, title, message count, and local IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "Optional provider filter"},
                "project": {"type": "string", "description": "Optional project label filter"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 25},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
            },
        },
    },
    {
        "name": "memory_get_conversation",
        "description": "Read messages from a specific locally archived conversation by its conversation_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Exact local conversation_id from memory_search or memory_list_conversations"},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                "max_chars": {"type": "integer", "minimum": 256, "maximum": 200000, "default": 40000},
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "memory_status",
        "description": "Return summary statistics for the local AegisRoute context archive (conversation/message counts, providers, sources).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "build_handoff",
        "description": "Assemble a bounded, provenance-backed Markdown handoff brief from local memory for continuing work in another agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["codex", "claude", "chatgpt", "generic"], "default": "generic"},
                "task": {"type": "string", "description": "Task description used to retrieve relevant context"},
                "topic": {"type": "string", "description": "Optional topic filter"},
                "project": {"type": "string", "description": "Optional project label filter"},
                "provider": {"type": "string", "description": "Optional source provider filter"},
                "budget": {"type": "integer", "minimum": 256, "maximum": 100000, "default": 12000},
            },
        },
    },
    {
        "name": "handoff_list",
        "description": "List locally saved cross-agent handoff bundles with metadata and SHA-256 checksums (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
        },
    },
    {
        "name": "handoff_read",
        "description": "Verify SHA-256 integrity and read a locally saved cross-agent handoff bundle by its handoff_id (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handoff_id": {
                    "type": "string",
                    "description": "Exact handoff_id returned by handoff_list (e.g. 20261214T101500Z-a1b2c3d4)",
                },
            },
            "required": ["handoff_id"],
        },
    },
    {
        "name": "explain_route",
        "description": "Deterministically evaluate a domain against the optional local routing policy (no DNS lookups or network requests).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": "Hostname to evaluate (e.g. api.openai.com)"},
            },
            "required": ["domain"],
        },
    },
    {
        "name": "check_proxy",
        "description": "Check local TCP reachability of an optional external proxy URL (or the proxy configured in policies.yaml). Makes zero external internet requests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "proxy_url": {"type": "string", "description": "Optional explicit HTTP/HTTPS/SOCKS5 proxy URL"},
            },
        },
    },
]

RESOURCE_DEFINITIONS: list[dict[str, Any]] = [
    {
        "uri": "aegis://memory/status",
        "name": "AegisRoute Archive Status",
        "description": "Live JSON summary of the local SQLite AI conversation memory archive.",
        "mimeType": "application/json",
    },
    {
        "uri": "aegis://memory/conversations",
        "name": "Recent Archived Conversations",
        "description": "Index of the 50 most recently updated conversations in local memory.",
        "mimeType": "application/json",
    },
    {
        "uri": "aegis://handoffs/list",
        "name": "Saved Handoff Bundles",
        "description": "Metadata for up to 50 locally saved handoff bundles.",
        "mimeType": "application/json",
    },
]


class AegisMCPServer:
    """In-process and stdio JSON-RPC 2.0 handler for AegisRoute MCP tools and resources."""

    def __init__(
        self,
        *,
        store_path: Path | None = None,
        config_path: Path | None = None,
        handoffs_dir: Path | None = None,
    ):
        self.store_path = store_path or default_store()
        self.config_path = config_path
        self.handoffs_dir = handoffs_dir

    def _store(self) -> SQLiteStore:
        return SQLiteStore(self.store_path)

    def _load_optional_policy(self):
        path = self.config_path
        if path is None:
            candidate = Path("config/policies.yaml")
            if candidate.is_file():
                path = candidate
            else:
                return None
        return load_policy(path)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}
        if not isinstance(args, dict):
            return self._tool_error("Tool arguments must be a JSON object")

        try:
            if name == "memory_search":
                query = args.get("query")
                if not isinstance(query, str) or not query.strip():
                    return self._tool_error("query must be a non-empty string")
                result = self._store().query(
                    query,
                    project=args.get("project"),
                    topic=args.get("topic"),
                    provider=args.get("provider"),
                    workspace=args.get("workspace"),
                    limit=int(args.get("limit", 8)),
                    budget=int(args.get("budget", 12_000)),
                )
                return self._tool_json(result)

            if name == "memory_list_conversations":
                result = self._store().list_conversations(
                    provider=args.get("provider"),
                    project=args.get("project"),
                    limit=int(args.get("limit", 25)),
                    offset=int(args.get("offset", 0)),
                )
                return self._tool_json(result)

            if name == "memory_get_conversation":
                cid = args.get("conversation_id")
                if not isinstance(cid, str) or not cid.strip():
                    return self._tool_error("conversation_id is required")
                result = self._store().get_conversation(
                    cid,
                    offset=int(args.get("offset", 0)),
                    limit=int(args.get("limit", 50)),
                    max_chars=int(args.get("max_chars", 40_000)),
                )
                return self._tool_json(result)

            if name == "memory_status":
                return self._tool_json(self._store().status())

            if name == "build_handoff":
                target = str(args.get("target", "generic"))
                if target not in {"codex", "claude", "chatgpt", "generic"}:
                    return self._tool_error("Unsupported target; expected codex, claude, chatgpt, or generic")
                markdown = build_handoff_markdown(
                    self._store(),
                    target,
                    task=args.get("task"),
                    topic=args.get("topic"),
                    project=args.get("project"),
                    provider=args.get("provider"),
                    budget=int(args.get("budget", 12_000)),
                )
                return {"content": [{"type": "text", "text": markdown}], "isError": False}

            if name == "handoff_list":
                raw_limit = args.get("limit", 20)
                if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
                    return self._tool_error("limit must be an integer between 1 and 200")
                bundles = list_handoff_bundles(handoffs_dir=self.handoffs_dir, limit=raw_limit)
                return self._tool_json({"handoffs": bundles, "count": len(bundles)})

            if name == "handoff_read":
                hid = args.get("handoff_id")
                if not isinstance(hid, str) or not hid.strip():
                    return self._tool_error("handoff_id is required")
                bundle = read_handoff_bundle(hid.strip(), handoffs_dir=self.handoffs_dir)
                return self._tool_json(bundle)

            if name == "explain_route":
                domain = args.get("domain")
                if not isinstance(domain, str) or not domain.strip():
                    return self._tool_error("domain must be a non-empty hostname")
                policy = self._load_optional_policy()
                if policy is None:
                    return self._tool_json({
                        "configured": False,
                        "domain": domain,
                        "action": "SYSTEM",
                        "detail": "No local routing policy configured; direct/system routing applies.",
                    })
                decision = explain_domain(policy, domain)
                return self._tool_json({"configured": True, **decision.model_dump(mode="json")})

            if name == "check_proxy":
                explicit = args.get("proxy_url")
                url = explicit if isinstance(explicit, str) and explicit.strip() else None
                if url is None:
                    policy = self._load_optional_policy()
                    if policy is not None:
                        url = policy.policy.proxy.url or policy.policy.diagnostics.http_proxy_url
                result = check_proxy_reachable(url)
                return self._tool_json(result.to_dict())

            return self._tool_error(f"Unknown tool: {name}")
        except (ContextError, ConfigError, ValueError, TypeError) as exc:
            return self._tool_error(str(exc))

    def read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "aegis://memory/status":
            payload = json.dumps(self._store().status(), ensure_ascii=False, indent=2)
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": payload}]}
        if uri == "aegis://memory/conversations":
            payload = json.dumps(self._store().list_conversations(limit=50), ensure_ascii=False, indent=2)
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": payload}]}
        if uri == "aegis://handoffs/list":
            try:
                bundles = list_handoff_bundles(handoffs_dir=self.handoffs_dir, limit=50)
            except OSError:
                raise ContextError("Could not list local handoff bundles") from None
            payload = json.dumps({"handoffs": bundles, "count": len(bundles)}, ensure_ascii=False, indent=2)
            return {"contents": [{"uri": uri, "mimeType": "application/json", "text": payload}]}
        raise ValueError(f"Unknown resource URI: {uri}")

    @staticmethod
    def _tool_json(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "isError": False,
        }

    @staticmethod
    def _tool_error(message: str) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps({"error": message}, ensure_ascii=False)}],
            "isError": True,
        }

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._rpc_error(None, -32600, "Invalid Request")

        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        # Notifications have no id and require no response.
        if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return self._rpc_ok(req_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": SERVER_INFO,
            })
        if method == "ping":
            return self._rpc_ok(req_id, {})
        if method == "tools/list":
            return self._rpc_ok(req_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str):
                return self._rpc_error(req_id, -32602, "Missing tool name")
            return self._rpc_ok(req_id, self.call_tool(tool_name, params.get("arguments")))
        if method == "resources/list":
            return self._rpc_ok(req_id, {"resources": RESOURCE_DEFINITIONS})
        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str):
                return self._rpc_error(req_id, -32602, "Missing resource uri")
            try:
                return self._rpc_ok(req_id, self.read_resource(uri))
            except (ValueError, ContextError) as exc:
                return self._rpc_error(req_id, -32602, str(exc))
        return self._rpc_error(req_id, -32601, f"Method not found: {method}")

    @staticmethod
    def _rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve_stdio(self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
        """Serve MCP JSON-RPC 2.0 over stdio (supports newline-delimited JSON and Content-Length framing)."""
        in_stream = stdin or sys.stdin.buffer
        out_stream = stdout or sys.stdout.buffer

        while True:
            line = in_stream.readline()
            if not line:
                return 0
            stripped = line.strip()
            if not stripped:
                continue

            use_content_length = stripped.lower().startswith(b"content-length:")
            if use_content_length:
                try:
                    length = int(stripped.split(b":", 1)[1].strip())
                except ValueError:
                    self._write_frame(out_stream, self._rpc_error(None, -32700, "Invalid Content-Length"), True)
                    continue
                # Consume remaining headers until blank line
                while True:
                    hdr = in_stream.readline()
                    if not hdr or hdr in (b"\r\n", b"\n"):
                        break
                raw_payload = in_stream.read(length)
            else:
                raw_payload = stripped

            try:
                request = json.loads(raw_payload.decode("utf-8"))
            except (UnicodeError, ValueError):
                self._write_frame(out_stream, self._rpc_error(None, -32700, "Parse error"), use_content_length)
                continue

            response = self.handle_message(request)
            if response is not None:
                self._write_frame(out_stream, response, use_content_length)

    @staticmethod
    def _write_frame(stream: BinaryIO, payload: dict[str, Any], content_length: bool) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if content_length:
            stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
        else:
            stream.write(encoded + b"\n")
        stream.flush()


def resolve_mcp_command(
    *,
    store_path: Path | None = None,
    config_path: Path | None = None,
    executable: str | None = None,
) -> tuple[str, list[str]]:
    """Resolve the command and argv list used by MCP clients to launch AegisRoute."""
    if executable is not None:
        command = executable
        args: list[str] = []
    else:
        entry_name = "aegis-mcp.exe" if os.name == "nt" else "aegis-mcp"
        sibling = Path(sys.executable).with_name(entry_name)
        scripts_sibling = Path(sys.executable).parent / ("Scripts" if os.name == "nt" else "bin") / entry_name
        discovered: str | None = None
        for candidate in (sibling, scripts_sibling):
            if candidate.is_file():
                discovered = str(candidate)
                break
        if discovered is None:
            discovered = shutil.which("aegis-mcp")
        if discovered:
            command = discovered
            args = []
        else:
            command = sys.executable
            args = ["-m", "aegis.mcp.server"]

    if store_path is not None:
        args.extend(["--store", str(store_path)])
    if config_path is not None:
        args.extend(["--config", str(config_path)])
    return command, args


def render_mcp_client_config(
    client: str = "generic",
    *,
    store_path: Path | None = None,
    config_path: Path | None = None,
    server_name: str = "aegis-route",
    executable: str | None = None,
) -> str:
    """Render a read-only MCP client snippet (TOML for Codex, JSON for Claude Code/Cursor/generic)."""
    normalized_client = client.strip().lower()
    if normalized_client not in SUPPORTED_MCP_CLIENTS:
        allowed = ", ".join(SUPPORTED_MCP_CLIENTS)
        raise ValueError(f"Unsupported MCP client {client!r}; expected one of: {allowed}")
    if not _SERVER_NAME_RE.fullmatch(server_name):
        raise ValueError("Server name must be 1-64 characters of letters, digits, '-' or '_'")

    command, args = resolve_mcp_command(
        store_path=store_path,
        config_path=config_path,
        executable=executable,
    )
    if normalized_client == "codex":
        formatted_args = ", ".join(json.dumps(item, ensure_ascii=False) for item in args)
        return (
            f"[mcp_servers.{server_name}]\n"
            f"command = {json.dumps(command, ensure_ascii=False)}\n"
            f"args = [{formatted_args}]\n"
        )

    payload = {
        "mcpServers": {
            server_name: {
                "command": command,
                "args": args,
            }
        }
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the AegisRoute MCP server over stdio.")
    parser.add_argument("--store", type=Path, default=None, help="Path to local SQLite context store")
    parser.add_argument("--config", type=Path, default=None, help="Optional path to policies.yaml")
    args = parser.parse_args(argv)
    server = AegisMCPServer(store_path=args.store, config_path=args.config)
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
