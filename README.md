# AegisRoute

Local-first conversation memory, cross-agent handoff, Model Context Protocol (MCP) server, and optional standard proxy configuration for AI coding agents.

[![CI](https://github.com/peremya4/AegisRoute/actions/workflows/ci.yml/badge.svg)](https://github.com/peremya4/AegisRoute/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/aegis-route.svg)](https://pypi.org/project/aegis-route/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)

Engineers working across multiple AI coding tools (**Codex**, **Claude Code**, **Claude Desktop**, and MCP-enabled IDEs) often lose continuity between sessions and spend time manually copying prior context from one agent to another.

AegisRoute indexes your local agent transcripts and official exports incrementally into a single offline SQLite FTS5 archive, serves that memory back to any agent over a zero-dependency stdio **MCP server**, builds SHA-256 verified **handoff briefs**, and optionally manages standard `HTTP_PROXY`/`SOCKS5` environment variables for corporate or local developer proxies.

---

## Core Capabilities

| Layer | What It Does | Dependencies / Scope |
|---|---|---|
| **Local Context Capture** (`aegis context`) | Incrementally indexes official local transcripts (Codex CLI/Desktop rollouts, Claude Code transcripts, Claude Desktop local sessions), user-downloaded ZIP exports, Git-tracked repo docs, and optional SSH remote dev-host sessions into SQLite + FTS5. | 100% local, read-only on sources, zero SaaS or LLM required. |
| **Cross-Agent Handoff & Orchestration** (`aegis handoff`, `aegis agent`) | Searches local history offline with full provenance, creates SHA-256 verified handoff bundles, and previews/runs declarative agent profiles (`--apply` to execute). | Zero vendor lock-in; never transmits context automatically. |
| **Built-in MCP Server** (`aegis-mcp` / `aegis mcp serve`) | Pure Python stdlib JSON-RPC 2.0 MCP server exposing `memory_search`, `memory_list_conversations`, `memory_get_conversation`, `memory_status`, `build_handoff`, `handoff_list`, `handoff_read`, `explain_route`, and `check_proxy`. | Zero extra runtime dependencies; works with Codex, Claude Code, Cursor, etc. |
| **Backups & Encryption** (`aegis snapshot`, `aegis context backup*`) | Portable verified JSON snapshots, consistent SQLite WAL backups, and streaming AES-256-GCM `.aegisenc` encrypted backups (`[crypto]` extra). | Cross-platform (Windows DPAPI or POSIX `0600` key file). |
| **Optional Standard Proxy Support** (`aegis proxy`, `aegis route`, `aegis doctor`) | Optional standard `HTTP`/`HTTPS`/`SOCKS5`/`SOCKS5H` proxy validation, local TCP reachability preflight, `HTTP_PROXY`/`NO_PROXY` injection for corporate/dev proxies, and deterministic offline domain routing rules. | **Strictly optional.** Runs completely direct out of the box with no proxy configured. |

---

## Architecture

```text
  Codex CLI / Desktop local rollouts ────┐
  Claude Code / Desktop local JSONL ─────┼──► Incremental Capture (read-only)
  Official user-downloaded ZIP exports ──┤           │
  Git repo docs / optional SSH dev host ─┘           ▼
                                         Secret Redaction & Validation
                                                     │
                                                     ▼
                                       Local SQLite + FTS5 Archive
                                     (conversations, revisions, artifacts)
                                          │          │          │
                      ┌───────────────────┘          │          └──────────────────┐
                      ▼                              ▼                             ▼
           Stdlib MCP Server              Cross-Agent Handoffs &             Snapshots &
       (`aegis-mcp` over stdio)         Declarative Agent Profiles       AES-256-GCM Backups
      Codex · Claude Code · IDEs             (`aegis agent`)            (`aegis snapshot/backup`)
                                                     │
                                                     ▼ (strictly optional)
                                     Standard External Proxy & Policy
                                    HTTP/SOCKS5 env · TCP check · Explain
```

---

## 60-Second Quickstart

Requires **Python 3.12+**.

Install from [PyPI](https://pypi.org/project/aegis-route/):

```bash
pip install aegis-route
# Optional streaming AES-256-GCM encrypted backup support:
pip install "aegis-route[crypto]"
```

Or install from source for development:

```bash
git clone https://github.com/peremya4/AegisRoute.git
cd AegisRoute
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -e ".[dev]"
```

### 1. Index local sessions and search offline

```bash
# One-shot incremental sync from local Codex or Claude Code transcripts
aegis context sync codex
aegis context sync claude-code

# Or ingest local Markdown/JSON notes or Git-tracked repository docs
aegis context ingest README.md --source local-notes
aegis context ingest . --adapter project --source my-repo

# Check archive stats and search offline (zero network requests)
aegis context status
aegis context query "storage architecture" --limit 5
aegis context conversations --limit 10
```

Example output (`aegis context ingest` + `aegis route explain` + `aegis-mcp`):

```json
{"created": 1, "updated": 0, "unchanged": 0}
{"domain": "v1.api.example.com", "action": "PROXY", "rule_id": "example-api", "matched_pattern": ".api.example.com", "priority": 100}
{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05", "serverInfo": {"name": "aegis-route", "version": "0.2.1"}}}
```

### 2. Generate a cross-agent handoff brief

```bash
# Assemble a bounded, provenance-backed Markdown brief for another agent
aegis handoff claude --task "Continue refactoring the storage layer" --budget 12000

# Or persist a checksummed local handoff bundle
aegis agent handoff-create codex --task "Review MCP error handling" --json
aegis agent handoffs
```

For scripting, `aegis version --json` prints the AegisRoute and Python versions.
Add `--json` to `aegis handoff` for the Markdown content, target, character
count, and resolved output path (or `null` without `--output`). It still only
builds a local handoff; it does not send it to another agent.

### 3. Connect AegisRoute to Codex or Claude Code via MCP

Generate a ready-to-paste client snippet (read-only; prints to stdout without touching config files):

```bash
aegis mcp print-config --client codex        # TOML for ~/.codex/config.toml
aegis mcp print-config --client claude-code  # JSON for Claude Code / Cursor / generic clients
```

```json
{
  "mcpServers": {
    "aegis-route": {
      "command": "aegis-mcp",
      "args": []
    }
  }
}
```

Once connected, any MCP-capable agent can call `memory_search`, `memory_list_conversations`, `memory_get_conversation`, `build_handoff`, `handoff_list`, `handoff_read`, `memory_status`, `explain_route`, and `check_proxy` locally.

### 4. Background capture supervision (optional)

```bash
# Preview background watcher supervision (no changes made without --apply)
aegis context capture autostart enable
aegis context capture autostart enable --apply
aegis status
```

### 5. Optional corporate / external proxy support

AegisRoute runs **direct by default**. If your development environment uses an HTTP or SOCKS5 proxy, configure it explicitly without hardcoding credentials:

```bash
cp config/policies.example.yaml config/policies.yaml
cp config/agents.example.yaml config/agents.yaml

aegis --config config/policies.example.yaml config validate
aegis --config config/policies.example.yaml route explain v1.api.example.com
aegis proxy check --url http://127.0.0.1:8080
aegis agent run codex --agents config/agents.example.yaml --task "Fix flaky tests" --proxy-url http://127.0.0.1:8080
```

> `aegis agent run` previews the resolved command, workspace, optional proxy reachability, and attached handoff file by default. Pass `--apply` to execute.

---

## Security & Non-Goals

- **Read-only on source transcripts:** AegisRoute never modifies Codex, Claude Code, or other client files, and rejects symlink/reparse path traversal.
- **No credential extraction or web scraping:** Cookies, browser databases, `auth.json`, and API keys are never read. Best-effort redaction replaces recognized token patterns with `[REDACTED_AUTH]` before SQLite ingestion.
- **No VPN, firewall, or browser anti-detect code:** AegisRoute never bundles VPN clients, TUN/firewall drivers, or browser fingerprint/timezone overrides.
- **Encrypted backups:** The local working SQLite store is plaintext on disk (`~/.aegisroute/context/context.sqlite3` on Windows, `~/.local/share/AegisRoute/context/context.sqlite3` on Linux/macOS; override with `AEGIS_DATA_DIR`). For off-device archival, use streaming AES-256-GCM via `aegis context backup-encrypted` (`pip install "aegis-route[crypto]"`).

See [SECURITY.md](SECURITY.md) for the full threat model and vulnerability reporting process.

---

## Documentation

- [Architecture & Module Boundaries](docs/ARCHITECTURE.md)
- [MCP Server & Multi-Agent Orchestration](docs/MCP_ORCHESTRATION.md)
- [Optional External Proxy & Routing Policy](docs/PROXY_INTEGRATION.md)
- [Backups, Snapshots & Encryption](docs/BACKUP_AND_SECURITY.md)
- [Contributing Guide](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)

---

## Development & Tests

```bash
pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning
```

## License

[MIT](LICENSE)
