# Architecture & Module Boundaries

AegisRoute is structured around three cleanly decoupled layers so developers can use local AI agent memory and cross-agent MCP orchestration without ever configuring proxy features.

## 1. Local Memory & Capture (`src/aegis/context/`)

- **Storage (`store.py`, `models.py`, `chunk_index.py`):** Local SQLite database in WAL mode with an FTS5 full-text search index (`chunks`), normalized conversation records with full provenance (`origin`, `source_event_ref`, message IDs, timestamps), and transactional cursor checkpoints (`capture_sources`).
- **Native Watchers (`native.py`, `desktop_sources.py`, `watch.py`, `startup.py`):** Read-only incremental polling using `os.scandir()` and an idle-cache check over directory signatures and SQLite WAL headers so idle watchers consume minimal CPU and filesystem I/O. Every data path rejects symlinks and Windows reparse points (`safety.py`).
- **Additional Ingestion (`adapters.py`, `provider_exports.py`, `remote.py`):**
  - `GenericAdapter` (`.json`, `.txt`, `.md`) and `ProjectAdapter` (Git-tracked documentation).
  - Official user-downloaded ZIP export watcher (`provider_exports.py`) that reads `conversations.json` without extracting archives to disk.
  - Generic SSH pull synchronization (`remote.py`) for capturing Codex and Claude Code transcripts from remote development hosts without opening inbound listeners.
- **Attachments & Backups (`artifacts.py`, `file_artifacts.py`, `transfer.py`, `backup.py`, `encrypted_backup.py`):** Content-addressed image/file preservation, portable verified JSON snapshots, consistent SQLite WAL backups, and streaming AES-256-GCM encrypted archives.

## 2. Orchestration & MCP (`src/aegis/orchestration/`, `src/aegis/mcp/`)

- **Stdlib MCP Server (`mcp/server.py`):** Pure Python stdlib JSON-RPC 2.0 server over stdio supporting both newline-delimited and `Content-Length` framing. Exposes local read-only search, conversation browsing, handoff generation, route explanation, and proxy reachability checks to any MCP-compatible agent.
- **Declarative Agent Profiles (`orchestration/profiles.py`, `orchestration/runner.py`):** Validated YAML profiles (`config/agents.example.yaml`) defining local agent commands, workspaces, optional standard proxy overrides, and handoff budgets. Rejects secret-looking env keys in YAML and previews execution plans before `--apply`.
- **Managed Handoff Bundles (`orchestration/handoff.py`):** Persists provenance-backed Markdown handoffs alongside SHA-256 metadata (`meta.json`) under `<data_dir>/handoffs/<id>/` and passes `AEGIS_HANDOFF_FILE` to launched agents.

## 3. Optional Standard Proxy & Policy (`src/aegis/proxy/`, `src/aegis/routing/`, `src/aegis/diagnostics/`)

- **Vendor-Neutral External Proxy (`proxy/client.py`):** Accepts any user-supplied `http://`, `https://`, `socks5://`, or `socks5h://` endpoint (no embedded credentials). Provides non-invasive local TCP reachability checks and clean `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY` environment generation.
- **Deterministic Routing Engine (`config/`, `routing/`):** Pure-Python domain grammar (`exact`, `.suffix`, `*.subdomains`), priority resolution, and `require_proxy` overlap validation—zero DNS lookups during offline evaluation.
- **Read-Only Doctor (`diagnostics/`):** Inspects local config, optional external proxy TCP reachability, and read-only host indicators; performs outbound probes only when `--online` is explicitly passed.

---

## 4. Cross-Platform Background Supervision

AegisRoute's watchers run in read-only polling mode without elevated privileges.

### Windows (Built-in Logon Supervision)

Use the preview-first CLI workflow (no registry or config changes until `--apply` is passed):

```powershell
aegis context capture autostart enable --provider codex --provider claude-code
aegis context capture autostart enable --provider codex --provider claude-code --apply
aegis status
```

### Linux (`systemd --user`)

Copy [scripts/aegis-route-capture.service.example](../scripts/aegis-route-capture.service.example) for local transcript capture (or [scripts/aegis-route-context.service.example](../scripts/aegis-route-context.service.example) on a remote SSH dev host):

```bash
mkdir -p ~/.config/systemd/user
cp scripts/aegis-route-capture.service.example ~/.config/systemd/user/aegis-route-capture.service
# Update the venv path in ExecStart if needed
systemctl --user daemon-reload
systemctl --user enable --now aegis-route-capture.service
journalctl --user -u aegis-route-capture.service -f
```

### macOS (`launchd` User Agent)

Copy [scripts/com.aegisroute.context.plist.example](../scripts/com.aegisroute.context.plist.example) into `~/Library/LaunchAgents/`:

```bash
mkdir -p ~/Library/LaunchAgents ~/Library/Logs/AegisRoute
cp scripts/com.aegisroute.context.plist.example ~/Library/LaunchAgents/com.aegisroute.context.plist
# Replace YOUR_USER and verify the venv path to `aegis`
plutil -lint ~/Library/LaunchAgents/com.aegisroute.context.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.aegisroute.context.plist
```

To stop and unload cleanly:

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.aegisroute.context.plist
```

> **POSIX file permissions:** Both templates set `UMask=0077` (`Umask` integer `63` in `launchd`) so local SQLite stores, logs, and optional POSIX encrypted-backup keyfiles (`chmod 600`) remain readable only by your user account.

## 5. Opt-in Gemini CLI Capture

`aegis context sync gemini-cli` reads current Gemini CLI `session-*.jsonl`
files directly inside `~/.gemini/tmp/<project_hash>/chats/`. An explicit
`--root /path/to/chats` (or one session file) narrows selection. It never
recurses into subagent folders or opens settings, credential, token or cookie
files. Gemini stores a project hash rather than an authoritative workspace
path, so `--project` is rejected; select the project's chats folder instead.
Default discovery refreshes project folders on every poll, including after an
empty start. Empty Gemini roots in worker/startup configuration preserve this
default discovery; a nonempty explicit root list stays fixed. No Gemini capture
is enabled by default.

```bash
aegis context sync gemini-cli --root /path/to/chats --store ./memory.sqlite3 --json
aegis context capture start gemini-cli --root /path/to/chats --store ./memory.sqlite3
```

The adapter follows Gemini CLI's [session records](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/chatRecordingTypes.ts)
and [recording service](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/chatRecordingService.ts).
It imports user and Gemini visible text, including content patches and full
history checkpoints, and replays removals, ordering and rewinds before selecting
messages. Malformed checkpoints are rejected before replacing valid replay
history. Later order patches update the archived live sequence while retaining
previously captured historical messages before it. Tool calls/results, thoughts, scratchpads and binary attachments are
excluded; text passes through the existing secret redactor before SQLite writes.
Source bytes and modification times remain unchanged. This is a historical
archive: rewinds/removals do not erase messages captured by an earlier sync,
matching the other native adapters' retention behavior.

Because edits can address earlier records, changed files are replayed from the
start; unchanged file cursors are skipped. Replay is bounded to 32 MiB per
session and 12 MiB per line. Malformed/oversized lines are counted and skipped,
partial final lines remain pending, and larger sessions or changed source
bindings produce sanitized errors without committing a cursor. Legacy `.json`
snapshots, subagents and attachment capture are not supported by this adapter.
