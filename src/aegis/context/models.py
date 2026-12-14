from datetime import datetime
import hashlib
import json
from typing import Literal
import uuid

from pydantic import Field, field_validator, model_validator

from aegis.config.models import StrictModel
from aegis.context.safety import MAX_RECORDS, MAX_TEXT, check_fields


def stable_id(adapter: str, source: str, external_id: str, provider: str = "") -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["aegis-context-v1", adapter, source, provider, external_id])))


class Message(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    role: Literal["user", "assistant", "system", "tool", "document"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    timestamp: datetime | None = None
    artifact_refs: list[str] = Field(default_factory=list, max_length=100)
    source_event_ref: str | None = Field(default=None, max_length=200)
    redacted: bool = Field(default=False, strict=True)
    observed_at: datetime | None = None
    capture_state: Literal["rendered", "streaming"] | None = None


class SemanticItem(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    kind: Literal["decision", "task", "preference", "fact", "summary"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    message_ids: list[str] = Field(min_length=1, max_length=100)


class Conversation(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    title: str = Field(default="Untitled", max_length=1000)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    project: str | None = Field(default=None, max_length=1000)
    topic: str | None = Field(default=None, max_length=1000)
    # A long-running native session is not a one-shot generic import. Transport
    # pages stay bounded; ConversationExport independently caps generic input.
    messages: list[Message] = Field(min_length=1, max_length=200_000)
    items: list[SemanticItem] = Field(default_factory=list, max_length=MAX_RECORDS)

    @model_validator(mode="after")
    def identities(self):
        ids = [m.id for m in self.messages]
        item_ids = [i.id for i in self.items]
        if len(set(ids)) != len(ids) or len(set(item_ids)) != len(item_ids):
            raise ValueError("duplicate message/item ID")
        if any(mid not in ids for item in self.items for mid in item.message_ids):
            raise ValueError("item provenance references missing message")
        return self


class ConversationExport(StrictModel):
    schema_version: Literal[1]
    provider: str = Field(min_length=1, max_length=100)
    conversations: list[Conversation] = Field(min_length=1, max_length=MAX_RECORDS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def version(cls, value):
        if type(value) is not int:
            raise ValueError("expected integer version")
        return value

    @model_validator(mode="after")
    def identities(self):
        ids = [c.id for c in self.conversations]
        count = sum(len(c.messages) + len(c.items) for c in self.conversations)
        if len(set(ids)) != len(ids) or count > MAX_RECORDS:
            raise ValueError("duplicate conversation ID or record limit exceeded")
        return self


class Origin(StrictModel):
    machine_id: str = Field(min_length=1, max_length=200)
    machine_name: str = Field(min_length=1, max_length=200)
    runtime: Literal["local", "ssh", "wsl", "container", "cloud", "unknown"]
    capture_machine_id: str | None = Field(default=None, max_length=200)
    capture_machine_name: str | None = Field(default=None, max_length=200)
    workspace: str | None = Field(default=None, max_length=1000)
    session_id: str = Field(min_length=1, max_length=200)


class NormalizedConversation(StrictModel):
    adapter: Literal["generic", "project", "codex", "claude-code", "browser", "provider-export", "claude-desktop", "claude-science", "gemini-cli"]
    namespace: str = Field(min_length=1, max_length=200)
    provider: str = Field(min_length=1, max_length=100)
    source_ref: str = Field(min_length=1, max_length=1000)
    conversation: Conversation
    origin: Origin | None = None

    @model_validator(mode="after")
    def safe(self):
        check_fields(self.model_dump(mode="json"))
        if self.origin and self.origin.session_id != self.conversation.id:
            raise ValueError("Origin session identity does not match conversation")
        return self

    @property
    def local_id(self):
        return stable_id(self.adapter, self.namespace, self.conversation.id, self.provider)

    @property
    def digest(self):
        # Filename may change between exports; it must not duplicate conversations.
        content = self.model_dump(mode="json", exclude={"source_ref"})
        return hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
