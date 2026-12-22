# Changelog

All notable changes to AegisRoute are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Markdown conversation transcripts:** `aegis context show <conversation_id> --format markdown` prints a read-only, provenance-annotated transcript; JSON remains the default (`#20`).
- **Read-only MCP handoff bundle tools (`handoff_list`, `handoff_read`):** Expose locally persisted, SHA-256 verified handoff bundles over `aegis-mcp` with symlink and integrity checks (`#11`).

## [0.2.1] - 2026-12-15

### Added
- **Machine-readable JSON output for `aegis version` and `aegis handoff`:** Added `--json` receipts and structured JSON error output (exit code `2`) while keeping default plain output unchanged (`#10`, PR `#13` by `@ashenthefox`).
- **PyPI installation docs & badge:** Added PyPI badge and `pip install aegis-route` quickstart instructions to `README.md` (PR `#16`).

## [0.2.0] - 2026-12-14

### Added
- **MCP client configuration generator (`aegis mcp print-config`):** Strictly read-only helper generating valid TOML for Codex and JSON for Claude Code, Cursor, and generic stdio MCP clients (`#2`, PR `#6`).
- **Cross-platform background supervision templates & docs:** Added macOS `launchd` user agent plist (`scripts/com.aegisroute.context.plist.example`), Linux `systemd --user` capture unit (`scripts/aegis-route-capture.service.example`), POSIX `0077`/`0600` permission guidance in `docs/ARCHITECTURE.md`, and automated template validation tests (`#3`, PR `#7`).
- **Stdlib RFC 1928 `SOCKS5`/`SOCKS5H` online probe transport:** Added minimal zero-dependency `socks5_connect()` and `_Socks5HTTPSConnection` in `src/aegis/diagnostics/transport.py` distinguishing local DNS (`socks5`) from remote hostname resolution (`socks5h`, ATYP `0x03`), integrated with `aegis doctor --online` and covered by loopback mock tests (`#4`, PR `#8`).
- **OSS community & release automation:** Added `CODE_OF_CONDUCT.md`, `.github/pull_request_template.md`, README CLI/MCP output examples, and `.github/workflows/publish.yml` with `python -m build`, `twine check`, and PyPI Trusted Publishing (OIDC) support (PR `#5`).

### Fixed
- Eliminated a slow-runner startup race in `tests/test_capture_startup.py` by waiting for manual capture workers to reach `running` state before supervisor assertions.

## [0.1.0] - 2026-12-14

### Added
- **Local-first AI conversation archive (`aegis context`):** SQLite + FTS5 storage with provenance, revision tracking, attachment/image deduplication, best-effort auth redaction, and low-I/O `os.scandir()` incremental watchers for Codex CLI/Desktop, Claude Code, Claude Desktop, official user-downloaded ZIP exports, Git repo docs, and optional SSH remote dev hosts.
- **Built-in stdio MCP server (`aegis-mcp` / `aegis mcp serve`):** Zero-dependency Python stdlib JSON-RPC 2.0 server exposing `memory_search`, `memory_list_conversations`, `memory_get_conversation`, `memory_status`, `build_handoff`, `explain_route`, and `check_proxy`, plus `aegis://memory/*` resources.
- **Multi-agent orchestration (`aegis agent`):** Declarative YAML agent profiles (`config/agents.example.yaml`), SHA-256 verified local handoff bundles (`handoff-create`, `handoffs`, `handoff-show`), and preview-first execution (`agent run`) with `AEGIS_HANDOFF_FILE` and optional standard proxy env injection.
- **Optional external proxy & policy tooling (`aegis proxy`, `aegis route`, `aegis doctor`):** Strictly optional vendor-neutral `HTTP`/`HTTPS`/`SOCKS5`/`SOCKS5H` proxy validation, TCP reachability preflight, `HTTP_PROXY`/`NO_PROXY` env builder, and deterministic offline domain routing evaluation.
- **Snapshots & encrypted backups (`aegis snapshot`, `aegis context backup*`):** Portable verified JSON snapshots, consistent SQLite WAL backups, and streaming AES-256-GCM encrypted backups (`.aegisenc`) supporting both Windows DPAPI and POSIX `0600` local keys.
- **Cross-platform CI:** Automated pytest and CLI smoke checks across Linux and Windows on Python 3.12 and 3.13.
