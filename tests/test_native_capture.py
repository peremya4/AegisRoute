from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import threading
import time

import pytest
from typer.testing import CliRunner

from aegis.cli import app
from aegis.context.native import NativeSessionAdapter, PASS_BYTES, MAX_LINE
from aegis.context.store import SQLiteStore
from aegis.context.watch import capture_status, control_paths, run_capture, start_capture, stop_capture


def append(path, record):
    with path.open("ab") as stream:
        stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\n")


def codex_message(identity, text, role="user"):
    return {"timestamp": "2026-10-01T15:30:00Z", "type": "event_msg", "payload": {
        "type": "item_completed", "item": {"type": "UserMessage" if role == "user" else "AgentMessage",
                                            "id": identity, "content": [{"type": "text", "text": text}]}}}


@pytest.fixture
def native_source(tmp_path):
    root = tmp_path / "sessions"
    root.mkdir()
    path = root / "rollout-test.jsonl"
    append(path, {"type": "session_meta", "payload": {"id": "real-session-id", "originator": "Codex Desktop",
                                                        "timestamp": "2026-10-01T15:00:00Z", "cwd": str(tmp_path / "ProjectX")}})
    return path, NativeSessionAdapter("codex", [root]), SQLiteStore(tmp_path / "store.sqlite3")


def test_capture_incremental_restart_without_exports(native_source, monkeypatch):
    path, adapter, store = native_source
    def forbidden(*args, **kwargs):
        raise AssertionError("capture must not create network traffic")
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    append(path, codex_message("user-1", "Browser isolation project X"))
    result = adapter.incremental_sync(store)
    assert result["created"] == 1 and result["messages"] == 1
    cursor = next(iter(store.capture_states().values()))["offset"]
    append(path, codex_message("assistant-1", "Use dedicated loopback proxy preflight.", "assistant"))
    # New instance after a crash/restart consumes only the appended record.
    restarted = NativeSessionAdapter("codex", adapter.roots)
    assert restarted.incremental_sync(store)["messages"] == 1
    assert next(iter(store.capture_states().values()))["offset"] > cursor
    assert store.status()["messages"] == 2
    assert restarted.incremental_sync(store)["processed"] == 0
    path.unlink()
    assert store.query("loopback")["results"][0]["provider"] == "codex"


def test_partial_json_and_upsert_and_exclude_tools(native_source):
    path, adapter, store = native_source
    append(path, codex_message("m1", "Original browser decision"))
    adapter.incremental_sync(store)
    line = json.dumps(codex_message("m1", "Updated browser decision")).encode() + b"\n"
    with path.open("ab") as stream:
        stream.write(line[:30])
    assert adapter.incremental_sync(store)["messages"] == 0
    with path.open("ab") as stream:
        stream.write(line[30:])
    append(path, {"type": "response_item", "payload": {"type": "function_call_output", "output": "password=hidden-secret"}})
    append(path, {"type": "response_item", "payload": {"type": "reasoning", "summary": "private reasoning"}})
    append(path, {"type": "response_item", "payload": {"type": "message", "id": "duplicate-injected",
                                                        "role": "user", "content": [{"type": "input_text", "text": "injected environment"}]}})
    assert adapter.incremental_sync(store)["messages"] == 1
    assert store.status()["messages"] == 1
    assert "Updated" in store.query("decision")["results"][0]["text"]
    assert not store.query("hidden environment reasoning")["results"]


def test_recognized_secrets_redacted_without_losing_conversation(native_source):
    path, adapter, store = native_source
    secret = "sk-" + "x" * 30
    append(path, codex_message("m1", 'Browser plan\nAPI key="' + secret + '"\nAuthorization: Bearer secretsecret'))
    result = adapter.incremental_sync(store)
    assert result["redacted_messages"] == 1
    data = json.dumps(store.export())
    assert secret not in data and "secretsecret" not in data and "Browser plan" in data
    assert "[REDACTED_AUTH]" in data


def test_huge_tool_line_streamed_and_later_messages_captured(native_source):
    path, adapter, store = native_source
    with path.open("ab") as stream:
        stream.write(b'{"type":"tool","output":"' + b"x" * (PASS_BYTES + MAX_LINE) + b'"}\n')
    append(path, codex_message("m1", "Browser message after large tool output"))
    first = adapter.incremental_sync(store)
    assert first["oversize_records"] == 1 and first["pending_files"] == 1
    selected = 0
    for _ in range(4):
        result = adapter.incremental_sync(store)
        assert result["oversize_records"] == 0
        selected += result["messages"]
        if not result["pending_files"]:
            break
    assert selected == 1 and result["pending_files"] == 0
    assert store.query("large tool")["results"]


def test_truncation_retains_prior_memory(native_source):
    path, adapter, store = native_source
    append(path, codex_message("old", "Old browser decision"))
    adapter.incremental_sync(store)
    path.write_bytes(b"")
    append(path, {"type": "session_meta", "payload": {"id": "real-session-id", "originator": "Codex Desktop"}})
    append(path, codex_message("new", "New browser decision"))
    assert adapter.incremental_sync(store)["rewritten_sources"] == 1
    assert store.status()["messages"] == 2


def test_cli_legacy_rollout(native_source):
    path, _, store = native_source
    path.write_bytes(b"")
    append(path, {"type": "session_meta", "payload": {"id": "cli-session", "originator": "codex_cli_rs"}})
    append(path, {"type": "response_item", "payload": {"type": "message", "role": "user", "id": "u1",
                                                        "content": [{"type": "input_text", "text": "Actual CLI browser prompt"}]}})
    append(path, {"type": "response_item", "payload": {"type": "message", "role": "assistant", "id": "a1",
                                                        "content": [{"type": "output_text", "text": "Actual CLI answer"}]}})
    result = CliRunner().invoke(app, ["context", "sync", "codex", "--root", str(path.parent), "--store", str(store.path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["messages"] == 2


@pytest.mark.parametrize("transport", ["desktop_item", "desktop_legacy", "cli"])
@pytest.mark.parametrize("field,value", [("channel", "analysis"), ("phase", "analysis"),
                                         ("channel", "unknown_private_channel")])
def test_explicit_nonvisible_codex_message_not_archived_but_cursor_advances(native_source, transport, field, value):
    path, adapter, store = native_source
    if transport == "cli":
        path.write_bytes(b"")
        append(path, {"type": "session_meta", "payload": {"id": "cli-session", "originator": "codex_cli_rs"}})
        private = {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                   "id": "private", "content": [{"type": "output_text", "text": "privatechannelmarker"}], field: value}}
        visible = {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                   "id": "visible", "content": [{"type": "output_text", "text": "Visible boundary decision"}],
                   "channel": "final", "phase": "final_answer"}}
    elif transport == "desktop_legacy":
        private = {"type": "event_msg", "payload": {"type": "agent_message", "id": "private",
                   "message": "privatechannelmarker", field: value}}
        visible = {"type": "event_msg", "payload": {"type": "agent_message", "id": "visible",
                   "message": "Visible boundary decision", "channel": "commentary", "phase": "commentary"}}
    else:
        private = codex_message("private", "privatechannelmarker", "assistant")
        private["payload"]["item"][field] = value
        visible = codex_message("visible", "Visible boundary decision", "assistant")
        visible["payload"]["item"]["channel"] = "final"
    append(path, private)
    append(path, visible)
    assert adapter.incremental_sync(store)["messages"] == 1
    assert next(iter(store.capture_states().values()))["offset"] == path.stat().st_size
    assert "privatechannelmarker" not in json.dumps(store.export())
    assert not store.query("privatechannelmarker")["results"]
    assert store.query("boundary decision")["results"]
    restarted = NativeSessionAdapter("codex", adapter.roots)
    assert restarted.incremental_sync(store)["processed"] == 0
    assert store.status()["messages"] == 1


@pytest.mark.parametrize("location", ["record", "payload"])
def test_outer_private_channel_also_excludes_completed_desktop_message(native_source, location):
    path, adapter, store = native_source
    private = codex_message("private", "privatechannelmarker", "assistant")
    (private if location == "record" else private["payload"])["channel"] = "analysis"
    append(path, private)
    append(path, codex_message("visible", "Visible browser decision"))
    assert adapter.incremental_sync(store)["messages"] == 1
    assert "privatechannelmarker" not in json.dumps(store.export())


def test_claude_native_text_and_uuid_no_tools(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    path = root / "session.jsonl"
    for identity, role, content in [("u1", "user", "Real Claude Code conversation"),
                                    ("a1", "assistant", [{"type": "text", "text": "Use browser proxy"},
                                                         {"type": "thinking", "thinking": "excluded"},
                                                         {"type": "tool_use", "input": {"password": "excluded"}}]),
                                    ("t1", "user", [{"type": "tool_result", "content": "password=excluded"}])]:
        append(path, {"type": role, "sessionId": "claude-session", "uuid": identity, "cwd": str(tmp_path / "X"),
                      "timestamp": "2026-10-01T15:00:00Z", "message": {"role": role, "content": content}})
    store = SQLiteStore(tmp_path / "store.sqlite3")
    result = NativeSessionAdapter("claude-code", [root]).incremental_sync(store)
    assert result["messages"] == 2
    assert "excluded" not in json.dumps(store.export())
    assert store.query("browser")["results"][0]["source"] == "claude-code-session:claude-session"


def test_foreground_watcher_saves_appends_and_instance_stop(native_source):
    path, adapter, store = native_source
    errors = []
    def run():
        try:
            run_capture(adapter, store, interval=0.1, instance="test-instance", duration=10)
        except Exception as error:
            errors.append(error)
    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while capture_status(store.path, "codex")["state"] == "not_started" and time.monotonic() < deadline:
        time.sleep(0.02)
    append(path, codex_message("live-message", "New actual-shape browser message while watcher runs"))
    while not store.query("watcher")["results"] and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert store.query("watcher")["results"], (capture_status(store.path, "codex"), errors)
    finally:
        stop_capture(store, "codex")
        thread.join(timeout=5)
    assert not thread.is_alive() and not errors
    assert capture_status(store.path, "codex")["state"] == "stopped"


def test_project_scope_and_missing_source(native_source, tmp_path):
    path, _, store = native_source
    append(path, codex_message("m1", "Private other project"))
    result = NativeSessionAdapter("codex", [path.parent], project=tmp_path / "Other").incremental_sync(store)
    assert result["created"] == 0
    assert store.status()["conversations"] == 0
    result = CliRunner().invoke(app, ["context", "sync", "codex", "--root", str(tmp_path / "missing"),
                                      "--store", str(store.path), "--json"])
    assert result.exit_code == 1 and json.loads(result.output)["discovered"] == 0


def test_failed_transaction_does_not_advance_cursor(native_source, monkeypatch):
    from aegis.context.safety import ContextError
    path, adapter, store = native_source
    append(path, codex_message("m1", "Important durable browser decision"))
    original = store._ingest
    def failed(db, records):
        original(db, records)
        raise ContextError("Simulated failed write")
    monkeypatch.setattr(store, "_ingest", failed)
    assert adapter.incremental_sync(store)["errors"] == 1
    assert store.capture_states() == {}
    assert store.status()["messages"] == 0
    monkeypatch.setattr(store, "_ingest", original)
    # Restart clears volatile failure backoff; durable cursor still hasn't moved.
    adapter = NativeSessionAdapter("codex", adapter.roots)
    assert adapter.incremental_sync(store)["created"] == 1
    assert store.query("durable")["results"]


def test_background_capture_and_duplicate_start_and_stop(native_source,retained_capture_launchers):
    from aegis.context.safety import ContextError
    path, adapter, store = native_source
    status = start_capture(adapter, store, interval=0.1)
    try:
        assert status["state"] in {"starting", "running"}
        with pytest.raises(ContextError, match="already running"):
            start_capture(adapter, store, interval=0.1)
        append(path, codex_message("new", "Provider conversation created after capture start"))
        deadline = time.monotonic() + 5
        while not store.query("created")["results"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert store.query("created")["results"]
    finally:
        stop_capture(store, "codex")
        deadline = time.monotonic() + 5
        while capture_status(store.path, "codex")["state"] != "stopped" and time.monotonic() < deadline:
            time.sleep(0.05)
    assert capture_status(store.path, "codex")["state"] == "stopped"


def test_same_size_rewrite_reindexes_changed_message(native_source):
    path, adapter, store = native_source
    append(path, codex_message("m1", "Old browser wording"))
    adapter.incremental_sync(store)
    data = path.read_bytes().replace(b"Old browser wording", b"New browser wording")
    # Move timestamp explicitly: filesystem timestamp precision should not decide this test.
    path.write_bytes(data)
    import os
    stamp = path.stat().st_mtime_ns + 1_000_000
    os.utime(path, ns=(stamp, stamp))
    result = adapter.incremental_sync(store)
    assert result["rewritten_sources"] == 1
    assert store.status()["messages"] == 1
    assert "New" in store.query("wording")["results"][0]["text"]


def test_real_cli_pipe_preserves_unicode(native_source):
    import subprocess,sys,os
    path, adapter, store = native_source
    append(path, codex_message("unicode", "Storage → café über memory → handoff ✓"))
    adapter.incremental_sync(store)
    import shutil
    name = "aegis.exe" if os.name == "nt" else "aegis"
    exe = Path(sys.executable).with_name(name)
    if not exe.is_file():
        alt = Path(sys.executable).parent / "Scripts" / name
        exe = alt if alt.is_file() else Path(shutil.which(name) or exe)
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONUTF8="0")
    result = subprocess.run([str(exe), "context", "query", "Storage", "--store", str(store.path), "--json"],
                            capture_output=True, env=env, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    data = json.loads(result.stdout.decode("utf-8"))
    assert data["results"][0]["text"] == "Storage → café über memory → handoff ✓"


def test_transient_permission_error_retries_without_false_error(native_source, monkeypatch):
    path, adapter, store = native_source
    append(path, codex_message("m1", "Transient lock recovery message"))
    original_open = Path.open
    calls = {"n": 0}

    def flaky_open(self, *args, **kwargs):
        if self == path and args and args[0] == "rb" and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError(13, "sharing violation")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    result = adapter.incremental_sync(store)
    assert result["errors"] == 0 and result["created"] == 1 and calls["n"] == 1


@pytest.fixture
def gemini_source(tmp_path):
    root = tmp_path / "chats"
    root.mkdir()
    path = root / "session-2026-12-14T12-00-demo1234.jsonl"
    append(path, {"sessionId": "gemini-session", "projectHash": "a" * 64,
                  "startTime": "2026-12-14T12:00:00Z", "kind": "main"})
    return path, root, SQLiteStore(tmp_path / "gemini.sqlite3")


def gemini_message(identity, text, kind="user"):
    return {"id": identity, "type": kind, "content": [{"text": text}],
            "timestamp": "2026-12-14T12:01:00Z"}


def test_gemini_visible_text_readonly_and_restart(gemini_source, monkeypatch):
    path, root, store = gemini_source
    secret = "sk-" + "z" * 30
    append(path, gemini_message("u1", "Synthetic Gemini plan " + secret))
    append(path, {**gemini_message("a1", "Visible answer", "gemini"),
                  "content": [{"text": "Visible answer"}, {"text": "private reasoning", "thought": True},
                              {"functionCall": {"name": "read", "args": {"path": "private"}}},
                              {"inlineData": {"mimeType": "image/png", "data": "not-an-image"}}],
                  "thoughts": [{"text": "private reasoning"}],
                  "toolCalls": [{"result": "private tool output"}]})
    append(path, gemini_message("log", "private diagnostic", "info"))
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    def forbidden(*args, **kwargs):
        raise AssertionError("Gemini capture must remain offline")
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    first = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert first["created"] == 1 and first["messages"] == 2
    records = store.export()
    data = json.dumps(records)
    assert secret not in data and "private" not in data and "not-an-image" not in data
    assert "Visible answer" in data and "Synthetic Gemini plan" in data
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    append(path, gemini_message("u2", "Followup question"))
    restarted = NativeSessionAdapter("gemini-cli", [root])
    assert restarted.incremental_sync(store)["updated"] == 1
    assert store.status()["messages"] == 3
    assert restarted.incremental_sync(store)["processed"] == 0
    assert next(iter(store.capture_states().values()))["offset"] == path.stat().st_size


def test_gemini_replays_patches_rewinds_and_checkpoint(gemini_source):
    path, root, store = gemini_source
    append(path, gemini_message("u1", "Original question"))
    append(path, gemini_message("a1", "Stale answer", "gemini"))
    append(path, {"$patch": {"id": "a1", "content": [{"text": "Edited answer"}],
                              "toolCalls": [{"id": "tool", "result": "ignored tool"}]}})
    append(path, gemini_message("u2", "Discarded question"))
    append(path, gemini_message("a2", "Discarded answer", "gemini"))
    append(path, {"$rewindTo": "u2"})
    append(path, {"$patch": {"updates": [{"id": "u1", "content": "Final question"}]}})
    append(path, gemini_message("a3", "Removed answer", "gemini"))
    append(path, {"$patch": {"removeIds": ["a3"], "orderIds": ["a1", "u1"]}})
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["errors"] == 0 and result["messages"] == 2
    data = json.dumps(store.export())
    assert "Edited answer" in data and "Final question" in data
    assert not any(s in data for s in ("Stale", "Discarded", "Removed", "ignored tool"))
    append(path, {"$set": {"messages": [gemini_message("u3", "Checkpoint question")],
                          "memoryScratchpad": {"workflowSummary": "private scratchpad"}}})
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["errors"] == 0 and store.status()["messages"] == 3
    assert "private scratchpad" not in json.dumps(store.export())


def test_gemini_partial_malformed_oversize_then_recovery(gemini_source, monkeypatch):
    import aegis.context.gemini as gemini
    path, root, store = gemini_source
    monkeypatch.setattr(gemini, "MAX_LINE", 512)
    with path.open("ab") as stream:
        stream.write(b'not json\n[]\n')
        stream.write(b'{"type":"info","content":"' + b"x" * 1024 + b'"}\n')
        stream.write(json.dumps(gemini_message("u1", "Complete question")).encode() + b"\n")
        stream.write(b'{"id":"a1","type":"gemini","content":"Partial')
    adapter = NativeSessionAdapter("gemini-cli", [root])
    first = adapter.incremental_sync(store)
    assert first["errors"] == 0 and first["invalid_records"] == 2 and first["oversize_records"] == 1
    assert first["pending_files"] == 1 and store.status()["messages"] == 1
    with path.open("ab") as stream:
        stream.write(b' answer"}\n')
    second = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert second["errors"] == 0 and second["pending_files"] == 0
    assert store.status()["messages"] == 2 and store.query("Partial")["results"]


def test_gemini_discovery_only_explicit_session_files(gemini_source, monkeypatch):
    path, root, store = gemini_source
    append(path, gemini_message("u1", "Allowed question"))
    for name in ("oauth_creds.json", "settings.json", "session-old.json", "credentials.jsonl", "logs.jsonl"):
        (root / name).write_text("must not open", encoding="utf-8")
    sub = root / "subagents"
    sub.mkdir()
    (sub / path.name).write_bytes(path.read_bytes())
    original = Path.open
    def guarded(p, *args, **kwargs):
        if p.parent == root and p != path:
            raise AssertionError("unrelated source opened")
        return original(p, *args, **kwargs)
    monkeypatch.setattr(Path, "open", guarded)
    adapter = NativeSessionAdapter("gemini-cli", [root])
    assert adapter.discover() == [path]
    assert adapter.incremental_sync(store)["created"] == 1
    assert NativeSessionAdapter("gemini-cli", [root / "credentials.jsonl"]).discover() == []


def test_gemini_default_roots_and_explicit_project_selection(tmp_path, monkeypatch):
    home = tmp_path / "home"
    chats = home / ".gemini" / "tmp" / ("a" * 64) / "chats"
    chats.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    from aegis.context.native import source_roots
    assert source_roots("gemini-cli") == [chats]
    from aegis.context.safety import ContextError
    with pytest.raises(ContextError, match="project"):
        NativeSessionAdapter("gemini-cli", [chats], project=tmp_path)


@pytest.mark.parametrize("header", [
    {"sessionId": "invalid session", "projectHash": "b" * 64},
    {"sessionId": "gemini-session"},
    {"sessionId": "gemini-session", "projectHash": "b" * 64, "kind": "subagent"},
])
def test_gemini_unrecognized_header_does_not_commit(tmp_path, header):
    path = tmp_path / "session-demo.jsonl"
    append(path, header)
    append(path, gemini_message("u1", "Must not import"))
    store = SQLiteStore(tmp_path / "store.sqlite3")
    result = NativeSessionAdapter("gemini-cli", [path]).incremental_sync(store)
    assert result["errors"] == 1 and store.capture_states() == {}
    assert store.status()["messages"] == 0


def test_gemini_changed_session_identity_does_not_commit(gemini_source):
    path, root, store = gemini_source
    append(path, gemini_message("u1", "Uncommitted question"))
    append(path, {"$set": {"sessionId": "other-session"}})
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["errors"] == 1 and not store.capture_states()


def test_gemini_cli_and_capture_configuration(gemini_source):
    path, root, store = gemini_source
    append(path, gemini_message("u1", "CLI question"))
    result = CliRunner().invoke(app, ["context", "sync", "gemini-cli", "--root", str(root),
                                    "--store", str(store.path), "--json"])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["messages"] == 1
    from aegis.context.startup import Source
    assert Source(provider="gemini-cli", roots=[str(root)]).adapter().provider == "gemini-cli"
    assert control_paths(store.path, "gemini-cli")["lock"].name.endswith("gemini-cli.capture.lock")


def test_gemini_partial_header_and_session_limit(gemini_source, monkeypatch):
    import aegis.context.gemini as gemini
    path, root, store = gemini_source
    header = path.read_bytes()
    path.write_bytes(header[:20])
    first = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert first["errors"] == 0 and first["pending_files"] == 1
    with path.open("ab") as stream:
        stream.write(header[20:])
    append(path, gemini_message("u1", "Complete after header"))
    assert NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)["created"] == 1
    states = store.capture_states()
    append(path, gemini_message("u2", "Beyond replay budget"))
    monkeypatch.setattr(gemini, "MAX_SESSION", path.stat().st_size - 1)
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["errors"] == 1 and store.capture_states() == states
    assert store.status()["messages"] == 1


def test_gemini_existing_path_guard_refusal_is_preserved(gemini_source, monkeypatch):
    import aegis.context.gemini as gemini
    from aegis.context.safety import ContextError
    path, root, store = gemini_source
    append(path, gemini_message("u1", "Guarded question"))
    adapter = NativeSessionAdapter("gemini-cli", [root])
    def refuse(p):
        raise ContextError("Path guard refused source")
    monkeypatch.setattr(gemini, "checked_path", refuse)
    assert adapter.incremental_sync(store)["errors"] == 1
    assert store.capture_states() == {}


def test_gemini_background_worker_starts_captures_and_stops(gemini_source, retained_capture_launchers):
    path, root, store = gemini_source
    adapter = NativeSessionAdapter("gemini-cli", [root])
    status = start_capture(adapter, store, interval=0.1)
    try:
        assert status["state"] in {"starting", "running"}
        append(path, gemini_message("u1", "Background Gemini question"))
        deadline = time.monotonic() + 5
        while not store.query("Background")["results"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert store.query("Background")["results"]
    finally:
        stop_capture(store, "gemini-cli")
        deadline = time.monotonic() + 5
        while capture_status(store.path, "gemini-cli")["state"] != "stopped" and time.monotonic() < deadline:
            time.sleep(0.05)
    assert capture_status(store.path, "gemini-cli")["state"] == "stopped"


@pytest.mark.parametrize("header", [
    {"sessionId": "sk-" + "z" * 30, "projectHash": "a" * 64},
    {"sessionId": "gemini-session", "projectHash": "sk-" + "z" * 30},
])
def test_gemini_unrecognized_identity_never_reaches_cursor(tmp_path, header):
    path = tmp_path / "session-demo.jsonl"
    append(path, header)
    append(path, gemini_message("u1", "Synthetic question"))
    store = SQLiteStore(tmp_path / "store.sqlite3")
    result = NativeSessionAdapter("gemini-cli", [path]).incremental_sync(store)
    assert result["errors"] == 1 and store.capture_states() == {}


def test_gemini_default_discovery_refreshes_after_empty_start(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    adapter = NativeSessionAdapter("gemini-cli")
    store = SQLiteStore(tmp_path / "store.sqlite3")
    assert adapter.incremental_sync(store)["discovered"] == 0
    for i, letter in enumerate(("a", "b"), 1):
        chats = home / ".gemini" / "tmp" / (letter * 64) / "chats"
        chats.mkdir(parents=True)
        path = chats / "session-demo.jsonl"
        append(path, {"sessionId": "gemini-" + letter, "projectHash": letter * 64})
        append(path, gemini_message("u1", "Discovered project " + letter))
        assert adapter.incremental_sync(store)["discovered"] == i
    assert store.status()["conversations"] == 2
    explicit = NativeSessionAdapter("gemini-cli", [chats])
    assert explicit.incremental_sync(SQLiteStore(tmp_path / "explicit.sqlite3"))["discovered"] == 1


def test_gemini_default_selection_survives_worker_configuration(tmp_path, monkeypatch):
    from aegis.context.startup import Source
    from aegis.context.watch import adapter_configuration
    from pydantic import ValidationError
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    adapter = NativeSessionAdapter("gemini-cli")
    roots = adapter_configuration(adapter, 1)["roots"]
    # Empty roots serialize default discovery, not the folders present at startup.
    assert roots == []
    restarted = Source(provider="gemini-cli", roots=roots).adapter()
    chats = home / ".gemini" / "tmp" / ("a" * 64) / "chats"
    chats.mkdir(parents=True)
    append(chats / "session-demo.jsonl", {"sessionId": "gemini-a", "projectHash": "a" * 64})
    assert restarted.discover() == [chats / "session-demo.jsonl"]
    with pytest.raises(ValidationError):
        Source(provider="codex", roots=[])


def test_gemini_later_order_patch_updates_archive_and_retains_history(gemini_source):
    path, root, store = gemini_source
    append(path, gemini_message("retired", "Archived question"))
    append(path, gemini_message("u1", "Current question"))
    append(path, gemini_message("a1", "Current answer", "gemini"))
    NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    append(path, {"$patch": {"removeIds": ["retired"], "orderIds": ["a1", "u1"]}})
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["updated"] == 1
    records = store.export()["records"]
    assert [m["id"] for m in records[0]["conversation"]["messages"]] == ["retired", "a1", "u1"]


@pytest.mark.parametrize("entry", [
    None, [], {}, {"id": "", "type": "user", "content": "bad"},
    {"id": "bad"}, {"id": "bad", "type": "user"}, {"id": "bad", "type": "user", "content": None},
])
def test_gemini_invalid_checkpoint_preserves_preceding_history(gemini_source, entry):
    path, root, store = gemini_source
    append(path, gemini_message("u1", "Preserved question"))
    append(path, {"$set": {"messages": [gemini_message("would-replace", "Must not partially apply"), entry]}})
    result = NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)
    assert result["errors"] == 0 and result["invalid_records"] == 1
    assert store.status()["messages"] == 1
    assert store.query("Preserved")["results"]
    assert not store.query("partially")["results"]
    assert NativeSessionAdapter("gemini-cli", [root]).incremental_sync(store)["processed"] == 0


def test_gemini_default_background_discovers_project_created_later(tmp_path, monkeypatch, retained_capture_launchers):
    home = tmp_path / "isolated-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    store = SQLiteStore(tmp_path / "store.sqlite3")
    adapter = NativeSessionAdapter("gemini-cli")
    start_capture(adapter, store, interval=0.1)
    try:
        chats = home / ".gemini" / "tmp" / ("a" * 64) / "chats"
        chats.mkdir(parents=True)
        path = chats / "session-demo.jsonl"
        append(path, {"sessionId": "gemini-a", "projectHash": "a" * 64})
        append(path, gemini_message("u1", "Created after worker startup"))
        deadline = time.monotonic() + 5
        while not store.query("startup")["results"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert store.query("startup")["results"]
    finally:
        stop_capture(store, "gemini-cli")
        deadline = time.monotonic() + 5
        while capture_status(store.path, "gemini-cli")["state"] != "stopped" and time.monotonic() < deadline:
            time.sleep(0.05)
    assert capture_status(store.path, "gemini-cli")["state"] == "stopped"
