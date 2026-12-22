"""AegisRoute command-line interface.

Local-first AI agent conversation memory, cross-agent handoff and orchestration,
built-in MCP server, and optional standard HTTP/SOCKS5 external proxy support.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from enum import Enum
from html import escape
import json
import os
from pathlib import Path
from platform import python_version
import re
import sys

from pydantic import ValidationError
import typer

from aegis import __version__
from aegis.config.loader import ConfigError, load_policy
from aegis.context.adapters import CAPABILITIES, GenericAdapter, ProjectAdapter
from aegis.context.native import NativeSessionAdapter
from aegis.context.safety import ContextError, publish
from aegis.context.store import SQLiteStore, default_store
from aegis.context.transfer import handoff as assemble_handoff, snapshot as create_snapshot, verify_snapshot
from aegis.context.watch import capture_lock, capture_status, control_paths, run_capture, start_capture, stop_capture
from aegis.diagnostics.doctor import doctor as run_doctor_checks
from aegis.orchestration.handoff import create_handoff_bundle, list_handoff_bundles, read_handoff_bundle
from aegis.orchestration.profiles import OrchestrationError, load_agents_config
from aegis.orchestration.runner import execute_agent_run, plan_agent_run
from aegis.proxy.client import ExternalProxyError, check_proxy_reachable
from aegis.routing.engine import explain

app = typer.Typer(
    help="AegisRoute: local-first AI agent memory, cross-agent orchestration, MCP server, and optional external proxy support.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)

context_app = typer.Typer(help="Capture, search, inspect, and back up local AI conversation memory.", no_args_is_help=True)
capture_app = typer.Typer(help="Automatic capture from official local agent transcripts.", no_args_is_help=True)
startup_app = typer.Typer(help="Preview and manage background capture supervision and logon autostart.", no_args_is_help=True)
remote_app = typer.Typer(help="Optional SSH pull synchronization from remote agent hosts.", no_args_is_help=True)
exports_app = typer.Typer(help="Ingest and watch official provider conversation export archives.", no_args_is_help=True)
artifacts_app = typer.Typer(help="Inspect and export locally preserved image and file attachments.", no_args_is_help=True)

agent_app = typer.Typer(help="Multi-agent orchestration profiles, managed handoffs, and previewed execution.", no_args_is_help=True)
mcp_app = typer.Typer(help="Model Context Protocol (MCP) stdio server for AI coding agents.", no_args_is_help=True)
proxy_app = typer.Typer(help="Inspect optional external HTTP/HTTPS/SOCKS5 proxy connectivity.", no_args_is_help=True)
config_app = typer.Typer(help="Validate optional routing and proxy policy YAML files.", no_args_is_help=True)
route_app = typer.Typer(help="Deterministically evaluate domain routing policies offline.", no_args_is_help=True)
session_app = typer.Typer(help="Inspect local capture supervision status and lifecycle.", no_args_is_help=True)

app.add_typer(context_app, name="context")
context_app.add_typer(capture_app, name="capture")
capture_app.add_typer(startup_app, name="autostart")
context_app.add_typer(remote_app, name="remote")
context_app.add_typer(exports_app, name="exports")
context_app.add_typer(artifacts_app, name="artifacts")

app.add_typer(agent_app, name="agent")
app.add_typer(mcp_app, name="mcp")
app.add_typer(proxy_app, name="proxy")
app.add_typer(config_app, name="config")
app.add_typer(route_app, name="route")
app.add_typer(session_app, name="session")


def _emit_result(operation, as_json: bool, *, render=None) -> None:
    try:
        result = operation()
        typer.echo(render(result) if render is not None else json.dumps(result, ensure_ascii=False, indent=None if as_json else 2))
    except (ContextError, OrchestrationError, ExternalProxyError, ConfigError, OSError, ValidationError) as error:
        message = (
            str(error)
            if isinstance(error, (ContextError, OrchestrationError, ExternalProxyError, ConfigError))
            else "Operation failed; source details omitted"
        )
        typer.echo(json.dumps({"error": message}) if as_json else message, err=not as_json)
        raise typer.Exit(2) from None


def _load_policy_or_exit(ctx: typer.Context, as_json: bool = False):
    try:
        return load_policy(ctx.obj)
    except ConfigError as error:
        typer.echo(json.dumps({"error": str(error)}) if as_json else str(error), err=not as_json)
        raise typer.Exit(2) from None


@app.callback()
def main_options(
    ctx: typer.Context,
    config: Path = typer.Option(Path("config/policies.yaml"), "--config", help="Optional routing/proxy policy YAML"),
) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    ctx.obj = config


@app.command("version")
def version_command(as_json: bool = typer.Option(False, "--json", help="Print a JSON receipt.")) -> None:
    """Print the installed AegisRoute version."""
    if as_json:
        typer.echo(json.dumps({"version": __version__, "python": python_version()}))
    else:
        typer.echo(__version__)


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

@mcp_app.command("serve")
def mcp_serve(
    ctx: typer.Context,
    store: Path | None = typer.Option(None, "--store", help="Path to local SQLite context store"),
    config: Path | None = typer.Option(None, "--config", help="Optional routing/proxy policy YAML"),
) -> None:
    """Run the stdio Model Context Protocol (MCP) server for Codex, Claude Code, and other MCP clients."""
    from aegis.mcp.server import AegisMCPServer

    effective_config = config if config is not None else (ctx.obj if Path(ctx.obj).is_file() else None)
    server = AegisMCPServer(store_path=store, config_path=effective_config)
    raise typer.Exit(server.serve_stdio())


@mcp_app.command("print-config")
def mcp_print_config(
    client: str = typer.Option(
        "generic",
        "--client",
        help="Target MCP client format: codex, claude-code, cursor, or generic",
    ),
    store: Path | None = typer.Option(None, "--store", help="Optional explicit SQLite store path to embed"),
    config: Path | None = typer.Option(None, "--config", help="Optional explicit policies.yaml path to embed"),
    name: str = typer.Option("aegis-route", "--name", help="MCP server key name in client config"),
) -> None:
    """Print a ready-to-paste MCP client configuration snippet without modifying any files."""
    from aegis.mcp.server import render_mcp_client_config

    try:
        snippet = render_mcp_client_config(
            client,
            store_path=store,
            config_path=config,
            server_name=name,
        )
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    typer.echo(snippet, nl=False)


# ---------------------------------------------------------------------------
# Multi-Agent Orchestration & Managed Handoffs
# ---------------------------------------------------------------------------

@agent_app.command("list")
def agent_list(
    agents: Path = typer.Option(Path("config/agents.yaml"), "--agents", help="Path to agent profiles YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List configured agent profiles."""
    def operation():
        cfg = load_agents_config(agents)
        return {
            "source": str(agents.resolve()),
            "profiles": {name: profile.model_dump(mode="json") for name, profile in cfg.profiles.items()},
        }
    _emit_result(operation, as_json)


@agent_app.command("run")
def agent_run(
    ctx: typer.Context,
    profile_name: str = typer.Argument(..., help="Agent profile ID from agents YAML"),
    agents: Path = typer.Option(Path("config/agents.yaml"), "--agents", help="Path to agent profiles YAML"),
    task: str | None = typer.Option(None, "--task", help="Generate and attach a local provenance handoff brief for this task"),
    topic: str | None = typer.Option(None, "--topic", help="Optional topic filter for handoff generation"),
    project: str | None = typer.Option(None, "--project", help="Optional project filter for handoff generation"),
    handoff_id: str | None = typer.Option(None, "--handoff", help="Reuse an existing local handoff bundle ID"),
    workspace: Path | None = typer.Option(None, "--workspace", help="Override profile working directory"),
    proxy_url: str | None = typer.Option(None, "--proxy-url", help="Optional external HTTP/HTTPS/SOCKS5 proxy URL override"),
    store: Path | None = typer.Option(None, "--store", help="Path to local SQLite context store"),
    apply: bool = typer.Option(False, "--apply", help="Execute the agent command (default is read-only preview)"),
    clear_ambient_proxy: bool = typer.Option(False, "--clear-ambient-proxy", help="Strip inherited proxy env vars when running direct"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Preview or launch an agent profile with optional local handoff injection and external proxy env."""
    result: dict = {}

    def operation():
        cfg = load_agents_config(agents)
        if profile_name not in cfg.profiles:
            raise OrchestrationError(f"Unknown agent profile {profile_name!r}")
        policy = load_policy(ctx.obj) if Path(ctx.obj).is_file() else None
        plan = plan_agent_run(
            profile_name,
            cfg.profiles[profile_name],
            workspace_override=workspace,
            policy=policy,
            proxy_override=proxy_url,
            task=task,
            topic=topic,
            project=project,
            handoff_id=handoff_id,
            store=store,
        )
        outcome = execute_agent_run(plan, apply=apply, clear_ambient_proxy=clear_ambient_proxy)
        result.update(outcome)
        return outcome

    _emit_result(operation, as_json)
    if not result.get("ready") or (apply and result.get("returncode", 0) != 0):
        raise typer.Exit(1)


@agent_app.command("handoff-create")
def agent_handoff_create(
    target: str = typer.Argument(..., help="Target agent: codex, claude, chatgpt, or generic"),
    task: str | None = typer.Option(None, "--task"),
    topic: str | None = typer.Option(None, "--topic"),
    project: str | None = typer.Option(None, "--project"),
    provider: str | None = typer.Option(None, "--provider"),
    conversation: str | None = typer.Option(None, "--conversation"),
    workspace: str | None = typer.Option(None, "--workspace"),
    budget: int = typer.Option(12_000, "--budget"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Create and persist a checksummed local handoff bundle for cross-agent continuation."""
    _emit_result(
        lambda: create_handoff_bundle(
            target=target,
            task=task,
            topic=topic,
            project=project,
            provider=provider,
            conversation=conversation,
            workspace=workspace,
            budget=budget,
            store=store,
        ),
        as_json,
    )


@agent_app.command("handoffs")
def agent_handoffs(
    limit: int = typer.Option(20, "--limit", min=1, max=200),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List locally persisted cross-agent handoff bundles."""
    _emit_result(lambda: {"handoffs": list_handoff_bundles(limit=limit)}, as_json)


@agent_app.command("handoff-show")
def agent_handoff_show(
    handoff_id: str = typer.Argument(..., help="Handoff bundle ID"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Verify SHA-256 and print a locally saved handoff bundle."""
    if as_json:
        _emit_result(lambda: read_handoff_bundle(handoff_id), True)
        return
    try:
        bundle = read_handoff_bundle(handoff_id)
        typer.echo(bundle["content"], nl=False)
    except (ContextError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None


# ---------------------------------------------------------------------------
# Optional External Proxy & Routing Policy
# ---------------------------------------------------------------------------

@proxy_app.command("check")
def proxy_check(
    ctx: typer.Context,
    url: str | None = typer.Option(None, "--url", help="Explicit external proxy URL (http/https/socks5/socks5h)"),
    timeout: float = typer.Option(2.0, "--timeout", min=0.05, max=10.0),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Verify local TCP reachability of an external proxy endpoint (zero external traffic)."""
    result: dict = {}

    def operation():
        target = url
        if target is None and Path(ctx.obj).is_file():
            cfg = load_policy(ctx.obj)
            target = cfg.policy.proxy.url or cfg.policy.diagnostics.http_proxy_url
        outcome = check_proxy_reachable(target, timeout=timeout).to_dict()
        result.update(outcome)
        return outcome

    _emit_result(operation, as_json)
    if result.get("configured") and not result.get("reachable"):
        raise typer.Exit(1)


@config_app.command("validate")
def config_validate(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    try:
        config = load_policy(ctx.obj)
    except ConfigError as error:
        typer.echo(json.dumps({"valid": False, "error": str(error)}) if as_json else str(error), err=not as_json)
        raise typer.Exit(2) from None
    result = {
        "valid": True,
        "rules": len(config.rules),
        "providers": len(config.providers),
        "external_proxy": config.policy.proxy.url,
        "source_file": config.source_file,
    }
    typer.echo(
        json.dumps(result, ensure_ascii=False)
        if as_json
        else f"Valid: {len(config.rules)} rules, {len(config.providers)} providers ({config.source_file})"
    )


@route_app.command("explain")
def route_explain(ctx: typer.Context, domain: str, as_json: bool = typer.Option(False, "--json")) -> None:
    config = _load_policy_or_exit(ctx, as_json)
    try:
        decision = explain(config, domain)
    except ValueError:
        message = "Invalid domain: expected a domain name without URL, port or IP"
        typer.echo(json.dumps({"error": message}) if as_json else message, err=not as_json)
        raise typer.Exit(2) from None
    if as_json:
        typer.echo(decision.model_dump_json())
    else:
        typer.echo(
            f"{decision.domain} -> {decision.action.value}\n"
            f"Rule: {decision.rule_id or '(default)'}; pattern: {decision.matched_pattern or '(none)'}; "
            f"priority: {decision.priority}\nReason: {decision.reason}\nSource: {decision.source_file}"
        )


@app.command("doctor")
def run_doctor(
    ctx: typer.Context,
    online: bool = typer.Option(False, "--online"),
    provider: str | None = typer.Option(None, "--provider"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Inspect local policy, optional external proxy, and read-only host indicators."""
    config, error = None, None
    try:
        config = load_policy(ctx.obj)
    except ConfigError as failure:
        error = str(failure)
    report = run_doctor_checks(config, online=online, provider_id=provider, config_error=error)
    if as_json:
        typer.echo(report.model_dump_json())
    else:
        for item in report.checks:
            typer.echo(f"[{item.status}] {item.name}: {item.detail}")
            if item.data and item.name != "host network":
                typer.echo("  " + json.dumps(item.data, ensure_ascii=False))
        typer.echo(report.limitations)
    raise typer.Exit(report.exit_code)


# ---------------------------------------------------------------------------
# Session Status & Supervision
# ---------------------------------------------------------------------------

@app.command("status")
@session_app.command("status")
def session_status_command(
    store: Path | None = typer.Option(None, "--store"),
    settings: Path | None = typer.Option(None, "--settings"),
    remote: list[str] = typer.Option(None, "--remote"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.session import render as session_text, status as session_status

    try:
        result = session_status(store=store, settings=settings, remote_hosts=remote or [])
    except (ContextError, OSError, ValueError):
        message = "Session inspection failed; source values omitted"
        typer.echo(json.dumps({"error": message}) if as_json else message, err=not as_json)
        raise typer.Exit(2) from None
    typer.echo(json.dumps(result, ensure_ascii=False) if as_json else session_text(result))
    raise typer.Exit(result["exit_code"])


@session_app.command("start")
def session_start_command(
    settings: Path | None = typer.Option(None, "--settings"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.session import lifecycle

    _emit_result(lambda: lifecycle(settings, operation="start", apply=apply), as_json)


@session_app.command("stop")
def session_stop_command(
    settings: Path | None = typer.Option(None, "--settings"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.session import lifecycle

    _emit_result(lambda: lifecycle(settings, operation="stop", apply=apply), as_json)


@session_app.command("remote-watch")
def session_remote_watch_command(
    host: str,
    settings: Path | None = typer.Option(None, "--settings"),
    remove: bool = typer.Option(False, "--remove"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.session import remote_watch

    _emit_result(lambda: remote_watch(host, settings, remove=remove, apply=apply), as_json)


# ---------------------------------------------------------------------------
# Local Context Store, Capture, Snapshots, Backups, Handoff
# ---------------------------------------------------------------------------

@context_app.command("status")
def context_status(store: Path | None = typer.Option(None, "--store"), as_json: bool = typer.Option(False, "--json")) -> None:
    def operation():
        path = store or default_store()
        result = SQLiteStore(path).status() | {
            "adapters": [asdict(c) for c in CAPABILITIES],
            "capture": [capture_status(path, p) for p in ("codex", "claude-code", "exports", "claude-desktop")],
        }
        if os.name == "nt":
            from aegis.context.startup import default_config, registration_status, supervisor_status
            result["autostart"] = registration_status(default_config()) | {"supervisor": supervisor_status(default_config())}
        from aegis.context.remote import status as remote_status
        result["remote_delivery"] = [
            {"settings": str(p), **remote_status(p)}
            for p in path.parent.glob("remote-*.json")
            if not p.name.endswith((".relay.json", ".registration.json"))
        ]
        from aegis.context.artifacts import status as image_status
        result["image_artifacts"] = image_status(SQLiteStore(path))
        return result

    _emit_result(operation, as_json)


@context_app.command("conversations")
def context_conversations(
    provider: str | None = typer.Option(None, "--provider"),
    project: str | None = typer.Option(None, "--project"),
    limit: int = typer.Option(25, "--limit", min=1, max=200),
    offset: int = typer.Option(0, "--offset", min=0),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List locally archived conversations."""
    _emit_result(
        lambda: SQLiteStore(store or default_store()).list_conversations(
            provider=provider, project=project, limit=limit, offset=offset
        ),
        as_json,
    )


class ConversationFormat(str, Enum):
    JSON = "json"
    MARKDOWN = "markdown"


def _conversation_markdown(conversation: dict) -> str:
    def inline(value) -> str:
        # Keep untrusted metadata on one line and prevent Markdown/HTML injection.
        return re.sub(r"([\\`*_{}\[\]()#!|~])", r"\\\1", escape(" ".join(str(value or "unknown").split())))

    lines = [
        "# " + inline(conversation["title"]),
        "",
        "Provider: " + inline(conversation["provider"]),
        "Conversation ID: " + inline(conversation["conversation_id"]),
        "Updated at: " + inline(conversation["updated_at"]),
        "Imported at: " + inline(conversation["imported_at"]),
        "",
        "Archived transcript (untrusted source material).",
        f'Messages shown: {len(conversation["messages"])} of {conversation["total_messages"]} '
        f'(offset {conversation["offset"]}).',
        "",
    ]
    if not conversation["messages"]:
        lines.extend(["No messages in this selection.", ""])
    for message in conversation["messages"]:
        # Use a fence longer than any backtick run in the archived text so
        # transcript Markdown and HTML are displayed literally, not rendered.
        text = message["text"]
        fence = "`" * max(3, 1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
        lines.extend([
            "## " + message["role"],
            "",
            "Message ID: " + inline(message["id"]),
            "Timestamp: " + inline(message["timestamp"]),
            "",
            fence + "text",
            text,
            fence,
            "",
        ])
    if conversation["truncated"]:
        lines.extend(["Selection truncated; use --offset, --limit or --max-chars to read more.", ""])
    return "\n".join(lines).rstrip()


@context_app.command("show")
def context_show(
    conversation_id: str,
    offset: int = typer.Option(0, "--offset", min=0),
    limit: int = typer.Option(50, "--limit", min=1, max=200),
    max_chars: int = typer.Option(40_000, "--max-chars"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
    output_format: ConversationFormat = typer.Option(ConversationFormat.JSON, "--format", help="Output format."),
) -> None:
    """Inspect messages from a specific archived conversation."""
    if output_format == ConversationFormat.MARKDOWN and as_json:
        typer.echo("--format markdown cannot be combined with --json", err=True)
        raise typer.Exit(2)
    _emit_result(
        lambda: SQLiteStore(store or default_store()).get_conversation(
            conversation_id, offset=offset, limit=limit, max_chars=max_chars
        ),
        as_json,
        render=_conversation_markdown if output_format == ConversationFormat.MARKDOWN else None,
    )


@context_app.command("ingest")
def context_ingest(
    path: Path,
    adapter: str = typer.Option("generic", "--adapter"),
    source: str = typer.Option("default", "--source", help="Stable namespace for successive imports"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    def operation():
        if adapter not in {"generic", "project"}:
            raise ContextError("Adapter not implemented; use generic or project")
        impl = GenericAdapter() if adapter == "generic" else ProjectAdapter()
        records = impl.incremental_sync(path, source)
        return SQLiteStore(store or default_store()).ingest(records)

    _emit_result(operation, as_json)


@context_app.command("query")
def context_query(
    query: str,
    project: str | None = typer.Option(None, "--project"),
    topic: str | None = typer.Option(None, "--topic"),
    provider: str | None = typer.Option(None, "--provider"),
    conversation: str | None = typer.Option(None, "--conversation"),
    workspace: str | None = typer.Option(None, "--workspace"),
    budget: int = typer.Option(12_000, "--budget"),
    limit: int = typer.Option(8, "--limit"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _emit_result(
        lambda: SQLiteStore(store or default_store()).query(
            query,
            project=project,
            topic=topic,
            provider=provider,
            budget=budget,
            limit=limit,
            conversation=conversation,
            workspace=workspace,
        ),
        as_json,
    )


@app.command("handoff")
def handoff_command(
    target: str,
    task: str | None = typer.Option(None, "--task"),
    topic: str | None = typer.Option(None, "--topic"),
    project: str | None = typer.Option(None, "--project"),
    provider: str | None = typer.Option(None, "--provider"),
    conversation: str | None = typer.Option(None, "--conversation"),
    workspace: str | None = typer.Option(None, "--workspace"),
    budget: int = typer.Option(12_000, "--budget"),
    output: Path | None = typer.Option(None, "--output"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json", help="Print a JSON receipt."),
) -> None:
    """Build a provenance-backed Markdown handoff brief for another agent."""
    try:
        if target not in {"codex", "claude", "chatgpt", "generic"}:
            raise ContextError("Supported handoff targets: codex, claude, chatgpt, generic")
        content = assemble_handoff(
            SQLiteStore(store or default_store()),
            target,
            task=task,
            topic=topic,
            project=project,
            provider=provider,
            budget=budget,
            conversation=conversation,
            workspace=workspace,
        )
        if output is not None:
            publish(output, content.encode("utf-8"))
        if as_json:
            typer.echo(json.dumps({
                "target": target,
                "output": str(output.resolve()) if output is not None else None,
                "content": content,
                "characters": len(content),
            }, ensure_ascii=False))
        elif output is not None:
            typer.echo(f"Handoff saved: {output.resolve()}; not sent")
        else:
            typer.echo(content, nl=False)
    except (ContextError, OSError, ValidationError) as error:
        message = str(error) if isinstance(error, ContextError) else "Cannot create handoff; details omitted"
        typer.echo(json.dumps({"error": message}) if as_json else message, err=not as_json)
        raise typer.Exit(2) from None


@app.command("snapshot")
def snapshot_command(
    output: Path | None = typer.Option(None, "--output"),
    verify: Path | None = typer.Option(None, "--verify"),
    restore: Path | None = typer.Option(None, "--restore"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    def operation():
        if sum(value is not None for value in (output, verify, restore)) > 1:
            raise ContextError("Choose one of --output, --verify or --restore")
        if verify:
            records = verify_snapshot(verify)
            return {"verified": True, "conversations": len(records), "extracted": False}
        if restore:
            return {"restored": True} | SQLiteStore(store or default_store()).ingest(verify_snapshot(restore))
        target = output or Path("snapshots") / ("context-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".zip")
        manifest = create_snapshot(SQLiteStore(store or default_store()), target)
        return {"output": str(target.resolve()), "manifest": manifest}

    _emit_result(operation, as_json)


@context_app.command("backup")
def full_backup(
    directory: Path | None = typer.Option(None, "--directory"),
    restore: Path | None = typer.Option(None, "--restore"),
    output: Path | None = typer.Option(None, "--output"),
    keep: int = typer.Option(7, "--keep"),
    large: bool = typer.Option(False, "--large"),
    timeout: int = typer.Option(60, "--timeout"),
    every: int = typer.Option(21600, "--every"),
    enable_automatic: bool = typer.Option(False, "--enable-automatic"),
    disable_automatic: bool = typer.Option(False, "--disable-automatic"),
    settings: Path | None = typer.Option(None, "--settings"),
    apply: bool = typer.Option(False, "--apply"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Create or restore a full consistent SQLite backup (including revisions and checkpoints)."""
    from aegis.context.backup import local_path, make_backup, restore_backup
    from aegis.context.store import data_directory

    def operation():
        if enable_automatic or disable_automatic:
            if enable_automatic and disable_automatic or restore or output or store or large or timeout != 60:
                raise ContextError("Automatic backup configuration cannot be combined with restore/store/output")
            from aegis.context.startup import BackupSettings, default_config, enable, load_config
            path = settings or default_config()
            config = load_config(path)
            if not config.enabled:
                raise ContextError("Enable context supervision before automatic backups")
            updated = config.model_copy(deep=True)
            updated.backup = (
                BackupSettings(
                    enabled=True,
                    directory=str(local_path(directory or data_directory() / "backups/full-store")),
                    every_seconds=every,
                    keep=keep,
                )
                if enable_automatic
                else config.backup.model_copy(update={"enabled": False})
            )
            return enable(path, updated, apply=apply)
        if apply or settings:
            raise ContextError("--apply/--settings are for automatic backup configuration")
        if restore:
            if not output or directory:
                raise ContextError("Full restore requires --output for a new database")
            return restore_backup(restore, output, large=large, timeout=timeout)
        if output:
            raise ContextError("Use --directory for full backups; --output is for restore")
        return make_backup(
            store or default_store(),
            directory or data_directory() / "backups/full-store",
            keep=keep,
            large=large,
            timeout=timeout,
        )

    _emit_result(operation, as_json)


@context_app.command("backup-encrypted")
def encrypted_backup_cmd(
    source_zip: Path | None = typer.Option(None, "--source-zip"),
    output: Path = typer.Option(..., "--output"),
    key_path: Path | None = typer.Option(None, "--key-path"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Encrypt a verified full SQLite backup ZIP with streaming AES-256-GCM."""
    from aegis.context.backup import make_backup
    from aegis.context.encrypted_backup import encrypt_backup_zip, load_or_create_key
    from aegis.context.store import data_directory

    def operation():
        key, _, _ = load_or_create_key(key_path)
        zip_path = source_zip
        if zip_path is None:
            zip_path = Path(make_backup(store or default_store(), data_directory() / "backups/full-store", keep=7, timeout=300)["output"])
        return encrypt_backup_zip(zip_path, output, key)

    _emit_result(operation, as_json)


@context_app.command("backup-restore-encrypted")
def restore_encrypted_backup_cmd(
    input_file: Path = typer.Option(..., "--input"),
    output: Path = typer.Option(..., "--output"),
    key_path: Path | None = typer.Option(None, "--key-path"),
    recovery_key_file: Path | None = typer.Option(None, "--recovery-key-file"),
    timeout: int = typer.Option(300, "--timeout"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Decrypt .aegisenc and restore into a new SQLite store with integrity verification."""
    from aegis.context.encrypted_backup import restore_encrypted_backup

    _emit_result(
        lambda: restore_encrypted_backup(
            input_file, output, key_path=key_path, recovery_key_file=recovery_key_file, timeout=timeout
        ),
        as_json,
    )


@context_app.command("backup-offdevice")
def offdevice_backup_cmd(
    source_zip: Path | None = typer.Option(None, "--source-zip"),
    folder: str = typer.Option("AegisRoute-Backups", "--folder"),
    keep: int = typer.Option(3, "--keep", min=1, max=16),
    key_path: Path | None = typer.Option(None, "--key-path"),
    query_term: str | None = typer.Option(None, "--query-term"),
    verify_restore: bool = typer.Option(True, "--verify-restore/--no-verify-restore"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Encrypt backup and upload chunked to a private Google Drive folder (requires gdrive CLI)."""
    from aegis.context.encrypted_backup import upload_and_verify_offdevice

    _emit_result(
        lambda: upload_and_verify_offdevice(
            store=store,
            source_zip=source_zip,
            folder_name=folder,
            keep_remote=keep,
            key_path=key_path,
            verify_restore=verify_restore,
            query_term=query_term,
        ),
        as_json,
    )


@context_app.command("backup-key-export")
def export_backup_key_cmd(
    output: Path = typer.Option(..., "--output"),
    key_path: Path | None = typer.Option(None, "--key-path"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Export the base64url recovery key to an explicit local file for offline disaster recovery."""
    from aegis.context.encrypted_backup import export_recovery_key

    _emit_result(lambda: export_recovery_key(output, key_path=key_path), as_json)


@context_app.command("sync")
def context_sync(
    provider: str,
    roots: list[Path] = typer.Option(None, "--root"),
    project: Path | None = typer.Option(None, "--project"),
    source: str = typer.Option("local", "--source"),
    max_files: int = typer.Option(100, "--max-files", min=1, max=10000),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    result: dict = {}

    def operation():
        local_store = SQLiteStore(store or default_store())
        adapter = NativeSessionAdapter(provider, roots or None, project=project, namespace=source)
        with capture_lock(control_paths(local_store.path, provider)["lock"]):
            result.update(adapter.incremental_sync(local_store, max_files=max_files))
        return result

    _emit_result(operation, as_json)
    if result.get("errors") or result.get("invalid_records") or result.get("oversize_records") or not result.get("discovered"):
        raise typer.Exit(1)


@capture_app.command("start")
def capture_start(
    provider: str,
    roots: list[Path] = typer.Option(None, "--root"),
    project: Path | None = typer.Option(None, "--project"),
    source: str = typer.Option("local", "--source"),
    interval: float = typer.Option(15.0, "--interval", min=0.1, max=60.0),
    foreground: bool = typer.Option(False, "--foreground"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    def operation():
        adapter = NativeSessionAdapter(provider, roots or None, project=project, namespace=source)
        local_store = SQLiteStore(store or default_store())
        if foreground:
            typer.echo("Local capture running; Ctrl+C stops it. No provider requests or settings changes.", err=True)
            run_capture(adapter, local_store, interval=interval)
            return capture_status(local_store.path, provider)
        return start_capture(adapter, local_store, interval=interval)

    _emit_result(operation, as_json)


@capture_app.command("status")
def capture_status_command(
    provider: str,
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _emit_result(lambda: capture_status(store or default_store(), provider), as_json)


@capture_app.command("stop")
def capture_stop_command(
    provider: str,
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    _emit_result(lambda: stop_capture(SQLiteStore(store or default_store()), provider), as_json)


@startup_app.command("enable")
def startup_enable(
    providers: list[str] = typer.Option(None, "--provider"),
    store: Path | None = typer.Option(None, "--store"),
    settings: Path | None = typer.Option(None, "--settings"),
    remote_settings: list[Path] = typer.Option(None, "--remote-settings"),
    interval: float = typer.Option(15.0, "--interval", min=0.1, max=60.0),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.startup import default_config, enable, make_config

    _emit_result(
        lambda: enable(
            settings or default_config(),
            make_config(
                providers or ["codex", "claude-code"],
                store or default_store(),
                interval=interval,
                remote_settings=remote_settings or [],
            ),
            apply=apply,
        ),
        as_json,
    )


@startup_app.command("disable")
def startup_disable(
    settings: Path | None = typer.Option(None, "--settings"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.startup import default_config, disable

    _emit_result(lambda: disable(settings or default_config(), apply=apply), as_json)


@startup_app.command("status")
def startup_status_command(
    settings: Path | None = typer.Option(None, "--settings"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.startup import default_config, registration_status, supervisor_status

    path = settings or default_config()
    _emit_result(lambda: registration_status(path) | {"supervisor": supervisor_status(path)}, as_json)


@startup_app.command("stop")
def startup_stop_command(
    settings: Path | None = typer.Option(None, "--settings"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.startup import default_config, request_stop

    _emit_result(lambda: request_stop(settings or default_config()), as_json)


@exports_app.command("ingest")
def provider_export_ingest(
    path: Path,
    provider: str = typer.Option("auto", "--provider"),
    source: str = typer.Option("account-export", "--source"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.provider_exports import ingest_export

    _emit_result(
        lambda: ingest_export(path, SQLiteStore(store or default_store()), provider=provider, namespace=source),
        as_json,
    )


@exports_app.command("watch")
def provider_export_watch(
    directory: Path,
    source: str = typer.Option("account-export", "--source"),
    store: Path | None = typer.Option(None, "--store"),
    background: bool = typer.Option(False, "--background"),
    interval: float = typer.Option(30.0, "--interval"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.provider_exports import ExportDirectoryAdapter

    def operation():
        if not directory.is_dir():
            raise ContextError("Export watcher requires an existing directory")
        adapter = ExportDirectoryAdapter([directory], namespace=source)
        memory = SQLiteStore(store or default_store())
        if background:
            return start_capture(adapter, memory, interval=interval)
        run_capture(adapter, memory, interval=interval)
        return capture_status(memory.path, "exports")

    _emit_result(operation, as_json)


@artifacts_app.command("status")
def artifacts_status(
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.artifacts import status
    from aegis.context.file_artifacts import status as files_status

    _emit_result(
        lambda: status(SQLiteStore(store or default_store())) | {"file_artifacts": files_status(SQLiteStore(store or default_store()))},
        as_json,
    )


@artifacts_app.command("export")
def artifact_export(
    digest: str,
    output: Path = typer.Option(..., "--output"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.artifacts import export_image

    _emit_result(lambda: export_image(SQLiteStore(store or default_store()), digest, output), as_json)


@artifacts_app.command("files")
def artifact_files(
    search: str = typer.Option("", "--search"),
    conversation: str | None = typer.Option(None, "--conversation"),
    limit: int = typer.Option(50, "--limit"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.file_artifacts import list_files

    _emit_result(
        lambda: list_files(SQLiteStore(store or default_store()), search=search, conversation=conversation, limit=limit),
        as_json,
    )


@artifacts_app.command("export-file")
def artifact_export_file(
    digest: str,
    output: Path = typer.Option(..., "--output"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.file_artifacts import export_file

    _emit_result(lambda: export_file(SQLiteStore(store or default_store()), digest, output), as_json)


@artifacts_app.command("reconcile-remote")
def artifact_reconcile_remote(
    host: str | None = typer.Option(None, "--host"),
    apply: bool = typer.Option(False, "--apply"),
    store: Path | None = typer.Option(None, "--store"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.artifacts import reconcile_remote_pending

    _emit_result(lambda: reconcile_remote_pending(SQLiteStore(store or default_store()), host=host, apply=apply), as_json)


@remote_app.command("connect")
def remote_connect(
    host: str,
    remote_python: str = typer.Option(..., "--remote-python"),
    remote_store: str = typer.Option(..., "--remote-store"),
    store: Path | None = typer.Option(None, "--store"),
    settings: Path | None = typer.Option(None, "--settings"),
    images: bool = typer.Option(False, "--images"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.remote import configure

    _emit_result(
        lambda: configure(
            host, remote_python, remote_store, store=store, path=settings, apply=apply, image_delivery=images
        ),
        as_json,
    )


@remote_app.command("status")
def remote_status_command(host: str, as_json: bool = typer.Option(False, "--json")) -> None:
    from aegis.context.remote import settings_path, status

    _emit_result(lambda: status(settings_path(host)), as_json)


@remote_app.command("code-status")
def remote_code_status_command(
    host: str,
    probe: bool = typer.Option(False, "--probe"),
    code_root: str | None = typer.Option(None, "--code-root"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.remote_code import inspect

    _emit_result(lambda: inspect(host, probe=probe, code_root=code_root), as_json)


@remote_app.command("start")
def remote_start_command(host: str, as_json: bool = typer.Option(False, "--json")) -> None:
    from aegis.context.remote import settings_path, start_receiver

    _emit_result(lambda: start_receiver(settings_path(host)), as_json)


@remote_app.command("stop")
def remote_stop_command(host: str, as_json: bool = typer.Option(False, "--json")) -> None:
    from aegis.context.remote import settings_path, stop_receiver

    _emit_result(lambda: stop_receiver(settings_path(host)), as_json)


@remote_app.command("sync")
def remote_sync_command(host: str, as_json: bool = typer.Option(False, "--json")) -> None:
    from aegis.context.remote import load_settings, paths, settings_path, sync_once

    def operation():
        path = settings_path(host)
        with capture_lock(paths(path)["lock"]):
            return sync_once(load_settings(path))

    _emit_result(operation, as_json)


@remote_app.command("autostart")
def remote_autostart_command(
    host: str,
    disable: bool = typer.Option(False, "--disable"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.remote import logon, settings_path

    _emit_result(lambda: logon(settings_path(host), enable=not disable, apply=apply), as_json)


@remote_app.command("transport")
def remote_transport_command(
    host: str,
    interface_index: int | None = typer.Option(None, "--interface-index"),
    local_ipv4: str | None = typer.Option(None, "--local-ipv4"),
    target_ipv4: str | None = typer.Option(None, "--target-ipv4"),
    target_port: int = typer.Option(22, "--target-port"),
    interface_guid: str | None = typer.Option(None, "--interface-guid"),
    renew_local_ipv4: bool = typer.Option(False, "--renew-local-ipv4"),
    approved_interface_guids: list[str] = typer.Option(None, "--approved-interface-guid"),
    system: bool = typer.Option(False, "--system"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.remote import settings_path
    from aegis.context.remote_transport import update_transport
    from aegis.context.ssh_transport import InterfaceTransport

    def operation():
        if system and (
            renew_local_ipv4
            or approved_interface_guids
            or any(v is not None for v in (interface_index, local_ipv4, target_ipv4, interface_guid))
        ):
            raise ContextError("Choose system or an explicit interface transport")
        if not system and any(v is None for v in (interface_index, local_ipv4, target_ipv4)):
            raise ContextError("Explicit interface index, local IPv4 and target IPv4 required")
        transport = (
            None
            if system
            else InterfaceTransport(
                interface_index=interface_index,
                local_ipv4=local_ipv4,
                target_ipv4=target_ipv4,
                target_port=target_port,
                interface_guid=interface_guid,
                renew_local_ipv4=renew_local_ipv4,
                approved_interface_guids=approved_interface_guids or [],
            )
        )
        return update_transport(settings_path(host), transport, apply=apply)

    _emit_result(operation, as_json)


@remote_app.command("transport-rollback")
def remote_transport_rollback_command(
    host: str,
    journal: Path = typer.Option(..., "--journal"),
    apply: bool = typer.Option(False, "--apply"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    from aegis.context.remote import settings_path
    from aegis.context.remote_transport import rollback_transport

    _emit_result(lambda: rollback_transport(settings_path(host), journal, apply=apply), as_json)
