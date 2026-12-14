from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import subprocess
from typing import Literal, Protocol

from pydantic import ValidationError

from aegis.context.models import Conversation, ConversationExport, Message, NormalizedConversation
from aegis.context.safety import ContextError, MAX_INPUT, MAX_RECORDS, checked_path, check_fields, read_text


@dataclass(frozen=True)
class Capability:
    adapter: str
    status: Literal["manual_import", "local_source", "export_import", "researched", "unsupported"]
    automatic_sync: bool
    detail: str


CAPABILITIES = (
    Capability("generic", "manual_import", False, "Versioned JSON or UTF-8 text, explicit files only"),
    Capability("project", "local_source", False, "Explicit rescan of Git-tracked documentation"),
    Capability("claude-code", "local_source", True, "Native transcript capture beside the agent; local or approved SSH delivery"),
    Capability("codex", "local_source", True, "Native Desktop/CLI rollout capture beside the agent; local or approved SSH delivery"),
    Capability("exports", "export_import", True, "Official user-downloaded conversation export archive watcher and ingestion"),
    Capability("claude-desktop", "local_source", True, "Native transcripts mirrored in local Claude Desktop agent session folders"),
    Capability("gemini-cli", "local_source", True, "Opt-in read-only Gemini CLI session JSONL; bounded replay on change"),
)


class ExportAdapter(Protocol):
    capability: Capability

    def discover(self, source: Path) -> list[Path]: ...
    def normalize(self, source: Path, namespace: str) -> list[NormalizedConversation]: ...
    def ingest(self, source: Path, namespace: str) -> list[NormalizedConversation]: ...
    def incremental_sync(self, source: Path, namespace: str) -> list[NormalizedConversation]: ...


class ProviderAdapter(Protocol):
    """Acquisition contract; provider adapters obtain data, not only parse exports."""
    capability: Capability

    def discover(self) -> list[Path]: ...
    def ingest(self, store, *, max_files=100, notify=None) -> dict: ...
    def incremental_sync(self, store, *, max_files=100, notify=None) -> dict: ...


def load_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ContextError("Duplicate JSON key")
            result[key] = value
        return result
    try:
        result = json.loads(text, object_pairs_hook=pairs)
        check_fields(result)
        return result
    except (ValueError, RecursionError) as error:
        if isinstance(error, ContextError):
            raise
        raise ContextError("Invalid conversation JSON") from None


class GenericAdapter:
    capability = CAPABILITIES[0]

    def discover(self, source):
        source = checked_path(source)
        if source.suffix.lower() not in {".json", ".txt", ".md"}:
            raise ContextError("Generic import expects .json, .txt or .md")
        return [source]

    def normalize(self, source, namespace):
        source = self.discover(source)[0]
        text = read_text(source)
        try:
            if source.suffix.lower() == ".json":
                export = ConversationExport.model_validate(load_json(text))
            else:
                conversation = Conversation(id=hashlib.sha256(text.encode()).hexdigest(), title=source.stem,
                                            messages=[Message(id="text", role="document", text=text)])
                export = ConversationExport(schema_version=1, provider="generic-text", conversations=[conversation])
            return [NormalizedConversation(adapter="generic", namespace=namespace, provider=export.provider,
                                           source_ref="export:" + source.name, conversation=c) for c in export.conversations]
        except ValidationError as error:
            locations = [".".join(str(p) for p in e["loc"]) + " (" + e["type"] + ")"
                         for e in error.errors(include_input=False, include_context=False)[:8]]
            raise ContextError("Invalid context schema: " + "; ".join(locations)) from None

    def ingest(self, source, namespace):
        return self.normalize(source, namespace)

    def incremental_sync(self, source, namespace):
        return self.normalize(source, namespace)


class ProjectAdapter:
    capability = CAPABILITIES[1]

    def discover(self, source):
        root = checked_path(source)
        if not root.is_dir():
            raise ContextError("Project source must be a Git repository directory")
        try:
            result = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True,
                                    timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise ContextError("Cannot inspect Git-tracked project documents") from None
        if result.returncode or len(result.stdout) > MAX_INPUT:
            raise ContextError("Cannot inspect Git-tracked project documents")
        try:
            names = result.stdout.decode("utf-8").split("\0")
        except UnicodeError:
            raise ContextError("Project paths must be UTF-8") from None
        paths = []
        for name in names:
            relative = Path(name)
            if not name or relative.is_absolute() or ".." in relative.parts:
                continue
            # Explicit document allowlist, not a recursive project backup.
            allowed = (len(relative.parts) == 1 and relative.name.lower() in {"readme.md", "architecture.md", "decisions.md"}
                       or relative.parts[0] == "docs" and relative.suffix.lower() in {".md", ".txt"})
            if allowed:
                path = checked_path(root / relative)
                if not path.is_relative_to(root):
                    raise ContextError("Project path leaves source root")
                paths.append(path)
        if len(paths) > MAX_RECORDS:
            raise ContextError("Project document limit exceeded")
        return sorted(paths)

    def normalize(self, source, namespace):
        root = checked_path(source)
        records, total = [], 0
        for path in self.discover(root):
            text = read_text(path)
            total += len(text.encode())
            if total > MAX_INPUT:
                raise ContextError("Project documentation exceeds total input limit")
            if not text.strip():
                continue
            relative = path.relative_to(root).as_posix()
            conversation = Conversation(id=relative, title=relative, project=namespace,
                                        messages=[Message(id="document", role="document", text=text,
                                                          artifact_refs=[relative])])
            records.append(NormalizedConversation(adapter="project", namespace=namespace, provider="local-project",
                                                   source_ref="repository:" + relative, conversation=conversation))
        return records

    def ingest(self, source, namespace):
        return self.normalize(source, namespace)

    def incremental_sync(self, source, namespace):
        return self.normalize(source, namespace)
