from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Protocol

from aegis.context.models import NormalizedConversation, Conversation, Message, SemanticItem
from aegis.context.safety import ContextError, checked_path, check_fields


def data_directory() -> Path:
    override = os.environ.get("AEGIS_DATA_DIR")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise ContextError("AEGIS_DATA_DIR must be an absolute directory")
        return checked_path(path)
    # MSIX parents can redirect LOCALAPPDATA even for unpackaged child Python.
    # User-home data is visible to the CLI, browser host and logon processes alike.
    if os.name == "nt":
        return Path.home() / ".aegisroute"
    return Path.home() / ".local" / "share" / "AegisRoute"


def default_store() -> Path:
    target = data_directory() / "context" / "context.sqlite3"
    if os.name == "nt" and not os.environ.get("AEGIS_DATA_DIR") and not target.exists():
        legacy_root = os.environ.get("LOCALAPPDATA")
        if legacy_root and (Path(legacy_root) / "AegisRoute" / "context" / "context.sqlite3").is_file():
            raise ContextError("Existing AegisRoute archive needs explicit relocation; use --store for the existing archive. No empty replacement created")
    return target


class LocalContextStore(Protocol):
    def ingest(self, records: list[NormalizedConversation]) -> dict: ...
    def status(self) -> dict: ...
    def query(self, text: str, *, project: str | None = None, topic: str | None = None,
              provider: str | None = None,
              limit: int = 8, budget: int = 12_000, conversation: str | None = None,
              workspace: str | None = None) -> dict: ...
    def export(self) -> dict: ...
    def capture_states(self) -> dict: ...
    def capture_commit(self, source_key: str, state: dict, delta: NormalizedConversation | None) -> dict: ...


class SQLiteStore:
    """Versioned plaintext backend; replaceable with an encrypted storage backend."""

    def __init__(self, path: Path, *, journal=False):
        self.path = checked_path(path)
        self.journal = journal

    @contextmanager
    def connection(self, *, write=False):
        if not self.path.exists() and not write:
            yield None
            return
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # Do not create database or schema for status/query of a missing store.
        connection = None
        try:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=" + ("rwc" if write else "ro"), uri=True, timeout=15)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            if write:
                # Independent readers must keep working during large backfills.
                # Both source and receiver stores are local filesystems.
                # The first concurrent creators can race with short-lived
                # readers of the empty file. Retry only this pre-transaction
                # setup, never a partially executed ingestion transaction.
                deadline = time.monotonic() + 15
                while True:
                    try:
                        mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
                        if mode.lower() != "wal":
                            mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                        break
                    except sqlite3.OperationalError as error:
                        if (getattr(error, "sqlite_errorcode", 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                            raise
                        time.sleep(.02)
                if mode.lower() != "wal":
                    raise ContextError("Context store requires a local filesystem supporting SQLite WAL")
            if not write:
                # Schema version and table inventory belong to the same snapshot.
                connection.execute("BEGIN")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ContextError("Unsupported local store schema version")
            if version == 0:
                if write:
                    # Serialize creation too, then re-read after acquiring the
                    # writer lock. No partially initialized schema is published.
                    connection.execute("BEGIN IMMEDIATE")
                    version = connection.execute("PRAGMA user_version").fetchone()[0]
                existing = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if version == 0:
                    if existing:
                        raise ContextError("Not an initialized AegisRoute context store")
                    if not write:
                        # A new writer may have created the empty file but not yet
                        # committed schema. Query is empty and creates nothing.
                        yield None
                        return
                    connection.execute("CREATE TABLE conversations (id TEXT PRIMARY KEY, digest TEXT NOT NULL, data TEXT NOT NULL, imported_at TEXT NOT NULL)")
                    connection.execute("CREATE VIRTUAL TABLE chunks USING fts5(conversation_id UNINDEXED, record_id UNINDEXED, kind UNINDEXED, title, text, project, topic, provider, tokenize='unicode61')")
                    connection.execute("PRAGMA user_version=1")
                if write:
                    connection.commit()
            # A single snapshot transaction also makes export/status read-consistent.
            if write:
                connection.execute("BEGIN IMMEDIATE")
            if write:
                connection.execute("CREATE TABLE IF NOT EXISTS capture_sources (source_key TEXT PRIMARY KEY, state TEXT NOT NULL)")
                if self.journal:
                    connection.execute("CREATE TABLE IF NOT EXISTS relay_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL)")
                    connection.execute("CREATE TABLE IF NOT EXISTS relay_meta (id INTEGER PRIMARY KEY, feed_id TEXT NOT NULL)")
                    import uuid
                    connection.execute("INSERT OR IGNORE INTO relay_meta VALUES (1,?)", (str(uuid.uuid4()),))
            yield connection
            if write:
                connection.commit()
        except sqlite3.Error as error:
            failure = ContextError("Local store operation failed; database details omitted")
            failure.retryable = (getattr(error, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            raise failure from None
        finally:
            if connection is not None:
                connection.close()

    def ingest(self, records):
        identities = [r.local_id for r in records]
        if len(set(identities)) != len(identities):
            raise ContextError("Duplicate normalized conversation ID in import")
        with self.connection(write=True) as db:
            return self._ingest(db, records)

    def _ingest(self, db, records):
        from aegis.context import chunk_index
        indexed = chunk_index.available(db)  # Never creates/enables the optional index.
        result = {"created": 0, "updated": 0, "unchanged": 0}
        for record in records:
            existing = db.execute("SELECT digest,data FROM conversations WHERE id=?" if indexed
                                  else "SELECT digest FROM conversations WHERE id=?", (record.local_id,)).fetchone()
            if existing and existing[0] == record.digest:
                result["unchanged"] += 1
                continue
            data = record.model_dump_json()
            db.execute("INSERT OR REPLACE INTO conversations VALUES (?,?,?,?)",
                       (record.local_id, record.digest, data, datetime.now(timezone.utc).isoformat()))
            if indexed:
                expected_rows = chunk_index.prior_count(existing[1], existing[0], record.local_id) if existing else None
                chunk_index.remove(db, record.local_id, existing[0] if existing else None, expected_rows)
            else:
                db.execute("DELETE FROM chunks WHERE conversation_id=?", (record.local_id,))
            conversation = record.conversation
            row_ids = []
            for item in [*conversation.messages, *conversation.items]:
                kind = getattr(item, "kind", getattr(item, "role", "message"))
                for start in range(0, len(item.text), 4000):
                    inserted = db.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?)",
                               (record.local_id, item.id, kind, conversation.title, item.text[start:start + 4000],
                                conversation.project or "", conversation.topic or "", record.provider))
                    if indexed and len(row_ids) <= chunk_index.MAX_ROWS:
                        row_ids.append(inserted.lastrowid)
            if indexed:
                chunk_index.remember(db, record.local_id, record.digest, row_ids)
            result["updated" if existing else "created"] += 1
        return result

    def capture_states(self):
        with self.connection() as db:
            if db is None or not db.execute("SELECT name FROM sqlite_master WHERE name='capture_sources'").fetchone():
                return {}
            return {row[0]: json.loads(row[1]) for row in db.execute("SELECT source_key,state FROM capture_sources")}

    def capture_commit(self, source_key, state, delta: NormalizedConversation | None, *, image_payloads=None):
        """Cursor and messages commit together. Retain memory on source truncation/deletion."""
        with self.connection(write=True) as db:
            result = {"created": 0, "updated": 0, "unchanged": 0}
            if delta is not None:
                from aegis.context.artifacts import index_record
                index_record(db, delta, source_side=self.journal)
                if self.journal:
                    self._journal(db, delta)
                result = self._merge_capture(db, delta)
                from aegis.context.artifacts import save_inline
                save_inline(db, delta, image_payloads, journal=self.journal)
            db.execute("INSERT OR REPLACE INTO capture_sources VALUES (?,?)", (source_key, json.dumps(state)))
            return result

    def export_commit(self, source_key, state, records):
        """A downloaded export and its checkpoint commit atomically; retain missing history."""
        with self.connection(write=True) as db:
            result = {"created": 0, "updated": 0, "unchanged": 0,
                      "messages_committed": 0, "redacted_messages_committed": 0}
            identities = set()
            for record in records:
                if record.local_id in identities:
                    raise ContextError("Duplicate conversation identity in provider export")
                identities.add(record.local_id)
                previous = db.execute("SELECT data FROM conversations WHERE id=?", (record.local_id,)).fetchone()
                prior_messages = {}
                if previous:
                    old = NormalizedConversation.model_validate_json(previous[0])
                    prior_messages = {m.id: m for m in old.conversation.messages}
                    before, after = old.conversation.updated_at, record.conversation.updated_at
                    # Unordered/older downloads cannot replace already dated content.
                    if before and (after is None or after < before):
                        known = {m.id for m in old.conversation.messages}
                        missing = [m for m in record.conversation.messages if m.id not in known]
                        if not missing:
                            result["unchanged"] += 1
                            continue
                        # A historical export can still fill an earlier gap. Keep
                        # newer metadata/text for every overlapping native ID.
                        record = old.model_copy(deep=True)
                        record.conversation.messages = missing
                changed = [m for m in record.conversation.messages if prior_messages.get(m.id) != m]
                merged = self._merge_capture(db, record)
                for key, count in merged.items():
                    result[key] += count
                if merged["created"] or merged["updated"]:
                    result["messages_committed"] += len(changed)
                    result["redacted_messages_committed"] += sum(m.redacted for m in changed)
            db.execute("INSERT OR REPLACE INTO capture_sources VALUES (?,?)", (source_key, json.dumps(state)))
            if source_key.startswith("provider-export:"):
                db.execute("DELETE FROM capture_sources WHERE source_key=?",
                           ("provider-export-rejected:" + source_key.removeprefix("provider-export:"),))
            return result

    def _merge_capture(self, db, delta):
        from aegis.context.artifacts import index_inline_refs
        index_inline_refs(db, delta)
        existing = db.execute("SELECT data FROM conversations WHERE id=?", (delta.local_id,)).fetchone()
        if existing:
            previous = NormalizedConversation.model_validate_json(existing[0])
            if delta.adapter == "gemini-cli":
                # Replay defines the current order. Retain historical messages
                # outside that view, then append the reconstructed live sequence.
                current = {m.id for m in delta.conversation.messages}
                historical = [m for m in previous.conversation.messages if m.id not in current]
                delta.conversation.messages = historical + delta.conversation.messages
            else:
                merged = {m.id: m for m in previous.conversation.messages}
                merged.update({m.id: m for m in delta.conversation.messages})
                delta.conversation.messages = list(merged.values())
            delta.conversation.items = previous.conversation.items
            delta.conversation.created_at = previous.conversation.created_at or delta.conversation.created_at
        delta = NormalizedConversation.model_validate(delta.model_dump(mode="json"))
        return self._ingest(db, [delta])

    def _journal(self, db, delta):
        # Journal cleaned acquisition deltas, not repeated complete conversations.
        # Chunk before merging so large histories have bounded relay pages.
        batch, size = [], 0
        def flush():
            part = delta.model_copy(deep=True)
            part.conversation.messages = list(batch)
            part.conversation.items = []
            NormalizedConversation.model_validate(part.model_dump(mode="json"))
            db.execute("INSERT INTO relay_events(data) VALUES (?)", (part.model_dump_json(),))
        for message in delta.conversation.messages:
            length = len(message.model_dump_json().encode("utf-8"))
            if batch and size + length > 512 * 1024:
                flush()
                batch, size = [], 0
            batch.append(message)
            size += length
        if batch:
            flush()

    def relay_page(self, after=0, *, max_bytes=4 * 1024 * 1024):
        if type(after) is not int or after < 0:
            raise ContextError("Invalid relay cursor")
        with self.connection() as db:
            if db is None or not db.execute("SELECT name FROM sqlite_master WHERE name='relay_meta'").fetchone():
                raise ContextError("Remote buffer has not been initialized")
            feed = db.execute("SELECT feed_id FROM relay_meta WHERE id=1").fetchone()[0]
            head = db.execute("SELECT COALESCE(MAX(seq),0) FROM relay_events").fetchone()[0]
            if after > head:
                raise ContextError("Relay cursor exceeds remote journal; source identity must be checked")
            events, used = [], 0
            for row in db.execute("SELECT seq,data FROM relay_events WHERE seq>? ORDER BY seq LIMIT 128", (after,)):
                length = len(row[1].encode("utf-8"))
                if length > max_bytes - 16384:
                    raise ContextError("Relay event exceeds bounded page size")
                if used + length > max_bytes - 16384:
                    break
                record = json.loads(row[1])
                # Native text feed v1 remains readable by the deployed v0.4
                # receiver during rolling upgrades. These later browser/mirror
                # provenance fields are optional and unused in native SSH logs.
                for message in record["conversation"]["messages"]:
                    for name in ("observed_at", "capture_state"):
                        if message.get(name) is None:
                            message.pop(name, None)
                if record.get("origin"):
                    for name in ("capture_machine_id", "capture_machine_name"):
                        if record["origin"].get(name) is None:
                            record["origin"].pop(name, None)
                events.append({"seq": row[0], "record": record})
                used += length
            return {"schema_version": 1, "feed_id": feed, "head": head, "events": events}

    def receive_page(self, source, page):
        """Validate completely, then commit the messages and acknowledgement together."""
        from aegis.context.remote import RelayPage
        from pydantic import ValidationError
        try:
            page = RelayPage.model_validate(page)
        except (ValidationError, ValueError):
            raise ContextError("Invalid remote context page; values omitted") from None
        with self.connection(write=True) as db:
            previous = db.execute("SELECT state FROM capture_sources WHERE source_key=?", (source,)).fetchone()
            previous = json.loads(previous[0]) if previous else {}
            if previous.get("feed_id") not in (None, page.feed_id):
                raise ContextError("Remote feed identity changed; acknowledgement refused")
            cursor = previous.get("cursor", 0)
            if page.head < cursor:
                raise ContextError("Remote journal regressed; acknowledgement refused")
            totals = {"created": 0, "updated": 0, "unchanged": 0, "events": 0}
            grouped = {}
            for event in page.events:
                if event.seq <= cursor:
                    continue
                if event.seq != cursor + 1:
                    raise ContextError("Remote journal gap; acknowledgement refused")
                # Preserve an explicitly observed reference even when a later
                # event in this page updates the same native message ID.
                from aegis.context.artifacts import index_inline_refs
                index_inline_refs(db, event.record)
                identity = event.record.local_id
                previous_delta = grouped.get(identity)
                if previous_delta:
                    messages = {m.id: m for m in previous_delta.conversation.messages}
                    messages.update({m.id: m for m in event.record.conversation.messages})
                    event.record.conversation.messages = list(messages.values())
                grouped[identity] = event.record
                totals["events"] += 1
                cursor = event.seq
            # A large conversation can span several journal events. Reindex it
            # once per page, while preserving event order and atomic acknowledgement.
            for record in grouped.values():
                result = self._merge_capture(db, record)
                for key, value in result.items():
                    totals[key] += value
            state = {"feed_id": page.feed_id, "cursor": cursor, "head": page.head,
                     "backlog_events": page.head - cursor, "last_success": datetime.now(timezone.utc).isoformat(),
                     "remote_capture": page.capture}
            db.execute("INSERT OR REPLACE INTO capture_sources VALUES (?,?)", (source, json.dumps(state)))
            return totals | state

    def status(self):
        with self.connection() as db:
            if db is None:
                return {"exists": False, "conversations": 0, "messages": 0, "items": 0, "schema_version": 1,
                        "encrypted": False}
            rows = db.execute("""SELECT json_extract(data,'$.namespace','$.provider',
                    '$.origin.machine_name','$.origin.runtime') AS meta,
                    json_array_length(data,'$.conversation.messages') AS messages,
                    json_array_length(data,'$.conversation.items') AS items, imported_at
                    FROM conversations""").fetchall()
            sources = {}
            for row in rows:
                meta = json.loads(row["meta"])
                check_fields(meta)
                key = (meta[0], meta[1])
                entry = sources.setdefault(key, {"namespace": meta[0], "provider": meta[1],
                    "machine": meta[2], "runtime": meta[3] or "unspecified",
                    "conversations": 0, "messages": 0})
                entry["conversations"] += 1
                entry["messages"] += row["messages"]
            source_table = db.execute("SELECT name FROM sqlite_master WHERE name='capture_sources'").fetchone()
            observations = {}
            if source_table:
                for row in db.execute("SELECT state FROM capture_sources"):
                    state = json.loads(row[0])
                    for key, value in state.get("observations", {}).items():
                        observations[key] = observations.get(key, 0) + value
            return {"exists": True, "conversations": len(rows),
                    "messages": sum(row["messages"] for row in rows),
                    "items": sum(row["items"] for row in rows),
                    "providers": sorted({s[1] for s in sources}),
                    "sources": list(sources.values()),
                    "last_import": max((row["imported_at"] for row in rows), default=None),
                    "schema_version": 1, "encrypted": False, "capture_observations": observations}

    def query(self, text, *, project=None, topic=None, provider=None, limit=8, budget=12_000, conversation=None,
              workspace=None):
        from aegis.context.artifacts import message_images
        from aegis.context.file_artifacts import conversation_files
        if not 1 <= limit <= 50 or not 256 <= budget <= 100_000 or len(text) > 2000:
            raise ContextError("Query limits: 1..50 results, 256..100000 characters, query <=2000 characters")
        if conversation is not None and (not isinstance(conversation, str)
                or re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', conversation) is None):
            raise ContextError("Use a local archive conversation ID for --conversation")
        if workspace is not None:
            if (not isinstance(workspace, str) or not workspace.strip() or len(workspace) > 1000
                    or any(ord(c) < 32 for c in workspace)):
                raise ContextError("Workspace requires an exact nonempty recorded value within 1000 characters")
            check_fields({'workspace': workspace})
        stopwords = {"the", "a", "an", "i", "we", "to", "and", "of", "in", "for", "on", "is", "what", "how", "about", "our"}
        words = list(dict.fromkeys(w.lower() for w in re.findall(r"[^\W_]+", text, re.UNICODE)
                                  if (len(w) >= 2 or w[:1].isupper()) and w.lower() not in stopwords))[:24]
        expression = " OR ".join('"' + word + '"*' for word in words)
        if not expression:
            raise ContextError("Query needs searchable words")
        with self.connection() as db:
            if db is None:
                return {"results": [], "characters": 0, "budget": budget, "truncated": False}
            filters, parameters = ["chunks MATCH ?"], [expression]
            if conversation is not None:
                filters.append('conversation_id=?')
                parameters.append(conversation)
            for column, value in (("project", project), ("topic", topic), ("provider", provider)):
                if value is not None:
                    filters.append(column + "=?")
                    parameters.append(value)
            if workspace is not None:
                # Historical workspace may belong to another OS/machine. Do not
                # resolve it against this filesystem, normalize case or fall back
                # to a basename. Filter BEFORE ranking LIMIT and message reads.
                filters.append("EXISTS (SELECT 1 FROM conversations AS scoped WHERE scoped.id=chunks.conversation_id "
                               "AND json_extract(scoped.data,'$.origin.workspace')=?)")
                parameters.append(workspace)
            rows = db.execute(
                "SELECT chunks.*, bm25(chunks,0,0,0,2,1,5,3,1) AS rank FROM chunks WHERE " + " AND ".join(filters) +
                " ORDER BY rank,conversation_id,record_id,chunks.rowid LIMIT ?", parameters + [limit + 1]).fetchall()
            # Rank only small FTS chunks. Joining complete histories before LIMIT
            # can spill thousands of repeated multi-megabyte JSON values to disk.
            selections = {}
            for row in rows[:limit]:
                selections.setdefault(row["conversation_id"], []).append(row)
            records = {identity: self._query_record(db, identity, selected)
                       for identity, selected in selections.items()}
            results, used = [], 0
            for row in rows[:limit]:
                if used >= budget:
                    break
                record = records[row["conversation_id"]]
                check_fields({"title": row["title"], "text": row["text"]})
                text_slice = row["text"][:budget - used]
                items = [i for i in record.conversation.items if i.id == row["record_id"] and i.kind == row["kind"]]
                provenance_ids = items[0].message_ids if items else [row["record_id"]]
                messages = [m for m in record.conversation.messages if m.id in provenance_ids]
                file_selection = conversation_files(db, row["conversation_id"], provenance_ids)
                results.append({"conversation_id": row["conversation_id"], "external_conversation_id": record.conversation.id,
                                "record_id": row["record_id"], "kind": row["kind"], "text": text_slice,
                                "title": row["title"], "provider": record.provider, "source": record.source_ref,
                                "namespace": record.namespace, "project": record.conversation.project,
                                "origin": record.origin.model_dump(mode="json") if record.origin else None,
                                "topic": record.conversation.topic, "message_ids": provenance_ids,
                                "timestamp": messages[0].timestamp.isoformat() if messages and messages[0].timestamp else None,
                                "source_event_refs": [m.source_event_ref for m in messages if m.source_event_ref],
                                "observed_at": messages[0].observed_at.isoformat() if messages and messages[0].observed_at else None,
                                "artifacts": message_images(db, row["conversation_id"], provenance_ids),
                                "files": file_selection['files'],
                                "files_truncated": file_selection['truncated'],
                                "excerpt_truncated": len(text_slice) < len(row["text"]),
                                "conversation_updated_at": record.conversation.updated_at.isoformat()
                                if record.conversation.updated_at else None})
                used += len(text_slice)
            return {"results": results, "characters": used, "budget": budget,
                    "truncated": len(rows) > len(results) or any(r["excerpt_truncated"] for r in results)}

    def _query_record(self, db, identity, rows):
        # JSON1 selects just the provenance required for the chosen excerpts.
        # Revalidate those fields/messages; don't materialize/validate every
        # unselected message again during each query or handoff.
        raw = db.execute("""SELECT json_extract(data,
            '$.adapter','$.namespace','$.provider','$.source_ref','$.origin',
            '$.conversation.id','$.conversation.title','$.conversation.project',
            '$.conversation.topic','$.conversation.updated_at')
            FROM conversations WHERE id=?""", (identity,)).fetchone()
        if raw is None:
            raise ContextError("Context index references a missing conversation")
        meta = json.loads(raw[0])
        selected_ids = {row["record_id"] for row in rows
                        if row["kind"] not in {"decision", "task", "preference", "fact", "summary"}}
        item_ids = [row["record_id"] for row in rows if row["kind"] in {"decision", "task", "preference", "fact", "summary"}]
        items = []
        if item_ids:
            item_rows = db.execute("""SELECT j.value FROM conversations c,
                json_each(c.data,'$.conversation.items') j WHERE c.id=?
                AND json_extract(j.value,'$.id') IN (SELECT value FROM json_each(?))""",
                (identity, json.dumps(item_ids))).fetchall()
            items = [SemanticItem.model_validate_json(row[0]) for row in item_rows]
        if set(item_ids) != {item.id for item in items}:
            raise ContextError("Context index references a missing semantic item")
        message_ids = selected_ids
        message_ids.update(mid for item in items for mid in item.message_ids)
        message_rows = db.execute("""SELECT j.value FROM conversations c,
            json_each(c.data,'$.conversation.messages') j WHERE c.id=?
            AND json_extract(j.value,'$.id') IN (SELECT value FROM json_each(?))""",
            (identity, json.dumps(sorted(message_ids)))).fetchall()
        messages = [Message.model_validate_json(row[0]) for row in message_rows]
        record = NormalizedConversation(adapter=meta[0], namespace=meta[1], provider=meta[2],
            source_ref=meta[3], origin=meta[4], conversation=Conversation(id=meta[5], title=meta[6],
            project=meta[7], topic=meta[8], updated_at=meta[9], messages=messages, items=items))
        if record.local_id != identity:
            raise ContextError("Context index identity mismatch")
        return record

    def list_conversations(self, *, provider: str | None = None, project: str | None = None,
                           limit: int = 25, offset: int = 0) -> dict:
        if not 1 <= limit <= 200 or offset < 0:
            raise ContextError("Conversation listing limits: limit 1..200, offset >= 0")
        with self.connection() as db:
            if db is None:
                return {"conversations": [], "total": 0, "limit": limit, "offset": offset}
            filters, params = [], []
            if provider is not None:
                filters.append("json_extract(data,'$.provider')=?")
                params.append(provider)
            if project is not None:
                filters.append("json_extract(data,'$.conversation.project')=?")
                params.append(project)
            where = (" WHERE " + " AND ".join(filters)) if filters else ""
            total = db.execute("SELECT COUNT(*) FROM conversations" + where, params).fetchone()[0]
            rows = db.execute(
                """SELECT id,
                          json_extract(data,'$.provider') AS provider,
                          json_extract(data,'$.namespace') AS namespace,
                          json_extract(data,'$.adapter') AS adapter,
                          json_extract(data,'$.conversation.id') AS external_id,
                          json_extract(data,'$.conversation.title') AS title,
                          json_extract(data,'$.conversation.project') AS project,
                          json_extract(data,'$.conversation.topic') AS topic,
                          json_extract(data,'$.conversation.updated_at') AS updated_at,
                          json_array_length(data,'$.conversation.messages') AS message_count,
                          imported_at
                   FROM conversations""" + where +
                " ORDER BY COALESCE(json_extract(data,'$.conversation.updated_at'), imported_at) DESC, id ASC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
            items = [
                {
                    "conversation_id": r["id"],
                    "external_conversation_id": r["external_id"],
                    "title": r["title"],
                    "provider": r["provider"],
                    "namespace": r["namespace"],
                    "adapter": r["adapter"],
                    "project": r["project"],
                    "topic": r["topic"],
                    "message_count": r["message_count"],
                    "updated_at": r["updated_at"],
                    "imported_at": r["imported_at"],
                }
                for r in rows
            ]
            return {"conversations": items, "total": total, "limit": limit, "offset": offset}

    def get_conversation(self, conversation_id: str, *, offset: int = 0, limit: int = 50,
                         max_chars: int = 40_000) -> dict:
        if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", conversation_id):
            raise ContextError("Invalid conversation ID")
        if not 1 <= limit <= 200 or offset < 0 or not 256 <= max_chars <= 200_000:
            raise ContextError("Conversation read limits: limit 1..200, offset >= 0, max_chars 256..200000")
        with self.connection() as db:
            if db is None:
                raise ContextError("Local context store does not exist")
            row = db.execute("SELECT data, imported_at FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            if row is None:
                raise ContextError("Conversation not found in local store")
            record = NormalizedConversation.model_validate_json(row["data"])
            all_messages = record.conversation.messages
            selected = all_messages[offset:offset + limit]
            rendered, used, truncated = [], 0, (offset + len(selected)) < len(all_messages)
            for msg in selected:
                remaining = max_chars - used
                if remaining <= 0:
                    truncated = True
                    break
                text = msg.text[:remaining]
                if len(text) < len(msg.text):
                    truncated = True
                rendered.append({
                    "id": msg.id,
                    "role": msg.role,
                    "text": text,
                    "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
                    "redacted": msg.redacted,
                })
                used += len(text)
            return {
                "conversation_id": record.local_id,
                "external_conversation_id": record.conversation.id,
                "title": record.conversation.title,
                "provider": record.provider,
                "namespace": record.namespace,
                "adapter": record.adapter,
                "project": record.conversation.project,
                "topic": record.conversation.topic,
                "origin": record.origin.model_dump(mode="json") if record.origin else None,
                "updated_at": record.conversation.updated_at.isoformat() if record.conversation.updated_at else None,
                "imported_at": row["imported_at"],
                "total_messages": len(all_messages),
                "offset": offset,
                "messages": rendered,
                "truncated": truncated,
            }

    def export(self):
        with self.connection() as db:
            if db is None:
                raise ContextError("No local context store; ingest a source first")
            rows = db.execute("SELECT data FROM conversations ORDER BY id").fetchall()
            records = [NormalizedConversation.model_validate_json(row[0]).model_dump(mode="json") for row in rows]
            return {"schema_version": 1, "records": records}
