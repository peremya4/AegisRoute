"""Read official-client local transcripts only; no service requests or auth access."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat as stat_module
import time
from typing import Literal

from aegis.context.models import Conversation, Message, NormalizedConversation, Origin
from aegis.context.safety import ContextError, MAX_TEXT, checked_path, is_reparse_or_symlink, redact_text
from aegis.context.store import SQLiteStore
from aegis.context.adapters import CAPABILITIES

MAX_LINE = 12 * 1024 * 1024
PASS_BYTES = 32 * 1024 * 1024
SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
PROJECT_SCOPE_REVISION = 1


class ProjectScopeError(ContextError):
    """A selection binding changed; never downgrade it to a malformed record."""


class MessageIdentityError(ContextError):
    """Ambiguous source identity must not become a skipped record/cursor commit."""


class LegacyImageIdentityError(MessageIdentityError):
    """A bare legacy ID does not establish which physical source owns an image."""


class _PeerStates(dict):
    """One sync-pass snapshot; cache key parsing, never mutable identity state.

    All projects remain visible. Committed replacements are read from the dict
    every time, so a later file sees the exact current cutover/anchor.
    """
    def __init__(self, states):
        super().__init__(states)
        self._decoded = {}
        self._absolute_names = {}

    def parts(self, key):
        if key not in self._decoded:
            try:
                self._decoded[key] = json.loads(key)
            except (ValueError, TypeError):
                self._decoded[key] = None
        return self._decoded[key]

    def name(self, key, path):
        # Relative/root-relative legacy names depend on the current directory.
        # Preserve their original lookup-time semantics rather than caching them.
        if key in self._absolute_names:
            return self._absolute_names[key]
        name = os.path.normcase(os.path.abspath(path))
        if Path(path).is_absolute():
            self._absolute_names[key] = name
        return name


def absolute_workspace(value):
    # Desktop guest/WSL transcripts may contain POSIX workspace paths on Windows.
    return isinstance(value, str) and (Path(value).is_absolute() or PurePosixPath(value).is_absolute())


def source_roots(provider: str) -> list[Path]:
    if provider == "codex":
        home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        return [home / "sessions", home / "archived_sessions"]
    if provider == "claude-code":
        return [Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "projects"]
    if provider == "claude-desktop":
        from aegis.context.desktop_sources import default_roots
        return default_roots()
    if provider == "gemini-cli":
        from aegis.context.gemini import default_roots
        return default_roots()
    raise ContextError("Native capture providers: codex, claude-code, claude-desktop, gemini-cli")


def text_blocks(content, *, inline=None):
    if isinstance(content, str):
        return content, []
    texts, refs = [], []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type", "")).lower()
            if kind in {"text", "input_text", "output_text"} and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif kind in {"image", "input_image", "localimage", "local_image", "file"}:
                # Metadata only; never read files/browser DBs or retain data URLs/auth URLs.
                path = block.get("path")
                if isinstance(path, str) and len(path) < 1000 and "://" not in path:
                    refs.append("attachment-reference:" + path)
    from aegis.context.artifacts import inline_parts
    parts = inline_parts(content)
    refs.extend(part["reference"] for part in parts)
    if inline is not None:
        inline.extend(parts)
    return "\n".join(texts), refs


def date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def visible_codex_message(*records):
    # Legacy visible messages may omit phase/channel. Explicit private or
    # unknown channels/phases are never a user-visible acquisition source.
    return all(record.get("phase") in (None, "commentary", "final_answer", "final")
               and record.get("channel") in (None, "commentary", "final_answer", "final")
               for record in records)


def _store_file_signature(store_path: Path):
    """Cheap DB/WAL change fingerprint so idle passes avoid reloading thousands of cursors."""
    try:
        db_st = os.stat(store_path)
        with open(store_path, "rb") as stream:
            stream.seek(24)
            header = stream.read(16)
    except OSError:
        return None
    wal_path = Path(str(store_path) + "-wal")
    try:
        wal_st = os.stat(wal_path)
        # SQLite creates/removes an empty 0-byte -wal file on read-only open/close.
        wal_sig = (wal_st.st_size, wal_st.st_mtime_ns) if wal_st.st_size > 0 else None
    except OSError:
        wal_sig = None
    return (db_st.st_size, db_st.st_mtime_ns, header, wal_sig)


class NativeSessionAdapter:
    def __init__(self, provider: Literal["codex", "claude-code", "claude-desktop", "gemini-cli"], roots: list[Path] | None = None,
                 *, project: Path | None = None, namespace="local", machine=None):
        if provider not in {"codex", "claude-code", "claude-desktop", "gemini-cli"}:
            raise ContextError("Native capture providers: codex, claude-code, claude-desktop, gemini-cli")
        if provider == "gemini-cli" and project is not None:
            raise ContextError("Gemini project hashes do not identify workspace paths; select a project chats --root instead")
        self.provider = provider
        self._default_gemini_roots = provider == "gemini-cli" and not roots
        selected_roots = [] if self._default_gemini_roots else (roots if roots is not None else source_roots(provider))
        self.roots = [checked_path(p) for p in selected_roots]
        self.project = os.path.normcase(os.path.abspath(project)) if project else None
        self.namespace = namespace
        self.machine = machine or {"machine_id": "local:" + socket.gethostname(),
                                   "machine_name": socket.gethostname(), "runtime": "local"}
        self.capability = next(c for c in CAPABILITIES if c.adapter == provider)
        self._retry_after = {}
        self._image_retry_after = {}
        self._idle_cache = None
        self._discovered_stats = None

    def ingest(self, store, *, max_files=100, notify=None):
        return self.incremental_sync(store, max_files=max_files, notify=notify)

    def _discover_entries(self):
        seen = {}
        roots = source_roots(self.provider) if self._default_gemini_roots else self.roots
        if self.provider == "claude-desktop":
            from aegis.context.desktop_sources import project_roots
            roots = project_roots(self.roots)
        for root in roots:
            try:
                root = checked_path(root)
                root_info = os.lstat(root)
            except (ContextError, OSError):
                continue
            if is_reparse_or_symlink(root_info):
                continue
            if self.provider == "gemini-cli":
                from aegis.context.gemini import session_file
                if stat_module.S_ISREG(root_info.st_mode):
                    if session_file(root.name):
                        seen[root] = (root_info.st_size, root_info.st_mtime_ns)
                elif stat_module.S_ISDIR(root_info.st_mode):
                    try:
                        with os.scandir(root) as entries:
                            for entry in entries:
                                try:
                                    info = entry.stat(follow_symlinks=False)
                                except OSError:
                                    continue
                                if (stat_module.S_ISREG(info.st_mode) and not is_reparse_or_symlink(info)
                                        and session_file(entry.name)):
                                    seen[Path(entry.path)] = (info.st_size, info.st_mtime_ns)
                    except OSError:
                        continue
                continue
            if stat_module.S_ISREG(root_info.st_mode):
                if root.suffix == ".jsonl" and (self.provider != "codex" or root.name.startswith("rollout-")):
                    seen[root] = (root_info.st_size, root_info.st_mtime_ns)
                continue
            if not stat_module.S_ISDIR(root_info.st_mode):
                continue
            # os.scandir reuses WIN32_FIND_DATA without per-file CreateFile/stat calls;
            # every directory and file entry is still checked against symlinks/reparse points.
            stack = [str(root)]
            while stack:
                current = stack.pop()
                try:
                    with os.scandir(current) as entries:
                        for entry in entries:
                            try:
                                info = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if is_reparse_or_symlink(info):
                                continue
                            if stat_module.S_ISDIR(info.st_mode):
                                if entry.name in {"subagents", "tool-results", "file-history", "backups"}:
                                    continue
                                stack.append(entry.path)
                            elif entry.name.endswith(".jsonl") and (
                                self.provider != "codex" or entry.name.startswith("rollout-")
                            ):
                                seen[Path(entry.path)] = (info.st_size, info.st_mtime_ns)
                except OSError:
                    continue
        return sorted(((p, sz, mt) for p, (sz, mt) in seen.items()), key=lambda item: item[2], reverse=True)

    def discover(self):
        entries = self._discover_entries()
        self._discovered_stats = {path: (size, mtime) for path, size, mtime in entries}
        return [path for path, _, _ in entries]

    def _collect_entries(self):
        self._discovered_stats = None
        paths = self.discover()
        stats = self._discovered_stats
        self._discovered_stats = None
        if stats is not None:
            entries = []
            for path in paths:
                pair = stats.get(path)
                if pair is None:
                    info = path.stat()
                    pair = (info.st_size, info.st_mtime_ns)
                entries.append((path, pair[0], pair[1]))
            return entries
        return [(path, info.st_size, info.st_mtime_ns) for path in paths for info in (path.stat(),)]

    def _metadata(self, record, info):
        """Update selection metadata without touching message/text/image content."""
        if self.provider == "codex":
            payload = record.get("payload")
            if record.get("type") == "session_meta" and isinstance(payload, dict):
                for key in ("id", "cwd", "timestamp", "originator"):
                    if isinstance(payload.get(key), str):
                        info[key] = payload[key]
        else:
            if self.project is not None and (any(isinstance(record.get(key), str) and info.get(target) not in (None, record[key])
                                                for key, target in (("sessionId", "id"), ("cwd", "cwd")))):
                info.pop("title", None)
            if isinstance(record.get("sessionId"), str):
                info["id"] = record["sessionId"]
            if isinstance(record.get("cwd"), str):
                info["cwd"] = record["cwd"]

    def _project_matches(self, info):
        cwd = info.get("cwd")
        return self.project is None or (absolute_workspace(cwd)
                                       and os.path.normcase(os.path.abspath(cwd)) == self.project)

    def _primary_peers(self, states):
        # Peer metadata only: never open/resolve another source to infer an alias.
        for key, state in states.items():
            try:
                parts = states.parts(key) if isinstance(states, _PeerStates) else json.loads(key)
            except (ValueError, TypeError):
                continue
            if (not isinstance(parts, list) or len(parts) != 4 or parts[:2] != [self.provider, self.namespace]
                    or not isinstance(parts[3], str) or not isinstance(state, dict)):
                continue
            info = state.get("info", {})
            sid = info.get("id") if isinstance(info, dict) else None
            if state.get("scope_excluded") or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                # Exclusion EOF is not acquisition. Retain only a separately
                # recorded historical binding, so exclusion cannot erase it.
                state = state.get("identity_anchor")
                if state is None:
                    continue
                if not isinstance(state, dict):
                    raise MessageIdentityError("Invalid historical source anchor; no cursor committed")
                info = state.get("info", {})
                sid = info.get("id") if isinstance(info, dict) else None
                if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                    raise MessageIdentityError("Invalid historical session anchor; no cursor committed")
            offset = state.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise MessageIdentityError("Invalid primary identity metadata; no cursor committed")
            name = states.name(key, parts[3]) if isinstance(states, _PeerStates) else os.path.normcase(os.path.abspath(parts[3]))
            yield name, state

    @staticmethod
    def _identity_anchor(state):
        info = state.get("info", {})
        sid = info.get("id") if isinstance(info, dict) else None
        if state.get("scope_excluded") or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            return state.get("identity_anchor")
        return {**{key: state.get(key) for key in ("offset", "size", "mtime", "file_identity", "parser_revision", "message_identity")},
                "info": {"id": sid}}

    @staticmethod
    def _image_states(store):
        with store.connection() as db:
            if db is None or not db.execute("SELECT name FROM sqlite_master WHERE name='image_cursors'").fetchone():
                return {}
            return {row[0]: json.loads(row[1]) for row in db.execute("SELECT source,state FROM image_cursors")}

    def _source_context(self, path, stat, states, image_states, *, force_rewrite=False):
        name = os.path.normcase(os.path.abspath(path))
        physical = [stat.st_dev, stat.st_ino]
        peers = list(self._primary_peers(states))
        same = [state for peer, state in peers if peer == name]
        image_peers = list(self._primary_peers(image_states))
        same_images = [state for peer, state in image_peers if peer == name]
        history = same + same_images

        def token(identity, generation):
            return hashlib.sha256(json.dumps(["aegis-native-source-v1", self.provider, self.namespace,
                                               name, identity, generation]).encode()).hexdigest()

        def rewritten(state):
            # Parser replay alone is not a new physical/content generation.
            return (state.get("file_identity") != physical
                    or state.get("offset", 0) > stat.st_size
                    or (state.get("mtime") not in (None, stat.st_mtime_ns)
                        and stat.st_size <= state.get("size", -1)))

        contexts = []
        for state in history:
            context = state.get("message_identity")
            if context is None:
                continue
            fields = {"revision", "source", "file_identity", "generation", "cutover", "reject_before", "legacy_images_before"}
            identity = context.get("file_identity") if isinstance(context, dict) else None
            if (not isinstance(context, dict) or set(context) != fields or type(context["revision"]) is not int
                    or context["revision"] != 1 or not isinstance(identity, list) or len(identity) != 2
                    or any(type(n) is not int or n < 0 for n in identity)
                    or any(type(context[k]) is not int or context[k] < 0
                           for k in ("generation", "cutover", "reject_before", "legacy_images_before"))
                    or identity != state.get("file_identity")
                    or context["source"] != token(identity, context["generation"])):
                raise MessageIdentityError("Invalid source identity binding; no cursor committed")
            contexts.append((state, context))
        current = [context for state, context in contexts if not rewritten(state)]
        if current and not force_rewrite:
            generation = max(context["generation"] for context in current)
            current = [context for context in current if context["generation"] == generation]
            context = current[0]
            if any(value != context for value in current):
                raise MessageIdentityError("Conflicting source identity cutovers; no cursor committed")
            if any(state.get("message_identity") is None and not rewritten(state)
                   and state.get("offset", 0) > context["cutover"] for state in same):
                raise MessageIdentityError("Legacy acquisition passed the fixed cutover; no cursor committed")
            if any(state.get("message_identity") is None and not rewritten(state)
                   and state.get("offset", 0) > max(context["cutover"], context["legacy_images_before"])
                   for state in same_images):
                raise LegacyImageIdentityError("Legacy image acquisition passed the identity boundary; no cursor committed")
            return dict(context)
        # A known move/hardlink is not a proven alias. Real native IDs can still
        # upsert; ID-less replay requires a separately reviewed recovery decision.
        known_other_path = any(peer != name and state.get("file_identity") == physical
                               and state.get("offset", 0) > 0 for peer, state in peers + image_peers)
        replay = force_rewrite or any(rewritten(state) and state.get("offset", 0) > 0 for state in history) or known_other_path
        generation = max((context["generation"] for _, context in contexts), default=0) + 1 if replay else 0
        cutover = 0 if replay else max((state.get("offset", 0) for state in same), default=0)
        legacy_images = 0 if replay else max((state.get("offset", 0) for state in same_images
                                              if state.get("message_identity") is None and not rewritten(state)), default=0)
        return dict(revision=1, source=token(physical, generation), file_identity=physical,
                    generation=generation, cutover=cutover, reject_before=stat.st_size if replay else 0,
                    legacy_images_before=legacy_images if legacy_images > cutover else 0)

    def _legacy_image_ambiguous(self, path, info, offset, states, image_states):
        name = os.path.normcase(os.path.abspath(path))
        # A historical inode alone does not prove an alias rather than reuse.
        return any(peer != name and state.get("info", {}).get("id") == info.get("id")
                   and state.get("offset", 0) > offset
                   for peer, state in [*self._primary_peers(states), *self._primary_peers(image_states)])

    def _extract(self, record, info, offset, *, image_payloads=None, source_context=None):
        self._metadata(record, info)
        role, identity, content, timestamp = None, None, None, record.get("timestamp")
        if self.provider == "codex":
            payload = record.get("payload")
            if not isinstance(payload, dict):
                return None
            if record.get("type") == "session_meta":
                return None
            if record.get("type") == "event_msg" and payload.get("type") == "item_completed":
                item = payload.get("item", {})
                if not isinstance(item, dict):
                    return None
                kind = str(item.get("type", "")).lower()
                if (kind in {"usermessage", "agentmessage"} and info.get("originator") == "Codex Desktop"
                        and visible_codex_message(record, payload, item)):
                    role = "user" if kind == "usermessage" else "assistant"
                    identity, content = item.get("id"), item.get("content", item.get("text"))
            elif (record.get("type") == "event_msg" and info.get("originator") == "Codex Desktop"
                  and payload.get("type") in {"user_message", "agent_message"}
                  and visible_codex_message(record, payload)):
                # Earlier desktop app-server logs expose completed visible messages
                # here, alongside duplicate/injected response_items. client_id names
                # a client, not a message, so use a native ID or stable byte offset.
                role = "user" if payload["type"] == "user_message" else "assistant"
                identity, content = payload.get("id"), payload.get("message")
            elif (record.get("type") == "response_item" and payload.get("type") == "message"
                  and payload.get("role") in {"user", "assistant"}
                  and info.get("originator") != "Codex Desktop"
                  and visible_codex_message(record, payload)):
                role, identity, content = payload["role"], payload.get("id"), payload.get("content")
        elif self.provider == "gemini-cli":
            if record.get("type") in {"user", "gemini"}:
                role = "user" if record["type"] == "user" else "assistant"
                identity, content = record.get("id"), record.get("content")
        else:
            if record.get("type") == "custom-title" and isinstance(record.get("customTitle"), str):
                info["title"] = record["customTitle"][:1000]
            if record.get("type") in {"user", "assistant"} and not record.get("isSidechain"):
                message = record.get("message", {})
                if isinstance(message, dict):
                    role, identity, content = record["type"], record.get("uuid"), message.get("content")
        if not role:
            return None
        inline = []
        text, refs = text_blocks(content, inline=inline)
        if not text.strip():
            if not refs:
                return None
            text = "[AegisRoute: attached image/file reference; no accompanying text captured]"
        clean, redacted = redact_text(text)
        if len(clean) > MAX_TEXT:
            raise ContextError("Native message exceeds text limit")
        native_identity = isinstance(identity, str) and 0 < len(identity) <= 200
        event_ref = "byte:" + str(offset)
        if not native_identity:
            identity = "byte-" + str(offset)
            if source_context is not None:
                if offset < source_context["reject_before"]:
                    raise MessageIdentityError("ID-less source rewrite/alias is ambiguous; no cursor committed")
                if source_context["cutover"] <= offset < source_context["legacy_images_before"]:
                    raise LegacyImageIdentityError("Legacy image-only acquisition has no primary ownership; no cursor committed")
                if offset >= source_context["cutover"]:
                    identity = "source-" + source_context["source"] + "-byte-" + str(offset)
        if source_context is not None and (native_identity or offset >= source_context["cutover"]):
            event_ref = "source:" + source_context["source"] + ":byte:" + str(offset)
        if image_payloads is not None and role == "user":
            image_payloads.extend((identity, part) for part in inline)
        return Message(id=identity, role=role, text=clean, timestamp=date(timestamp), artifact_refs=refs,
                       source_event_ref=event_ref, redacted=redacted)

    def incremental_sync(self, store: SQLiteStore, *, max_files=100, notify=None):
        summary = {"provider": self.provider, "discovered": 0, "processed": 0, "messages": 0, "redacted_messages": 0,
                   "created": 0, "updated": 0, "unchanged": 0, "errors": 0, "oversize_records": 0,
                   "invalid_records": 0, "pending_files": 0, "rewritten_sources": 0, "failure_types": {},
                   "out_of_scope_files": 0, "unknown_scope_files": 0}
        entries = self._collect_entries()
        summary["discovered"] = len(entries)
        entries_sig = tuple((str(path), size, mtime) for path, size, mtime in entries)
        store_sig = _store_file_signature(store.path)
        run_local_images = self.provider in {"codex", "claude-code"} and self.machine.get("runtime") == "local"
        cache = self._idle_cache
        if (cache is not None and store_sig is not None
                and cache["store_path"] == str(store.path)
                and cache["store_sig"] == store_sig
                and cache["entries_sig"] == entries_sig
                and time.monotonic() < cache["refresh_at"]):
            if run_local_images:
                summary["inline_image_backfill"] = {"processed": 0, "images": 0, "pending_files": 0, "errors": 0, "failure_types": {}}
                summary["image_artifacts"] = dict(cache["image_artifacts"])
            return summary
        states = _PeerStates(store.capture_states())
        image_states = _PeerStates(self._image_states(store))
        pending = []
        for path, size, mtime in entries:
            key = json.dumps([self.provider, self.namespace, self.project, str(path)])
            previous = states.get(key, {})
            if (previous.get("size") != size or previous.get("mtime") != mtime
                    or previous.get("offset", 0) < size or previous.get("retry")
                    or previous.get("parser_revision") != 2
                    or (self.project is not None and previous.get("project_scope_revision") != PROJECT_SCOPE_REVISION)):
                pending.append((path, key, previous))
        eligible = [entry for entry in pending if self._retry_after.get(str(entry[0]), 0) <= time.monotonic()]
        summary["pending_files"] = max(0, len(pending) - max_files)
        summary["pending_files"] += min(max_files, len(pending)) - min(max_files, len(eligible))
        for path, key, previous in eligible[:max_files]:
            for attempt in (0, 1):
                try:
                    images = []
                    state, delta, details = self._read(path, previous, image_payloads=images,
                                                      source_states=states, image_states=image_states)
                    if delta is not None:
                        selected_count = len(delta.conversation.messages)
                        redacted_count = sum(m.redacted for m in delta.conversation.messages)
                    result = store.capture_commit(key, state, delta, image_payloads=images)
                    states[key] = state  # Later equivalent keys must see the committed cutover.
                    if delta is not None:
                        summary["messages"] += selected_count
                        summary["redacted_messages"] += redacted_count
                    summary["processed"] += 1
                    summary["pending_files"] += state["offset"] < state["size"]
                    for name in ("created", "updated", "unchanged"):
                        summary[name] += result[name]
                    for name, value in details.items():
                        summary[name] += value
                    if notify:
                        notify(summary)
                    self._retry_after.pop(str(path), None)
                    break
                except (OSError, ContextError, ValueError) as error:
                    retryable = isinstance(error, PermissionError) or bool(getattr(error, "retryable", False))
                    if retryable and attempt == 0:
                        time.sleep(0.05)
                        continue
                    summary["errors"] += 1
                    kind = type(error).__name__
                    summary["failure_types"][kind] = summary["failure_types"].get(kind, 0) + 1
                    self._retry_after[str(path)] = time.monotonic() + (2 if retryable else 60)
                    break
        if run_local_images:
            from aegis.context.artifacts import capture_images
            try:
                summary["inline_image_backfill"] = self.incremental_image_backfill(
                    store, max_files=4, discovered_entries=entries
                )
            except (ContextError, OSError, ValueError):
                summary["inline_image_backfill"] = {"state": "warning",
                    "detail": "Historical image pass failed; text preserved; retry on next pass"}
            try:
                summary["image_artifacts"] = capture_images(store)
            except (ContextError, OSError):
                summary["image_artifacts"] = {"state": "warning",
                    "detail": "Attached image pass failed; text preserved; retry on next pass"}
        idle_ok = (summary["processed"] == 0 and summary["pending_files"] == 0 and summary["errors"] == 0)
        if idle_ok and run_local_images:
            bf = summary.get("inline_image_backfill", {})
            ia = summary.get("image_artifacts", {})
            idle_ok = (bf.get("state") != "warning" and bf.get("pending_files", 1) == 0
                       and bf.get("errors", 1) == 0 and bf.get("processed", 1) == 0
                       and ia.get("state") != "warning" and ia.get("captured", 1) == 0
                       and ia.get("retry", 1) == 0)
        if idle_ok:
            after_sig = _store_file_signature(store.path)
            if after_sig is not None:
                self._idle_cache = {
                    "store_path": str(store.path),
                    "store_sig": after_sig,
                    "entries_sig": entries_sig,
                    "refresh_at": time.monotonic() + 300,
                    "image_artifacts": dict(summary["image_artifacts"]) if run_local_images else {},
                }
            else:
                self._idle_cache = None
        else:
            self._idle_cache = None
        return summary

    def _read(self, path, previous, *, image_payloads=None, images_only=False, source_states=None, image_states=None):
        if self.provider == "gemini-cli":
            from aegis.context.gemini import read_session
            return read_session(self, path, previous)
        path = checked_path(path)
        stat = path.stat()
        identity = [stat.st_dev, stat.st_ino]
        if source_states is None:
            source_states = {json.dumps([self.provider, self.namespace, self.project, str(path)]): previous}
        image_states = image_states or {}
        historical_anchor = self._identity_anchor(previous)
        state = dict(previous)
        state["info"] = dict(previous.get("info", {}))
        details = {"invalid_records": 0, "oversize_records": 0, "rewritten_sources": 0,
                   "out_of_scope_files": 0, "unknown_scope_files": 0}
        if previous and previous.get("parser_revision") != 2:
            state = {"info": {}}
            details["rewritten_sources"] = 1
        if (state.get("offset", 0) > stat.st_size or state.get("file_identity") not in (None, identity)
                or (state.get("mtime") not in (None, stat.st_mtime_ns) and stat.st_size <= state.get("size", -1))):
            state = {"info": {}}
            details["rewritten_sources"] = 1
        offset = state.get("offset", 0)
        consumed, messages = 0, {}
        selected_session = None
        source_context = None
        force_rewrite = False
        with path.open("rb") as stream:
            skip_body = False
            scoped_header = None
            scoped_info = None
            if self.project is not None and self.provider == "codex":
                # A previous cursor's cwd is not authority for a rewritten header.
                # Read only one bounded metadata line before seeking any body.
                header = stream.readline(MAX_LINE + 1)
                fresh = {}
                try:
                    parsed = json.loads(header) if len(header) <= MAX_LINE and header.endswith(b"\n") else None
                    if isinstance(parsed, dict) and parsed.get("type") == "session_meta":
                        self._metadata(parsed, fresh)
                except (ValueError, RecursionError):
                    pass
                known = (absolute_workspace(fresh.get("cwd"))
                         and isinstance(fresh.get("id"), str)
                         and SESSION_ID.fullmatch(fresh["id"]))
                if not known or not self._project_matches(fresh):
                    reason = "out_of_scope_files" if known else "unknown_scope_files"
                    details[reason] = 1
                    # Exclusion watermark, NOT evidence of acquired body bytes.
                    offset = stat.st_size
                    state["info"] = {}
                    state["scope_excluded"] = reason
                    state.pop("scope_header_sha256", None)
                    skip_body = True
                else:
                    digest = hashlib.sha256(header).hexdigest()
                    old_info = state["info"]
                    changed = (state.get("scope_excluded") or
                               any(old_info.get(k) != fresh.get(k) for k in ("id", "cwd", "originator")) or
                               state.get("scope_header_sha256") not in (None, digest))
                    if changed:
                        if previous:
                            details["rewritten_sources"] = 1
                            force_rewrite = not previous.get("scope_excluded") and bool(previous.get("offset", 0))
                        state["info"] = fresh
                        offset = len(header)
                        state.pop("discarding", None)
                    else:
                        state["info"].update(fresh)
                        offset = max(offset, len(header))
                    state.pop("scope_excluded", None)
                    state["scope_header_sha256"] = digest
                    scoped_header = header
                    scoped_info = dict(fresh) # binding snapshot, not the mutable per-record info
            if not skip_body:
                opened = os.fstat(stream.fileno())
                if ([opened.st_dev, opened.st_ino] != identity or opened.st_size < stat.st_size
                        or (opened.st_size == stat.st_size and opened.st_mtime_ns != stat.st_mtime_ns)):
                    raise MessageIdentityError("Source changed before stream binding; no cursor committed")
                stat = opened
                source_context = self._source_context(path, stat, source_states, image_states,
                                                       force_rewrite=force_rewrite)
            stream.seek(offset)
            while not skip_body and consumed < PASS_BYTES - MAX_LINE:
                start = stream.tell()
                raw = stream.readline(MAX_LINE + 1)
                if not raw:
                    break
                consumed += len(raw)
                if state.get("discarding") or len(raw) > MAX_LINE:
                    if not state.get("discarding"):
                        details["oversize_records"] += 1
                    state["discarding"] = not raw.endswith(b"\n")
                    offset = stream.tell()
                    continue
                if not raw.endswith(b"\n"):
                    break  # Writer has not published a complete record; retry after append.
                offset = stream.tell()
                try:
                    record = json.loads(raw)
                    if not isinstance(record, dict):
                        raise ValueError("record")
                    if self.project is not None:
                        self._metadata(record, state["info"])
                        if selected_session is not None and (state["info"].get("id") != selected_session
                                                             or not self._project_matches(state["info"])):
                            raise ProjectScopeError("Project session binding changed; no cursor committed")
                        if scoped_header is not None and record.get("type") == "session_meta":
                            # One selected source cannot change identity mid-pass.
                            if (any(state["info"].get(k) != scoped_info.get(k) for k in ("id", "originator"))
                                    or not self._project_matches(state["info"])):
                                raise ProjectScopeError("Project source metadata changed; no cursor committed")
                        if not self._project_matches(state["info"]):
                            continue
                        sid = state["info"].get("id")
                        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                            details["unknown_scope_files"] = 1
                            continue
                    parts = []
                    message = self._extract(record, state["info"], start, image_payloads=parts,
                                            source_context=source_context)
                    attached_user = message is not None and message.role == "user" and (
                        parts or any(ref.startswith("attachment-reference:") for ref in message.artifact_refs))
                    if (images_only and attached_user and message.source_event_ref == "byte:" + str(start)
                            and self._legacy_image_ambiguous(path, state["info"], start,
                                                              source_states, image_states)):
                        raise LegacyImageIdentityError("Legacy image source ownership is ambiguous; no cursor committed")
                    if message is not None and (not images_only or attached_user):
                        if self.project is not None:
                            binding = state["info"].get("id")
                            if selected_session not in (None, binding):
                                raise ProjectScopeError("Project session identity changed; no cursor committed")
                            selected_session = binding
                        messages[message.id] = message
                        if image_payloads is not None:
                            image_payloads.extend(parts)
                except (ProjectScopeError, MessageIdentityError):
                    raise
                except (ValueError, RecursionError):
                    details["invalid_records"] += 1
            if scoped_header is not None:
                # A seek inside BufferedReader can reuse stale read-ahead bytes.
                # Use a fresh checked reader for the pre-commit metadata check.
                with checked_path(path).open("rb") as latest:
                    if latest.readline(MAX_LINE + 1) != scoped_header:
                        raise ContextError("Project source header changed; no cursor committed")
        info = state["info"]
        session = info.get("id")
        if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
            if messages:
                raise ContextError("Native session identity is missing/unrecognized")
            session = None
        cwd = info.get("cwd")
        in_scope = self._project_matches(info)
        if not in_scope and image_payloads is not None:
            image_payloads.clear()
        delta = None
        if messages and session and in_scope:
            selected = list(messages.values())
            project_name = re.split(r"[/\\]", cwd.rstrip("/\\"))[-1] if isinstance(cwd, str) else None
            title = info.get("title") or next((m.text.splitlines()[0][:150] for m in selected if m.role == "user"), session)
            title, _ = redact_text(title)
            info["title"] = title
            conversation = Conversation(id=session, title=title, project=project_name,
                                        created_at=date(info.get("timestamp")) or selected[0].timestamp,
                                        updated_at=selected[-1].timestamp, messages=selected)
            namespace = self.namespace
            if self.provider == "claude-desktop":
                from aegis.context.desktop_sources import source_namespace
                namespace = source_namespace(self.namespace, self.roots, path)
            delta = NormalizedConversation(adapter=self.provider, namespace=namespace, provider=self.provider,
                                           source_ref=self.provider + "-session:" + session, conversation=conversation)
            if self.provider == "claude-desktop":
                # A local mirror does not establish the executing VM/host identity.
                delta.origin = Origin(machine_id="unknown", machine_name="unknown", runtime="unknown",
                                      capture_machine_id=self.machine.get("machine_id"),
                                      capture_machine_name=self.machine.get("machine_name"),
                                      workspace=cwd, session_id=session)
            elif self.machine:
                delta.origin = Origin(**self.machine, workspace=cwd, session_id=session)
        state.update(offset=offset, size=stat.st_size, mtime=stat.st_mtime_ns, file_identity=identity, parser_revision=2,
                     last_checked=datetime.now(timezone.utc).isoformat())
        if source_context is not None:
            state["message_identity"] = source_context
        if self.project is not None:
            state["project_scope_revision"] = PROJECT_SCOPE_REVISION
            if not in_scope:
                state["info"] = {}
        anchor = self._identity_anchor(state)
        if anchor is not None or historical_anchor is not None:
            state["identity_anchor"] = anchor if anchor is not None else historical_anchor
        totals = dict(previous.get("observations", {}))
        for name, value in details.items():
            totals[name] = totals.get(name, 0) + value
        totals["messages_selected"] = totals.get("messages_selected", 0) + (len(messages) if in_scope else 0)
        state["observations"] = totals
        return state, delta, details

    def incremental_image_backfill(self, store, *, max_files=4, discovered_entries=None):
        from aegis.context.artifacts import schema
        with store.connection(write=True) as db:
            schema(db)
            previous_states = _PeerStates({r[0]: json.loads(r[1]) for r in db.execute("SELECT source,state FROM image_cursors")})
        primary_states = _PeerStates(store.capture_states())
        result = {"processed": 0, "images": 0, "pending_files": 0, "errors": 0, "failure_types": {}}
        entries = discovered_entries if discovered_entries is not None else self._collect_entries()
        for path, size, mtime in entries:
            key = json.dumps([self.provider, self.namespace, self.project, str(path)])
            previous = previous_states.get(key, {})
            if previous.get("image_revision") != 2:
                previous = {}  # Image-only rescan for typed file references; never primary text cursor.
            if (previous.get("size") == size and previous.get("mtime") == mtime
                    and previous.get("offset", 0) >= size
                    and (self.project is None or previous.get("project_scope_revision") == PROJECT_SCOPE_REVISION)):
                continue
            result["pending_files"] += 1
            if result["processed"] >= max_files or time.monotonic() < self._image_retry_after.get(str(path), 0):
                continue
            try:
                images = []
                state, delta, _ = self._read(path, previous, image_payloads=images, images_only=True,
                                           source_states=primary_states, image_states=previous_states)
                state["image_revision"] = 2
                with store.connection(write=True) as db:
                    if delta:
                        metadata = db.execute("SELECT json_extract(data,'$.conversation.title','$.conversation.project','$.conversation.topic','$.conversation.updated_at') FROM conversations WHERE id=?", (delta.local_id,)).fetchone()
                        changed = metadata is None
                        if metadata:
                            old = json.loads(metadata[0])
                            delta.conversation.title, delta.conversation.project, delta.conversation.topic = old[:3]
                            old_date = date(old[3])
                            if old_date and (delta.conversation.updated_at is None or old_date > delta.conversation.updated_at):
                                delta.conversation.updated_at = old_date
                            ids = [m.id for m in delta.conversation.messages]
                            known = {m.id: m for m in (Message.model_validate_json(r[0]) for r in db.execute(
                                "SELECT m.value FROM conversations c,json_each(c.data,'$.conversation.messages') m WHERE c.id=? AND json_extract(m.value,'$.id') IN (SELECT value FROM json_each(?))",
                                (delta.local_id, json.dumps(ids))))}
                            # Historical attachment discovery enriches an existing
                            # message, without replaying older text over a newer edit.
                            for i, message in enumerate(delta.conversation.messages):
                                if message.id in known:
                                    retained = known[message.id]
                                    references = list(dict.fromkeys([*retained.artifact_refs, *message.artifact_refs]))
                                    changed |= retained.artifact_refs != references
                                    retained.artifact_refs = references
                                    delta.conversation.messages[i] = retained
                                else:
                                    changed = True
                        from aegis.context.artifacts import index_record
                        index_record(db, delta, source_side=store.journal)
                        if changed:
                            if store.journal:
                                store._journal(db, delta)
                            store._merge_capture(db, delta)
                        from aegis.context.artifacts import save_inline
                        save_inline(db, delta, images, journal=store.journal)
                    db.execute("INSERT OR REPLACE INTO image_cursors VALUES (?,?)", (key, json.dumps(state)))
                previous_states[key] = state
                result["images"] += sum(p["content"] is not None for _, p in images)
                result["processed"] += 1
                result["pending_files"] -= state["offset"] >= state["size"]
                self._image_retry_after.pop(str(path), None)
            except (ContextError, OSError, ValueError) as error:
                result["errors"] += 1
                kind = type(error).__name__
                result["failure_types"][kind] = result["failure_types"].get(kind, 0) + 1
                result["processed"] += 1
                self._image_retry_after[str(path)] = time.monotonic() + 60
        return result
