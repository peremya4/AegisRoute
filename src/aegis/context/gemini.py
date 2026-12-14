"""Bounded, read-only replay of Gemini CLI's append-only session JSONL.

Only visible message content is retained. Replay is needed because later records
can patch, remove, reorder or rewind earlier messages, including across polls.
"""
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import stat

from aegis.context.models import Conversation, NormalizedConversation, Origin
from aegis.context.safety import ContextError, checked_path, check_text, is_reparse_or_symlink

MAX_LINE = 12 * 1024 * 1024
MAX_SESSION = 32 * 1024 * 1024


def default_roots():
    root = checked_path(Path.home() / ".gemini" / "tmp")
    try:
        with os.scandir(root) as entries:
            projects = sorted((Path(entry.path) for entry in entries
                               if entry.is_dir(follow_symlinks=False)
                               and re.fullmatch(r"[0-9a-f]{64}", entry.name)
                               and not is_reparse_or_symlink(entry.stat(follow_symlinks=False))))
        return [checked_path(project / "chats") for project in projects
                if (project / "chats").exists()]
    except OSError:
        return []


def session_file(name):
    return name.startswith("session-") and name.endswith(".jsonl")


def visible_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    return "\n".join(part if isinstance(part, str) else part["text"]
                     for part in content if isinstance(part, str) or (
                         isinstance(part, dict) and isinstance(part.get("text"), str)
                         and not part.get("thought") and not part.get("thoughtSignature")
                         and not any(key in part for key in ("functionCall", "functionResponse", "inlineData", "fileData"))))


def read_session(adapter, path, previous):
    from aegis.context.native import SESSION_ID, date
    path = checked_path(path)
    before = path.stat()
    if before.st_size > MAX_SESSION:
        raise ContextError("Gemini session exceeds bounded replay limit")
    details = {"invalid_records": 0, "oversize_records": 0, "rewritten_sources": 0,
               "out_of_scope_files": 0, "unknown_scope_files": 0}
    records, info = {}, {}
    offset, discarding, consumed = 0, False, 0

    def add(record, start, target=None):
        if not isinstance(record, dict):
            raise ValueError("Invalid Gemini message")
        identity = record.get("id")
        if not isinstance(identity, str) or not 0 < len(identity) <= 200:
            raise ValueError("Invalid Gemini message identity")
        if (record.get("type") not in {"user", "gemini", "info", "error", "warning"}
                or not isinstance(record.get("content"), (str, list, dict))):
            raise ValueError("Invalid Gemini message shape")
        if target is None:
            target = records
        # Store only the fields used for visible-message normalization.
        target[identity] = ({"id": identity, "type": record["type"],
                             "content": visible_content(record["content"]),
                             "timestamp": record.get("timestamp")}, start)

    def patch(update, start):
        if isinstance(update, dict) and isinstance(update.get("id"), str):
            identity = update["id"]
            if identity in records and "content" in update:
                record = dict(records[identity][0])
                record["content"] = visible_content(update["content"])
                records[identity] = record, start

    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_dev != before.st_dev
                or opened.st_ino != before.st_ino or opened.st_size != before.st_size
                or opened.st_mtime_ns != before.st_mtime_ns):
            raise ContextError("Gemini source changed before replay")
        while True:
            start = stream.tell()
            raw = stream.readline(MAX_LINE + 1)
            if not raw:
                break
            consumed += len(raw)
            if consumed > MAX_SESSION:
                raise ContextError("Gemini session exceeds bounded replay limit")
            if discarding or len(raw) > MAX_LINE:
                if not discarding:
                    details["oversize_records"] += 1
                discarding = not raw.endswith(b"\n")
                if not discarding:
                    offset = stream.tell()
                continue
            if not raw.endswith(b"\n"):
                break
            offset = stream.tell()
            try:
                record = json.loads(raw)
                if not isinstance(record, dict):
                    raise ValueError("Invalid Gemini record")
                if not info and not (isinstance(record.get("sessionId"), str)
                                     and isinstance(record.get("projectHash"), str)):
                    raise ContextError("Gemini session header is missing/unrecognized")
                metadata = record.get("$set", record)
                if not isinstance(metadata, dict):
                    raise ValueError("Invalid Gemini metadata")
                if "sessionId" in metadata:
                    sid = metadata["sessionId"]
                    if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                        raise ContextError("Unrecognized Gemini session identity")
                    check_text(sid)
                    if info.get("id") not in (None, sid):
                        raise ContextError("Gemini session identity changed during replay")
                    info["id"] = sid
                if "projectHash" in metadata:
                    project = metadata["projectHash"]
                    if not isinstance(project, str) or not re.fullmatch(r"[0-9a-f]{64}", project):
                        raise ContextError("Unrecognized Gemini project metadata")
                    if info.get("project_hash") not in (None, project):
                        raise ContextError("Gemini project identity changed during replay")
                    info["project_hash"] = project
                if metadata.get("kind") not in (None, "main"):
                    raise ContextError("Gemini subagent capture is unsupported")
                if isinstance(metadata.get("startTime"), str):
                    timestamp = date(metadata["startTime"])
                    if timestamp is not None:
                        info["timestamp"] = timestamp.isoformat()
                if "$rewindTo" in record:
                    target = record["$rewindTo"]
                    ids = list(records)
                    if isinstance(target, str) and target in records:
                        for identity in ids[ids.index(target):]:
                            del records[identity]
                    else:
                        records.clear()
                elif "$patch" in record:
                    changes = record["$patch"]
                    if not isinstance(changes, dict):
                        raise ValueError("Invalid Gemini patch")
                    patch(changes, start)
                    for update in changes.get("updates", []) if isinstance(changes.get("updates"), list) else []:
                        patch(update, start)
                    for identity in changes.get("removeIds", []) if isinstance(changes.get("removeIds"), list) else []:
                        if isinstance(identity, str):
                            records.pop(identity, None)
                    order = changes.get("orderIds")
                    if isinstance(order, list):
                        tail = {key: records[key] for key in order if isinstance(key, str) and key in records}
                        records = {**{key: value for key, value in records.items() if key not in tail}, **tail}
                elif "messages" in metadata and isinstance(metadata["messages"], list):
                    replacement = {}
                    for message in metadata["messages"]:
                        add(message, start, replacement)
                    records = replacement
                elif "id" in record:
                    add(record, start)
            except ContextError:
                raise
            except (ValueError, RecursionError):
                details["invalid_records"] += 1
        after = os.fstat(stream.fileno())
    current = checked_path(path).stat()
    signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
    if signature(before) != signature(after) or signature(before) != signature(current):
        raise ContextError("Gemini source changed during replay; no cursor committed")
    if offset and (not info.get("id") or not info.get("project_hash")):
        raise ContextError("Gemini session header is missing/unrecognized")
    identity = [before.st_dev, before.st_ino]
    details["rewritten_sources"] = int(bool(previous) and (
        previous.get("file_identity") != identity or before.st_size <= previous.get("size", -1)))
    messages = [message for record, start in records.values()
                if (message := adapter._extract(record, info, start)) is not None]
    delta = None
    if messages and info.get("id"):
        title = next((m.text.splitlines()[0][:150] for m in messages if m.role == "user"), info["id"])
        delta = NormalizedConversation(adapter="gemini-cli", provider="gemini-cli", namespace=adapter.namespace,
            source_ref="gemini-cli-session:" + info["id"],
            conversation=Conversation(id=info["id"], title=title, created_at=date(info.get("timestamp")),
                                      updated_at=messages[-1].timestamp, messages=messages),
            origin=Origin(**adapter.machine, session_id=info["id"]))
    state = {"offset": offset, "size": before.st_size, "mtime": before.st_mtime_ns,
             "file_identity": identity, "parser_revision": 2,
             "last_checked": datetime.now(timezone.utc).isoformat(), "info": info}
    return state, delta, details
