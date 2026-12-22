"""Managed local cross-agent handoff bundles with SHA-256 provenance."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid

from aegis.context.safety import ContextError, checked_path, publish
from aegis.context.store import SQLiteStore, data_directory, default_store
from aegis.context.transfer import handoff as build_handoff_markdown

HANDOFF_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
SUPPORTED_TARGETS = frozenset({"codex", "claude", "chatgpt", "generic"})


def default_handoffs_dir() -> Path:
    return checked_path(data_directory() / "handoffs")


def _validate_handoff_id(handoff_id: str) -> str:
    if not isinstance(handoff_id, str) or not HANDOFF_ID_RE.fullmatch(handoff_id):
        raise ContextError("Invalid handoff ID format")
    return handoff_id


def create_handoff_bundle(
    *,
    target: str,
    task: str | None = None,
    topic: str | None = None,
    project: str | None = None,
    provider: str | None = None,
    conversation: str | None = None,
    workspace: str | None = None,
    budget: int = 12_000,
    store: Path | None = None,
    handoffs_dir: Path | None = None,
) -> dict:
    """Assemble and atomically persist a local provenance-backed handoff bundle."""
    if target not in SUPPORTED_TARGETS:
        raise ContextError(f"Unsupported handoff target {target!r}; choose from: {', '.join(sorted(SUPPORTED_TARGETS))}")
    store_path = checked_path(store or default_store())
    content = build_handoff_markdown(
        SQLiteStore(store_path),
        target,
        task=task,
        topic=topic,
        project=project,
        provider=provider,
        budget=budget,
        conversation=conversation,
        workspace=workspace,
    )
    created_at = datetime.now(timezone.utc)
    handoff_id = f"{created_at.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
    root = checked_path(handoffs_dir or default_handoffs_dir())
    bundle_dir = root / handoff_id
    bundle_dir.mkdir(parents=True, exist_ok=True)

    markdown_bytes = content.encode("utf-8")
    markdown_path = bundle_dir / "handoff.md"
    publish(markdown_path, markdown_bytes)

    meta = {
        "schema_version": 1,
        "handoff_id": handoff_id,
        "created_at": created_at.isoformat(),
        "target": target,
        "task": task,
        "topic": topic,
        "project": project,
        "provider": provider,
        "workspace": workspace,
        "budget": budget,
        "bytes": len(markdown_bytes),
        "sha256": hashlib.sha256(markdown_bytes).hexdigest(),
        "markdown_path": str(markdown_path),
        "transmitted": False,
    }
    meta_path = bundle_dir / "meta.json"
    publish(meta_path, (json.dumps(meta, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return meta


def list_handoff_bundles(*, handoffs_dir: Path | None = None, limit: int = 20) -> list[dict]:
    if not 1 <= limit <= 200:
        raise ContextError("Handoff list limit must be between 1 and 200")
    root = checked_path(handoffs_dir or default_handoffs_dir())
    if not root.is_dir():
        return []
    bundles = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        if entry.is_symlink() or not entry.is_dir() or not HANDOFF_ID_RE.fullmatch(entry.name):
            continue
        try:
            meta_path = checked_path(entry / "meta.json")
        except ContextError:
            continue
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("handoff_id") == entry.name:
            bundles.append(meta)
            if len(bundles) >= limit:
                break
    return bundles


def read_handoff_bundle(handoff_id: str, *, handoffs_dir: Path | None = None) -> dict:
    hid = _validate_handoff_id(handoff_id)
    root = checked_path(handoffs_dir or default_handoffs_dir())
    bundle_dir = checked_path(root / hid)
    meta_path = checked_path(bundle_dir / "meta.json")
    markdown_path = checked_path(bundle_dir / "handoff.md")
    if not meta_path.is_file() or not markdown_path.is_file():
        raise ContextError(f"Handoff bundle {hid!r} not found")
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        raw = markdown_path.read_bytes()
    except (OSError, ValueError) as exc:
        raise ContextError(f"Handoff bundle {hid!r} metadata or content is unreadable") from exc
    if not isinstance(meta, dict):
        raise ContextError(f"Handoff bundle {hid!r} metadata is malformed")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if meta.get("sha256") != actual_sha:
        raise ContextError(f"Handoff bundle {hid!r} failed SHA-256 integrity verification")
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContextError(f"Handoff bundle {hid!r} content is not valid UTF-8") from exc
    return {
        "meta": meta,
        "content": content,
        "markdown_path": str(markdown_path),
    }
