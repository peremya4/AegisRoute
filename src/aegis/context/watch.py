"""Explicit background local capture, stoppable by an instance-bound control file."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

from aegis.context.native import NativeSessionAdapter
from aegis.context.safety import ContextError, checked_path, check_fields
from aegis.context.store import SQLiteStore


def control_paths(store, provider):
    path = checked_path(store)
    if provider not in {"codex", "claude-code", "exports", "claude-desktop", "gemini-cli", "claude-science", "claude-science-attachments", "claude-science-files"}:
        raise ContextError("Unknown capture provider")
    base = path.with_name(path.name + "." + provider + ".capture")
    return {name: checked_path(Path(str(base) + suffix))
            for name, suffix in (("status", ".json"), ("stop", ".stop"), ("lock", ".lock"))}


def atomic_json(path, value, *, sync_file=False):
    """Replace metadata after optional temporary-file content synchronization.

    File sync does not establish directory/rename or power-loss durability on
    Windows. Other metadata callers keep their existing publication behavior.
    """
    checked_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False)
            if sync_file:
                stream.flush()
                os.fsync(stream.fileno())
        # Windows readers can briefly open the destination without FILE_SHARE_DELETE.
        # A status poll must not crash the collector or make its OS lock disappear.
        deadline = time.monotonic() + 1
        while True:
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def capture_status(store, provider):
    paths = control_paths(store, provider)
    if not paths["status"].exists():
        return {"provider": provider, "state": "not_started"}
    try:
        from aegis.context.startup import read_json
        status = read_json(paths["status"])
        timestamp = datetime.fromisoformat(status["heartbeat"])
        age = (datetime.now(timezone.utc) - timestamp).total_seconds()
        if status["state"] in {"running", "starting", "degraded", "waiting_source"} and age > max(30, status.get("interval_seconds", 2) * 3):
            status["state"] = "stale"
        return status
    except (OSError, KeyError, ValueError, TypeError):
        raise ContextError("Cannot read capture status; details omitted") from None


@contextmanager
def capture_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ContextError("Capture for this provider/store is already running") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _stop_requested(stop_path: Path, instance: str) -> bool:
    if not stop_path.exists():
        return False
    try:
        return stop_path.read_text(encoding="utf-8") == instance
    except OSError:
        return False


def _sleep_interruptible(interval: float, stop_path: Path, instance: str, *, end_at=None):
    target = time.monotonic() + interval
    if end_at is not None and end_at < target:
        target = end_at
    while True:
        remaining = target - time.monotonic()
        if remaining <= 0 or _stop_requested(stop_path, instance):
            return
        time.sleep(min(remaining, 1.0))


def run_capture(adapter, store: SQLiteStore, *, interval=2, instance=None, duration=None):
    if not 0.1 <= interval <= 60:
        raise ContextError("Capture interval must be between 0.1 and 60 seconds")
    paths = control_paths(store.path, adapter.provider)
    instance = instance or str(uuid.uuid4())
    started = time.monotonic()
    status = {"provider": adapter.provider, "instance": instance, "pid": os.getpid(), "state": "starting",
              "interval_seconds": interval, "network_requests": 0, "cycles": 0,
              "totals": {}, "sync_state": "not_started", "configuration": adapter_configuration(adapter, interval),
              "started_at": datetime.now(timezone.utc).isoformat()}
    with capture_lock(paths["lock"]):
        def persist():
            status["heartbeat"] = datetime.now(timezone.utc).isoformat()
            atomic_json(paths["status"], status, sync_file=True)

        persist()
        try:
            while duration is None or time.monotonic() - started < duration:
                if paths["stop"].exists():
                    try:
                        if paths["stop"].read_text(encoding="utf-8") == instance:
                            break
                    except OSError:
                        pass
                # Report progress in large initial scans as well as idle heartbeats.
                # last_sync is also updated by progress callbacks; cycles>0 alone
                # does not make that partial report a completed acquisition pass.
                # On steady-state idle cycles, skip the redundant pre-sync fsync
                # (progress() still publishes in_progress whenever files are processed).
                if status["cycles"] == 0:
                    status["sync_state"] = "in_progress"
                    persist()
                def progress(summary):
                    status["sync_state"] = "in_progress"
                    status["last_sync"] = dict(summary)
                    persist()
                result = adapter.incremental_sync(store, notify=progress)
                for name in ("messages", "redacted_messages", "created", "updated", "errors", "oversize_records", "invalid_records"):
                    status["totals"][name] = status["totals"].get(name, 0) + result[name]
                status.update(state="running", sync_state="completed", cycles=status["cycles"] + 1, last_sync=result)
                persist()
                end_at = started + duration if duration is not None else None
                _sleep_interruptible(interval, paths["stop"], instance, end_at=end_at)
        except KeyboardInterrupt:
            pass
        except Exception as error:
            status.update(state="error", sync_state="failed", error_type=type(error).__name__)
            persist()
            raise ContextError("Background capture failed; check sanitized capture status") from None
        finally:
            if status["state"] != "error":
                status["state"] = "stopped"
                persist()


def adapter_configuration(adapter, interval):
    return {"roots": [str(root) for root in adapter.roots], "project": adapter.project,
            "namespace": adapter.namespace, "interval_seconds": interval}


def spawn_local(command):
    """Spawn only our interpreter/module; provider credentials are not inherited."""
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"SYSTEMDRIVE", "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA"}}
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=env, creationflags=flags, start_new_session=os.name != "nt")


def start_capture(adapter, store, *, interval=2, on_spawn=None):
    if not 0.1 <= interval <= 60:
        raise ContextError("Capture interval must be between 0.1 and 60 seconds")
    paths = control_paths(store.path, adapter.provider)
    paths["lock"].parent.mkdir(parents=True, exist_ok=True)
    # Check actual held lock, not just a PID which could be recycled.
    with capture_lock(paths["lock"]):
        pass
    instance = str(uuid.uuid4())
    command = [sys.executable, "-B", "-m", "aegis.context.watch", "--provider", adapter.provider,
               "--store", str(store.path), "--namespace", adapter.namespace, "--instance", instance,
               "--interval", str(interval)]
    for root in adapter.roots:
        command.extend(["--root", str(root)])
    if adapter.project:
        command.extend(["--project", adapter.project])
    process = spawn_local(command)
    if on_spawn is not None:
        # Preserve the original child before observing a receipt. A startup
        # timeout is not evidence of child exit and must not license a duplicate.
        on_spawn(instance, process)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            status = capture_status(store.path, adapter.provider)
        except ContextError:
            # Old damaged metadata has no authority when the OS lock was free.
            # Give the spawned owner time to replace it with a new heartbeat.
            status = {}
        if status.get("instance") == instance and status.get("state") in {"starting", "running"}:
            return status
        if process.poll() is not None:
            raise ContextError("Capture process did not start; no provider settings changed")
        time.sleep(0.05)
    raise ContextError("Capture startup not confirmed; inspect context capture status")


def stop_capture(store, provider, *, expected_instance=None):
    try:
        status = capture_status(store.path, provider)
    except ContextError:
        if expected_instance is None:
            raise
        control_paths(store.path, provider)["stop"].write_text(expected_instance, encoding="utf-8")
        return {"provider": provider, "state": "stop_requested", "instance": expected_instance}
    if expected_instance is not None and status.get("instance") != expected_instance:
        return {"provider": provider, "state": "instance_changed"}
    if status.get("state") not in {"running", "starting", "stale", "degraded", "waiting_source"}:
        return status
    path = control_paths(store.path, provider)["stop"]
    path.write_text(status["instance"], encoding="utf-8")
    return {"provider": provider, "state": "stop_requested", "instance": status["instance"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["codex", "claude-code", "exports", "claude-desktop", "gemini-cli"], required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--root", type=Path, action="append")
    parser.add_argument("--namespace", default="local")
    parser.add_argument("--project", type=Path)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--instance")
    args = parser.parse_args()
    if args.provider == "exports":
        from aegis.context.provider_exports import ExportDirectoryAdapter
        adapter = ExportDirectoryAdapter(args.root, namespace=args.namespace)
    else:
        adapter = NativeSessionAdapter(args.provider, args.root, project=args.project, namespace=args.namespace)
    run_capture(adapter, SQLiteStore(args.store), interval=args.interval, instance=args.instance)


if __name__ == "__main__":
    main()
