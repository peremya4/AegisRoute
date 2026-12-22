# MCP Server & Multi-Agent Orchestration

AegisRoute bridges separate AI coding sessions (**Codex**, **Claude Code**, **Claude Desktop**, and MCP-enabled IDEs) through two complementary interfaces: a built-in **MCP server** for interactive recall and **declarative agent profiles + handoff bundles** for structured session transitions.

---

## 1. Built-in Stdio MCP Server (`aegis-mcp`)

The MCP server runs purely on the Python standard library (`src/aegis/mcp/server.py`) with zero external server daemons and zero outbound provider calls.

### Running manually

```bash
aegis-mcp
# or via the main CLI:
aegis mcp serve --store /path/to/context.sqlite3 --config config/policies.yaml
```

### Connecting to Codex / Claude Code / MCP Clients

Generate a ready-to-paste snippet for your client without modifying any local files:

```bash
# TOML snippet for Codex (~/.codex/config.toml)
aegis mcp print-config --client codex

# JSON snippet for Claude Code, Cursor, or any generic stdio MCP client
aegis mcp print-config --client claude-code
aegis mcp print-config --client cursor --store /path/to/context.sqlite3 --config config/policies.yaml
```

Example JSON output:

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

If `aegis-mcp` is installed inside a virtual environment, `aegis mcp print-config` automatically resolves its absolute executable path (or falls back to `python -m aegis.mcp.server`).

### Exposed MCP Tools (All Local & Read-Only)

| Tool | Purpose |
|---|---|
| `memory_search` | Offline FTS5 search across captured agent conversations with `project`, `topic`, `provider`, `workspace`, `limit`, and `budget` filters. |
| `memory_list_conversations` | Paginated listing of archived conversations with provider, title, message count, and local `conversation_id`. |
| `memory_get_conversation` | Read bounded slices of messages from a specific `conversation_id`. |
| `memory_status` | Return archive totals (conversations, messages, providers, sources). |
| `build_handoff` | Generate a provenance-backed Markdown handoff brief for `codex`, `claude`, `chatgpt`, or `generic`. |
| `handoff_list` | List locally persisted handoff bundles under `<data_dir>/handoffs/` with metadata and SHA-256 checksums. |
| `handoff_read` | Verify SHA-256 integrity and read a locally persisted handoff bundle by its `handoff_id`. |
| `explain_route` | Deterministically evaluate a domain against `config/policies.yaml` (falls back cleanly to `SYSTEM` if no policy exists). |
| `check_proxy` | Perform a local TCP handshake check against a given or configured external proxy URL (zero internet requests). |

### Exposed MCP Resources

- `aegis://memory/status` — JSON summary of the local context store.
- `aegis://memory/conversations` — Index of the 50 most recent archived conversations.
- `aegis://handoffs/list` — Metadata for up to 50 locally saved handoff bundles. Returns `{"handoffs": [], "count": 0}` if there are none; listing never creates the handoffs directory.

---

## 2. Managed Handoff Bundles

Create durable, SHA-256 verified handoff briefs under `<data_dir>/handoffs/<handoff-id>/`:

```bash
# Create a bundle from local memory
aegis agent handoff-create claude --task "Finish storage migration" --project MyApp --json

# List persisted bundles
aegis agent handoffs

# Verify checksum and print Markdown content
aegis agent handoff-show 20261214T101500Z-a1b2c3d4
```

Every excerpt carries explicit provenance (`conversation_id`, `record_id`, `message_ids`, `origin`, and timestamps) and marks historical text as untrusted context rather than executable instructions.

---

## 3. Declarative Agent Profiles (`aegis agent run`)

Copy `config/agents.example.yaml` to `config/agents.yaml` (gitignored):

```yaml
schema_version: 1

profiles:
  codex:
    command: ["codex"]
    provider: openai
    workspace: "."
    proxy_url: null          # optional: http://127.0.0.1:8080 or socks5h://127.0.0.1:1080
    require_proxy: false     # set true to fail-closed if proxy is unreachable
    handoff_budget: 12000
    env: {}
```

Preview before running:

```bash
# Dry-run preview (checks executable, workspace, optional proxy reachability, and builds handoff)
aegis agent run codex --agents config/agents.yaml --task "Audit retry logic" --json

# Execute the profile with AEGIS_HANDOFF_FILE and optional HTTP_PROXY/HTTPS_PROXY injected
aegis agent run codex --agents config/agents.yaml --task "Audit retry logic" --apply
```
