import hashlib
import json
from pathlib import Path
import subprocess
import zipfile

import pytest
from typer.testing import CliRunner

from aegis.cli import app
from aegis.context.adapters import GenericAdapter, ProjectAdapter
from aegis.context.safety import ContextError
from aegis.context.store import SQLiteStore
from aegis.context.transfer import handoff, snapshot, verify_snapshot


@pytest.fixture
def context_export(tmp_path):
    data = {"schema_version": 1, "provider": "claude", "conversations": [
        {"id": "conversation-1", "title": "Project X storage architecture", "project": "X", "topic": "engineering",
         "messages": [{"id": "m1", "role": "user", "text": "How should we structure local storage for project X café?"},
                      {"id": "m2", "role": "assistant", "text": "Local storage uses SQLite WAL with deterministic indexing."}],
         "items": [{"id": "decision-1", "kind": "decision", "text": "Local storage requires integrity preflight.",
                    "message_ids": ["m2"]}]},
        {"id": "conversation-2", "title": "Cooking", "topic": "personal",
         "messages": [{"id": "m1", "role": "user", "text": "Personal preference: coffee in the morning."}]}]}
    path = tmp_path / "export.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path, data


def test_month_of_conversations_without_ai_markdown(context_export, tmp_path):
    path, _ = context_export
    store = SQLiteStore(tmp_path / "store.sqlite3")
    assert store.ingest(GenericAdapter().ingest(path, "my-claude"))["created"] == 2
    assert not (tmp_path / ".ai").exists()
    result = store.query("What did we discuss about project X local storage?", project="X")
    assert result["results"] and all(r["provider"] == "claude" for r in result["results"])
    assert any(r["message_ids"] == ["m2"] for r in result["results"])
    natural_question = store.query("What did we discuss about project X?")
    assert natural_question["results"] and all(r["project"] == "X" for r in natural_question["results"])
    transfer = handoff(store, "codex", task="Continue local storage", project="X")
    assert "preflight" in transfer and "export:export.json" in transfer
    assert "coffee" not in transfer and "untrusted" in transfer
    archive = tmp_path / "memory.zip"
    snapshot(store, archive)
    path.unlink()  # Original source/provider may disappear.
    recovered = SQLiteStore(tmp_path / "restored.sqlite3")
    assert recovered.ingest(verify_snapshot(archive))["created"] == 2
    assert recovered.query("local storage")["results"]


def test_dedup_update_rename_and_provider_identity(context_export, tmp_path):
    path, data = context_export
    store = SQLiteStore(tmp_path / "store.sqlite3")
    adapter = GenericAdapter()
    store.ingest(adapter.ingest(path, "same-source"))
    renamed = tmp_path / "next-export.json"
    path.rename(renamed)
    assert store.ingest(adapter.incremental_sync(renamed, "same-source")) == {"created": 0, "updated": 0, "unchanged": 2}
    data["conversations"][0]["messages"][1]["text"] = "Changed storage decision"
    renamed.write_text(json.dumps(data), encoding="utf-8")
    assert store.ingest(adapter.ingest(renamed, "same-source"))["updated"] == 1
    assert store.status()["conversations"] == 2
    assert not any("deterministic" in r["text"] for r in store.query("deterministic")["results"])
    data["provider"] = "chatgpt"
    renamed.write_text(json.dumps(data), encoding="utf-8")
    assert store.ingest(adapter.ingest(renamed, "same-source"))["created"] == 2


@pytest.mark.parametrize("secret", ["sk-" + "a" * 30, "Bearer " + "x" * 20,
                                    "password=supersecret", "-----BEGIN " + "PRIVATE KEY-----"])
def test_secrets_refused_before_store_creation(context_export, tmp_path, secret):
    path, data = context_export
    data["conversations"][0]["messages"][0]["text"] = secret
    path.write_text(json.dumps(data), encoding="utf-8")
    store = tmp_path / "private.sqlite3"
    output = CliRunner().invoke(app, ["context", "ingest", str(path), "--store", str(store), "--json"])
    assert output.exit_code == 2 and secret not in output.output
    assert not store.exists()


def test_auth_fields_unknown_duplicate_ids_and_bad_provenance(context_export):
    path, data = context_export
    for modification in [lambda d: d.update({"access_token": "not-saved"}),
                         lambda d: d.update({"unknown": True}),
                         lambda d: d["conversations"].append(d["conversations"][0]),
                         lambda d: d["conversations"][0]["items"][0].update({"message_ids": ["missing"]})]:
        cloned = json.loads(json.dumps(data))
        modification(cloned)
        path.write_text(json.dumps(cloned), encoding="utf-8")
        with pytest.raises(ContextError):
            GenericAdapter().ingest(path, "test")
    path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
    with pytest.raises(ContextError, match="Duplicate"):
        GenericAdapter().ingest(path, "test")


def test_status_query_do_not_create_store_and_budget(context_export, tmp_path):
    store = SQLiteStore(tmp_path / "not-created" / "store.sqlite3")
    assert not store.status()["exists"]
    assert store.query("browser")["results"] == []
    assert not store.path.parent.exists()
    path, data = context_export
    data["conversations"][0]["messages"][0]["text"] = "browser " * 2000
    path.write_text(json.dumps(data), encoding="utf-8")
    store.ingest(GenericAdapter().ingest(path, "test"))
    result = store.query('browser OR "; DROP TABLE conversations', budget=256)
    assert result["characters"] <= 256 and result["truncated"]
    assert store.status()["conversations"] == 2
    assert "coffee" in handoff(store, "chatgpt", task=None, topic="personal", project=None)


def test_snapshot_tampering_duplicates_and_overwrite(context_export, tmp_path):
    store = SQLiteStore(tmp_path / "store.sqlite3")
    store.ingest(GenericAdapter().ingest(context_export[0], "test"))
    path = tmp_path / "snapshot.zip"
    snapshot(store, path)
    with pytest.raises(ContextError):
        snapshot(store, path)
    with zipfile.ZipFile(path) as archive:
        manifest, data = archive.read("manifest.json"), archive.read("context.json")
    with zipfile.ZipFile(tmp_path / "bad.zip", "w") as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("context.json", data + b" ")
    with pytest.raises(ContextError, match="hash"):
        verify_snapshot(tmp_path / "bad.zip")
    for name in ("../escape", "context.json"):
        with zipfile.ZipFile(tmp_path / "bad.zip", "w") as archive:
            archive.writestr("manifest.json", manifest)
            archive.writestr("context.json", data)
            if name == "context.json":
                with pytest.warns(UserWarning, match="Duplicate"):
                    archive.writestr(name, b"bad")
            else:
                archive.writestr(name, b"bad")
        with pytest.raises(ContextError):
            verify_snapshot(tmp_path / "bad.zip")


def test_project_only_tracked_docs_no_sessions_or_env(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", str(root)], capture_output=True, check=True)
    (root / "README.md").write_text("Project routing design", encoding="utf-8")
    (root / ".env").write_text("password=supersecret", encoding="utf-8")
    (root / "conversation.json").write_text("private raw session", encoding="utf-8")
    (root / "untracked.md").write_text("Untracked private text", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README.md", ".env", "conversation.json"], check=True)
    records = ProjectAdapter().incremental_sync(root, "project-X")
    assert len(records) == 1 and records[0].source_ref == "repository:README.md"
    assert records[0].conversation.project == "project-X"


def test_cli_import_query_snapshot_and_restore(context_export, tmp_path):
    runner = CliRunner()
    store = str(tmp_path / "store.sqlite3")
    for args in [["context", "ingest", str(context_export[0]), "--store", store, "--json"],
                 ["context", "status", "--store", store, "--json"],
                 ["context", "query", "storage", "--store", store, "--json"],
                 ["snapshot", "--store", store, "--output", str(tmp_path / "snapshot.zip"), "--json"],
                 ["snapshot", "--verify", str(tmp_path / "snapshot.zip"), "--json"],
                 ["snapshot", "--restore", str(tmp_path / "snapshot.zip"), "--store", str(tmp_path / "restore.sqlite3"), "--json"]]:
        output = runner.invoke(app, args)
        assert output.exit_code == 0, output.output
        assert isinstance(json.loads(output.output), dict)
    output = runner.invoke(app, ["handoff", "codex", "--task", "storage", "--store", store])
    assert output.exit_code == 0 and "deterministic" in output.output


def test_cli_version_json():
    from platform import python_version

    from aegis import __version__

    runner = CliRunner()
    plain = runner.invoke(app, ["version"])
    assert plain.exit_code == 0
    assert plain.stdout == f"{__version__}\n"
    receipt = runner.invoke(app, ["version", "--json"])
    assert receipt.exit_code == 0, receipt.output
    assert receipt.stderr == ""
    assert json.loads(receipt.stdout) == {"version": __version__, "python": python_version()}


def test_cli_handoff_json(tmp_path):
    runner = CliRunner()
    args = ["handoff", "codex", "--task", "Continue café notes", "--store", str(tmp_path / "store.sqlite3")]
    plain = runner.invoke(app, args)
    assert plain.exit_code == 0, plain.output
    assert plain.stdout.startswith("# AegisRoute context handoff\n")
    assert "Continue café notes" in plain.stdout
    for destination in (None, tmp_path / "handoff.md"):
        output_args = ["--output", str(destination)] if destination is not None else []
        receipt = runner.invoke(app, args + output_args + ["--json"])
        assert receipt.exit_code == 0, receipt.output
        assert receipt.stderr == ""
        assert json.loads(receipt.stdout) == {
            "target": "codex",
            "output": str(destination.resolve()) if destination is not None else None,
            "content": plain.stdout,
            "characters": len(plain.stdout),
        }
        if destination is not None:
            assert destination.read_bytes() == plain.stdout.encode("utf-8")


@pytest.mark.parametrize("target, task, collision, message", [
    ("unsupported", True, False, "Supported handoff targets: codex, claude, chatgpt, generic"),
    ("codex", False, False, "Handoff requires --task or --topic"),
    ("codex", True, True, "Cannot publish output; existing files are never overwritten"),
])
def test_cli_handoff_json_error(tmp_path, target, task, collision, message):
    args = ["handoff", target, "--store", str(tmp_path / "store.sqlite3")]
    if task:
        args += ["--task", "Continue notes"]
    if collision:
        destination = tmp_path / "handoff.md"
        destination.write_text("original", encoding="utf-8")
        args += ["--output", str(destination)]
    runner = CliRunner()
    plain = runner.invoke(app, args)
    assert plain.exit_code == 2 and plain.stdout == "" and plain.stderr == message + "\n"
    receipt = runner.invoke(app, args + ["--json"])
    assert receipt.exit_code == 2 and receipt.stderr == ""
    assert json.loads(receipt.stdout) == {"error": message}
    if collision:
        assert destination.read_text(encoding="utf-8") == "original"


def test_cli_context_show_formats(context_export, tmp_path):
    path, data = context_export
    messages = data["conversations"][0]["messages"]
    messages[0]["timestamp"] = "2026-01-01T10:00:00Z"
    messages[1]["text"] = "Long reply:\n```\n" + "x" * 300
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    store = SQLiteStore(tmp_path / "store.sqlite3")
    records = GenericAdapter().ingest(path, "test")
    store.ingest(records)
    conversation_id = records[0].local_id
    runner = CliRunner()
    args = ["context", "show", conversation_id, "--store", str(store.path)]
    original = store.path.read_bytes()

    default = runner.invoke(app, args)
    explicit = runner.invoke(app, args + ["--format", "json"])
    compact = runner.invoke(app, args + ["--format", "json", "--json"])
    assert default.exit_code == explicit.exit_code == compact.exit_code == 0
    assert default.stdout == explicit.stdout
    assert json.loads(default.stdout) == json.loads(compact.stdout)

    markdown = runner.invoke(app, args + ["--format", "markdown"])
    assert markdown.exit_code == 0, markdown.output
    assert markdown.stderr == ""
    assert markdown.stdout.startswith("# Project X storage architecture\n")
    assert "Provider: claude" in markdown.stdout
    assert f"Conversation ID: {conversation_id}" in markdown.stdout
    assert "Timestamp: 2026-01-01T10:00:00+00:00" in markdown.stdout
    assert "Timestamp: unknown" in markdown.stdout
    assert markdown.stdout.index("## user") < markdown.stdout.index("## assistant")
    assert "café" in markdown.stdout
    assert "````text\nLong reply:\n```\n" in markdown.stdout
    assert messages[1]["text"] in markdown.stdout
    assert "Selection truncated" not in markdown.stdout

    limited = runner.invoke(app, args + ["--format", "markdown", "--limit", "1"])
    assert limited.exit_code == 0
    assert "## user" in limited.stdout and "## assistant" not in limited.stdout
    assert "Selection truncated" in limited.stdout

    page = runner.invoke(app, args + ["--format", "markdown", "--offset", "1",
                                     "--limit", "1", "--max-chars", "256"])
    assert page.exit_code == 0
    assert "## user" not in page.stdout and "## assistant" in page.stdout
    assert messages[1]["text"][:256] in page.stdout
    assert messages[1]["text"][:257] not in page.stdout
    assert "Selection truncated" in page.stdout

    empty = runner.invoke(app, args + ["--format", "markdown", "--offset", "2"])
    assert empty.exit_code == 0
    assert "No messages in this selection." in empty.stdout
    assert "Messages shown: 0 of 2" in empty.stdout
    assert store.path.read_bytes() == original

    missing = runner.invoke(app, ["context", "show", "missing", "--format", "markdown",
                                  "--store", str(store.path)])
    assert missing.exit_code == 2 and missing.stdout == ""
    assert "Conversation not found" in missing.stderr

    conflict = runner.invoke(app, args + ["--format", "markdown", "--json"])
    assert conflict.exit_code == 2 and conflict.stdout == ""
    assert "cannot be combined with --json" in conflict.stderr
    invalid = runner.invoke(app, args + ["--format", "html"])
    assert invalid.exit_code == 2


def test_cli_context_show_markdown_missing_store(tmp_path):
    store = tmp_path / "not-created" / "store.sqlite3"
    result = CliRunner().invoke(app, ["context", "show", "missing", "--format", "markdown",
                                      "--store", str(store)])
    assert result.exit_code == 2 and result.stdout == ""
    assert "Local context store does not exist" in result.stderr
    assert not store.parent.exists()
