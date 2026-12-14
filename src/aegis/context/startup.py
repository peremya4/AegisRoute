"""Previewed current-user logon registration and local capture supervision.

No services, scheduled tasks, provider requests, or administrator privileges.
The only registry mutation is our own HKCU Run value, on explicit apply.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aegis.context.native import NativeSessionAdapter
from aegis.context.safety import ContextError, checked_executable, checked_path, check_fields
from aegis.context.store import SQLiteStore, default_store
from aegis.context.watch import (adapter_configuration, atomic_json, capture_lock, capture_status,
                                control_paths, spawn_local, start_capture, stop_capture)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AegisRouteContext"


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["codex", "claude-code", "exports", "claude-desktop", "gemini-cli"]
    roots: list[str] = Field(max_length=16)
    namespace: str = Field(default="local", min_length=1, max_length=200)
    project: str | None = None
    interval: float = Field(default=2, ge=0.1, le=60)

    @model_validator(mode="after")
    def selected_roots(self):
        if not self.roots and self.provider != "gemini-cli":
            raise ValueError("Explicit roots are required for this provider")
        return self

    def adapter(self):
        if self.provider == "exports":
            from aegis.context.provider_exports import ExportDirectoryAdapter
            return ExportDirectoryAdapter([Path(p) for p in self.roots], namespace=self.namespace)
        return NativeSessionAdapter(self.provider, [Path(p) for p in self.roots],
                                    project=Path(self.project) if self.project else None, namespace=self.namespace)


class BackupSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    directory: str | None = None
    every_seconds: int = Field(default=21600, ge=60, le=604800)
    keep: int = Field(default=7, ge=1, le=32)


class StartupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    enabled: bool = True
    interpreter: str
    store: str
    sources: list[Source] = Field(min_length=1, max_length=4)
    remote_settings: list[str] = Field(default_factory=list, max_length=4)
    backup: BackupSettings = Field(default_factory=BackupSettings)

    @model_validator(mode="after")
    def validate_sources(self):
        if len({s.provider for s in self.sources}) != len(self.sources):
            raise ValueError("Duplicate providers")
        if not Path(self.interpreter).is_absolute():
            raise ValueError("Absolute paths required")
        checked_executable(Path(self.interpreter))
        for value in [self.store, *(p for s in self.sources for p in s.roots),
                      *(s.project for s in self.sources if s.project), *self.remote_settings]:
            if not Path(value).is_absolute():
                raise ValueError("Absolute paths required")
            checked_path(Path(value))
        if len({str(checked_path(Path(p))).casefold() for p in self.remote_settings}) != len(self.remote_settings):
            raise ValueError("Duplicate remote settings")
        check_fields(self.model_dump())
        if self.backup.enabled:
            if not self.backup.directory or not Path(self.backup.directory).is_absolute():
                raise ValueError("Backup needs an absolute directory")
            from aegis.context.backup import local_path
            local_path(Path(self.backup.directory))
        return self


def default_config():
    return default_store().parent / "startup.json"


def paths(config_path):
    base = checked_path(config_path)
    return {name: checked_path(Path(str(base) + suffix)) for name, suffix in (
        ("registration", ".registration.json"), ("status", ".supervisor.json"),
        ("lock", ".supervisor.lock"), ("stop", ".supervisor.stop"))}


def _read_json_snapshot(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result
    try:
        for attempt in range(3):
            try:
                path = checked_path(path)
                if path.stat().st_size > 32768:
                    raise ValueError("size")
                with path.open("rb") as stream:
                    data = stream.read(32769)
                break
            except OSError as error:
                # Atomic status replacement can briefly deny a Windows reader.
                # Retry the read, never infer a dead worker from this observation.
                if os.name != "nt" or attempt == 2 or (getattr(error, "winerror", None) not in {2, 5, 32, 33}
                                                      and error.errno not in {2, 13}):
                    raise
                time.sleep(0.03)
        if len(data) > 32768:
            raise ValueError("size")
        result = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        if not isinstance(result, dict):
            raise ValueError("object")
        check_fields(result)
        return data,result
    except (OSError, ValueError, TypeError, RecursionError):
        raise ContextError("Cannot read local startup metadata; details omitted") from None


def read_json(path):
    return _read_json_snapshot(path)[1]


def load_config_snapshot(path):
    """Config and exact bytes from ONE bounded validated read, not two epochs."""
    raw,value=_read_json_snapshot(path)
    try:return StartupConfig.model_validate(value),raw
    except ValidationError:
        raise ContextError('Invalid local startup configuration; values omitted') from None


def load_config(path):
    try:
        return StartupConfig.model_validate(read_json(path))
    except ValidationError:
        raise ContextError("Invalid local startup configuration; values omitted") from None


def make_config(providers, store, *, interval=2, remote_settings=()):
    exe = checked_executable(Path(sys.executable))
    # pythonw avoids a console at logon; running workers also use CREATE_NO_WINDOW.
    if os.name == "nt":
        exe = exe.with_name("pythonw.exe")
        if not exe.is_file():
            raise ContextError("pythonw.exe is required for Windows logon capture")
    sources = []
    for provider in providers:
        if provider == "exports":
            from aegis.context.provider_exports import ExportDirectoryAdapter
            adapter = ExportDirectoryAdapter()
        else:
            adapter = NativeSessionAdapter(provider)
        sources.append(Source(provider=provider, roots=[str(p) for p in adapter.roots],
                              namespace=adapter.namespace, interval=interval))
    return StartupConfig(interpreter=str(exe), store=str(checked_path(store)), sources=sources,
                         remote_settings=[str(checked_path(Path(p))) for p in remote_settings])


def remote_sources(config):
    """Read existing opt-in settings; no SSH, registry or receiver lifecycle."""
    from aegis.context import remote
    result = {}
    for value in config.remote_settings:
        path = checked_path(Path(value))
        settings = remote.load_settings(path)
        if (checked_path(Path(settings.store)) != checked_path(Path(config.store))
                or checked_executable(Path(settings.interpreter)) != checked_executable(Path(config.interpreter))
                or settings.host in result):
            raise ContextError("Remote supervision scope differs or repeats; values omitted")
        result[settings.host] = (path, settings)
    return result


def command(config_path, config):
    # Run invokes an executable directly, not a command shell. Windows argv quoting.
    value = subprocess.list2cmdline([config.interpreter, "-B", "-m", "aegis.context.startup",
                                    "--config", str(checked_path(config_path))])
    if len(value) > 260:
        raise ContextError("Windows Run command exceeds 260 characters; use a shorter installation/settings path")
    return value


class WindowsRun:
    def __init__(self):
        if os.name != "nt":
            raise ContextError("Logon registration is supported on Windows only")
        from aegis.context.windows_registry import OwnedRegistry
        self.registry = OwnedRegistry()

    def read(self):
        return self.registry.read(RUN_KEY, RUN_NAME)

    def write(self, value):
        self.registry.write(RUN_KEY, value, RUN_NAME)

    def delete(self):
        self.registry.remove(RUN_KEY, RUN_NAME)


def registration_status(config_path, registry=None):
    registry = registry or WindowsRun()
    current = registry.read()
    metadata = paths(config_path)["registration"]
    record = read_json(metadata) if metadata.exists() else {}
    owned = bool(current and current == (record.get("command"), 1) and record.get("schema_version") == 1)
    from .capture_change import inspect as change_status
    return {"installed": owned, "conflict": current is not None and not owned,
            "change":change_status(config_path),
            "registry": "HKCU\\" + RUN_KEY, "value_name": RUN_NAME,
            "settings": str(checked_path(config_path)),
            "rollback": "aegis context capture autostart disable --apply"}


def registration_observation(config_path):
    """Read the current process's registry view; never create IPC or a helper.

    MSIX ancestry can affect this view. Matching the local receipt does not
    prove the effective uncontained/logon view; registration_status remains the
    separate helper-based operation used for explicitly requested integration.
    """
    if os.name != "nt":
        raise ContextError("Local logon observation requires Windows")
    from aegis.context.windows_registry import native_operation

    class LocalReader:
        def read(self):
            result = native_operation({"operation": "read", "key": RUN_KEY,
                "name": RUN_NAME, "value": None, "expected": None})
            return tuple(result["current"]) if result["current"] is not None else None

    result = registration_status(config_path, registry=LocalReader())
    result.update(evidence="current_process_registry_view_and_local_receipt",
                  effective_logon_registration="unknown", helper_started=False)
    return result


def supervisor_status(config_path):
    path = paths(config_path)["status"]
    if not path.exists():
        return {"state": "not_started"}
    value = read_json(path)
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(value["heartbeat"])).total_seconds()
        if value["state"] in {"starting", "running"} and age > 30:
            value["state"] = "stale"
        return value
    except (KeyError, TypeError, ValueError):
        raise ContextError("Cannot read supervisor status; details omitted") from None


def shutdown_unconfirmed(value):
    """New retirement markers fence replacement; missing legacy markers aren't proof."""
    return (value.get('state') in {'stopping','shutdown_unknown'}
            or ('shutdown' in value and (not isinstance(value['shutdown'],dict)
                                        or value['shutdown'].get('state')!='complete')))


def require_reconciled_shutdown(value):
    if shutdown_unconfirmed(value):
        raise ContextError('Previous acquisition shutdown unconfirmed; explicit reconciliation required')


def request_stop(config_path):
    status = supervisor_status(config_path)
    if status.get("state") in {"starting", "running", "stale"}:
        paths(config_path)["stop"].write_text(status["instance"], encoding="utf-8")
        return {"state": "stop_requested", "instance": status["instance"]}
    return status


def enable(config_path, config, *, apply=False, registry=None, start=True):
    if not apply:
        return _enable(config_path,config,apply=False,registry=registry,start=start)
    from .capture_change import Change
    with Change(config_path,'enable'):
        return _enable(config_path,config,apply=True,registry=registry,start=start)


def _enable(config_path, config, *, apply=False, registry=None, start=True):
    remotes = remote_sources(config)  # Refuse scope drift before registry/files/startup mutation.
    config_path = checked_path(config_path)
    registry = registry or WindowsRun()
    registration = registration_status(config_path, registry)
    if registration["conflict"]:
        raise ContextError("Startup value exists without matching ownership; refused to overwrite it")
    value = command(config_path, config)
    requires_stop = False
    if config_path.exists():
        previous = load_config(config_path)
        observed = supervisor_status(config_path)
        requires_stop = (shutdown_unconfirmed(observed) or
                         (previous.model_copy(update={"enabled": True}) != config
                          and observed["state"] in {"starting", "running", "stale"}))
        if apply and requires_stop:
            raise ContextError("Stop/disable the supervisor or reconcile its shutdown before changing capture configuration")
    result = registration | {"operation": "enable", "applied": False, "command": value,
                             "configuration": config.model_dump(), "network_requests": 0,
                             "remote_receivers": list(remotes),
                             "receiver_network": "existing SSH settings after supervisor starts" if remotes else "none",
                             "requires_supervisor_stop": requires_stop}
    if not apply:
        return result
    metadata = paths(config_path)["registration"]
    expected=(read_json(metadata)['command'],1) if registration['installed'] else None
    before=registry.read()
    if before!=expected:
        raise ContextError('Startup value changed before mutation; ownership refused')
    from .capture_change import begin
    desired_metadata={"schema_version":1,"command":value}
    begin(config_path,registry_before=before,
          after={'settings':config.model_dump(),'registration':desired_metadata})
    atomic_json(metadata,desired_metadata)
    atomic_json(config_path, config.model_dump())
    registry.write(value) # ambiguous reply is retained, never auto-compensated
    from .capture_change import registration_confirmed
    registration_confirmed(config_path)
    result.update(installed=True, applied=True)
    if start:
        result["supervisor"] = start_supervisor(config_path)
    return result


def disable(config_path, *, apply=False, registry=None):
    if not apply:
        return _disable(config_path,apply=False,registry=registry)
    from .capture_change import Change
    with Change(config_path,'disable'):
        return _disable(config_path,apply=True,registry=registry)


def _disable(config_path, *, apply=False, registry=None):
    registry = registry or WindowsRun()
    result = registration_status(config_path, registry) | {"operation": "disable", "applied": False}
    if result["conflict"]:
        raise ContextError("Startup value changed externally; refused to remove it")
    if not apply:
        return result
    # Validate before the first mutation. A damaged settings file must not leave
    # registration half-disabled or conceal the still-running supervisor.
    config = load_config(config_path) if checked_path(config_path).exists() else None
    expected = read_json(paths(config_path)["registration"]).get("command") if result["installed"] else None
    before=registry.read()
    if result["installed"]:
        if before != (expected, 1):
            raise ContextError("Startup value changed externally; refused to remove it")
    elif before is not None:
        raise ContextError('Startup value changed before disable; ownership refused')
    from .capture_change import begin
    begin(config_path,registry_before=before,
          after={'settings':config.model_copy(update={'enabled':False}).model_dump()} if config else {})
    if result["installed"]:
        registry.delete()
    if config:
        atomic_json(config_path, config.model_copy(update={"enabled": False}).model_dump())
    result.update(installed=False, applied=True, supervisor=request_stop(config_path))
    return result


def start_supervisor(config_path,*,os_broker=None):
    from .capture_change import parent_entry
    change=parent_entry(config_path)
    if os_broker is None:
        os_broker = os.name == 'nt'
    if type(os_broker) is not bool:
        raise ContextError('Invalid acquisition launch mechanism')
    config = load_config(config_path)
    if not config.enabled:
        raise ContextError("Startup capture is disabled")
    broker_ticket=None
    instance=str(uuid.uuid4())
    if change is not None:change.launching(instance)
    lock_acquired=False
    try:
        with capture_lock(paths(config_path)["lock"]):
            lock_acquired=True
            require_reconciled_shutdown(supervisor_status(config_path))
            if os.name=='nt' and os_broker:
                from . import windows_launch
                broker_ticket=windows_launch.reserve(checked_path(config_path),instance)
    except ContextError:
        if lock_acquired:raise  # pending/invalid broker intent is not a competing running owner
        current = supervisor_status(config_path)
        if os.name=='nt' and os_broker:
            from . import windows_launch
            if windows_launch.ticket_path(config_path).exists():
                pending=windows_launch.load_ticket(config_path)
                if current.get('instance')!=pending['instance']:
                    current=dict(current,launch_intent=dict(instance=pending['instance'],phase=pending['phase'],
                        decision=windows_launch.decision(config_path,pending['instance']),relation_to_lock_holder='unknown'))
        if current["state"] in {"starting", "running", "stale"}:
            return current | {"already_running": True}
        raise
    if broker_ticket is not None:
        from . import windows_launch
        windows_launch.launch(checked_path(config_path),config,broker_ticket)
        deadline=time.monotonic()+30
        try:
            while time.monotonic()<deadline:
                current=supervisor_status(config_path)
                if current.get('instance')==instance and current.get('state') in ('starting','running'):
                    return current
                time.sleep(.05)
            raise ContextError('OS-brokered acquisition startup unconfirmed; no direct fallback')
        except BaseException:
            windows_launch.cancel(checked_path(config_path),instance)
            raise
    process = spawn_local([config.interpreter, "-B", "-m", "aegis.context.startup", "--config", str(config_path),
                           "--instance", instance])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = supervisor_status(config_path)
        if status.get("instance") == instance and status.get("state") in {"starting", "running"}:
            return status
        if process.poll() is not None:
            raise ContextError("Capture supervisor did not start; logon registration can be rolled back")
        time.sleep(0.05)
    raise ContextError("Supervisor startup not confirmed; inspect autostart status")


def run_supervisor(config_path, *, instance=None, interval=2, duration=None,launch_ticket=None,shutdown_timeout=5):
    from .capture_change import child_entry
    child_entry(config_path,instance)
    from .retirement import retire_originals, validate_timeout
    validate_timeout(shutdown_timeout)
    config = load_config(config_path)
    if not config.enabled:
        return
    remotes = remote_sources(config)
    remote_children = RemoteChildren(remotes)
    control = paths(config_path)
    instance = instance or str(uuid.uuid4())
    store = SQLiteStore(Path(config.store))
    backup = None
    started = time.monotonic()
    owned, attempts, retry_at, healthy_since = {}, {}, {}, {}
    from .worker_history import WorkerHistory
    worker_history = WorkerHistory()
    status = {"instance": instance, "pid": os.getpid(), "state": "starting", "children": {},
              "network_requests": 0, "remote_children": {},
              "started_at": datetime.now(timezone.utc).isoformat()}
    with capture_lock(control["lock"]):
        require_reconciled_shutdown(supervisor_status(config_path))
        if launch_ticket is not None:
            from .windows_launch import activate
            status['launch']=activate(checked_path(config_path),instance,launch_ticket)
        else:status['launch']={'mechanism':'direct','parent_job_independence':'not_measured'}
        child_entry(config_path,instance) # revalidate after an asynchronous activation
        if config.backup.enabled:
            from aegis.context.backup import BackupManager
            backup=BackupManager(store.path,Path(config.backup.directory),every=config.backup.every_seconds,keep=config.backup.keep)
        def persist():
            status["local_worker_history"] = worker_history.snapshot()
            status["heartbeat"] = datetime.now(timezone.utc).isoformat()
            atomic_json(control["status"], status, sync_file=True)
        persist()
        try:
            while duration is None or time.monotonic() - started < duration:
                latest = load_config(config_path)
                if not latest.enabled or (control["stop"].exists() and control["stop"].read_text(encoding="utf-8") == instance):
                    break
                if latest != config:
                    raise ContextError("Supervisor settings changed; restart required")
                for source in config.sources:
                    provider, adapter = source.provider, source.adapter()
                    now = time.monotonic()
                    try:
                        owner = owned.get(provider)
                        owner_exit = owner[1].poll() if owner else None
                        if owner and owner_exit is None:
                            # Retain the original Popen across receipt loss and
                            # startup timeouts. A free lock alone cannot prove
                            # that this child exited or cannot acquire it later.
                            try:
                                child = capture_status(store.path, provider)
                            except ContextError:
                                child = {"state": "unknown"}
                            state = child.get("state", "unknown")
                            if child.get("instance") != owner[0]:
                                state = "unknown"
                            elif child.get("configuration") != adapter_configuration(adapter, source.interval):
                                state = "configuration_mismatch"
                            if state == "running":
                                healthy_since.setdefault(provider, now)
                                if now - healthy_since[provider] >= 30:
                                    attempts[provider] = 0
                            else:
                                healthy_since.pop(provider, None)
                            status["children"][provider] = {
                                "state": state, "instance": owner[0], "owned": True,
                                "process_observation": "original_child_alive",
                                "restart_attempts": attempts.get(provider, 0)}
                            continue
                        if owner:
                            worker_history.exit_observed(provider, owner[0], owner[1], owner_exit)
                        try:
                            child = capture_status(store.path, provider)
                        except ContextError:
                            # Never replace an active worker merely because its
                            # status is damaged; only a free OS lock permits restart.
                            with capture_lock(control_paths(store.path, provider)["lock"]):
                                pass
                            child = {"state": "stopped"}
                        if child["state"] in {"starting", "running", "stale", "degraded", "waiting_source"}:
                            # A killed worker may leave a fresh heartbeat. A free OS lock
                            # proves it no longer owns this provider/store; never kill a PID.
                            try:
                                with capture_lock(control_paths(store.path, provider)["lock"]):
                                    pass
                                child = {"state": "stopped"}
                            except ContextError:
                                pass
                        if child["state"] in {"starting", "running", "stale", "degraded", "waiting_source"}:
                            if child.get("configuration") != adapter_configuration(adapter, source.interval):
                                child = {"state": "configuration_mismatch", "detail": "Existing worker has a different scope; stop it explicitly"}
                            elif child["state"] == "running":
                                healthy_since.setdefault(provider, now)
                                if now - healthy_since[provider] >= 30:
                                    attempts[provider] = 0
                        else:
                            healthy_since.pop(provider, None)
                            if now >= retry_at.get(provider, 0):
                                attempts[provider] = attempts.get(provider, 0) + 1
                                retry_at[provider] = now + min(60, 2 ** min(attempts[provider], 6))
                                worker_history.start_attempt(provider)
                                def retain(identity, process):
                                    owned[provider] = (identity, process)
                                    worker_history.spawned(provider, identity)
                                child = start_capture(adapter, store, interval=source.interval, on_spawn=retain)
                            else:
                                child = {"state": "retry_wait", "retry_in_seconds": round(retry_at[provider] - now, 1)}
                        status["children"][provider] = {"state": child["state"], "instance": child.get("instance"),
                                                         "owned": bool(owned.get(provider) and owned[provider][0] == child.get("instance")),
                                                         "restart_attempts": attempts.get(provider, 0)}
                        if "detail" in child:
                            status["children"][provider]["detail"] = child["detail"]
                    except (ContextError, OSError):
                        if now >= retry_at.get(provider, 0):
                            attempts[provider] = attempts.get(provider, 0) + 1
                            retry_at[provider] = now + min(60, 2 ** min(attempts[provider], 6))
                        status["children"][provider] = {"state": "error", "restart_attempts": attempts[provider],
                                                         "detail": "Cannot supervise local capture; source values omitted"}
                        if provider in owned:
                            status["children"][provider].update(owned=True, instance=owned[provider][0])
                status["state"] = "running"
                status["remote_children"] = remote_children.tick()
                status["backup"] = backup.tick() if backup else {"state": "not_configured"}
                persist()
                end_at = started + duration if duration is not None else None
                sleep_until = time.monotonic() + interval
                if end_at is not None and end_at < sleep_until:
                    sleep_until = end_at
                while True:
                    remaining = sleep_until - time.monotonic()
                    if remaining <= 0:
                        break
                    if control["stop"].exists():
                        try:
                            if control["stop"].read_text(encoding="utf-8") == instance:
                                break
                        except OSError:
                            pass
                    time.sleep(min(remaining, 1.0))
        except KeyboardInterrupt:
            pass
        except Exception as error:
            status.update(state="error", error_type=type(error).__name__)
            persist()
            raise ContextError("Local capture supervisor failed; inspect sanitized status") from None
        finally:
            failed = status['state']=='error'
            status['state']='stopping'
            originals={**{'local:'+k:v for k,v in owned.items()},
                       **{'remote:'+k:v for k,v in remote_children.owned.items()}}
            status['shutdown']=dict(schema_version=1,state='in_progress',
                scope='original_owned_processes_only',children={
                    key:dict(instance=value[0],process_state='unknown',exit_code=None)
                    for key,value in originals.items()})
            # Fence a controller interruption during the first stop callback.
            # Even a failed publication must not prevent requesting the others.
            try:
                persist()
                pre_stop_publication='published'
            except Exception:pre_stop_publication='unknown'
            def request(key,identity):
                category,name=key.split(':',1)
                if category=='local':return stop_capture(store,name,expected_instance=identity)
                from . import remote
                return remote.stop_receiver(remotes[name][0],expected_instance=identity)
            def publish_shutdown(value):
                status['shutdown']=value
                persist()
            retirement=retire_originals(originals,request,timeout=shutdown_timeout,notify=publish_shutdown)
            retirement['pre_stop_publication']=pre_stop_publication
            retirement['backup_worker']='not_configured'
            if backup:
                try:
                    backup.close()
                    status['backup']=dict(backup.status)
                    retirement['backup_worker']='exited' if backup.thread is None or not backup.thread.is_alive() else 'unknown'
                except Exception:
                    retirement['backup_worker']='unknown'
                if retirement['backup_worker']=='unknown':retirement['state']='unknown'
            for host in remote_children.owned:
                child=retirement['children']['remote:'+host]
                row=dict(remote_children.observations.get(host,{}))
                row.update(shutdown=child['request_state'],shutdown_state=child['process_state'],child_exit=child['exit_code'])
                remote_children.observations[host]=row
            status['remote_children']=dict(remote_children.observations)
            status['shutdown']=retirement
            status['state']='shutdown_unknown' if retirement['state']!='complete' else 'error' if failed else 'stopped'
            persist()
            if retirement['state']!='complete':
                raise ContextError('Owned acquisition shutdown unconfirmed; original children not replaced')


class RemoteChildren:
    """Opt-in acquisition supervision, independent of network admission.

    Original Popen objects prevent restart after a live-child observation gap.
    A foreign receiver is observed only, never adopted for stop or termination.
    Existing relay/feed/image cursors remain owned by the receiver transaction.
    """
    def __init__(self, sources):
        self.sources = sources
        self.owned, self.attempts, self.retry_at, self.healthy_since = {}, {}, {}, {}
        self.observations = {}

    def tick(self):
        from aegis.context import remote
        for host, (path, expected) in self.sources.items():
            now = time.monotonic()
            row = dict(state="unknown", owned=False, restart_attempts=self.attempts.get(host, 0))
            owner = self.owned.get(host)
            if owner:
                row.update(owned=True, instance=owner[0])
            try:
                if remote.load_settings(path) != expected:
                    row.update(state="configuration_mismatch", detail="Remote settings changed; explicit review required")
                elif owner and owner[1].poll() is None:
                    row.update(owned=True, instance=owner[0], process_observation="original_child_alive")
                    observed = remote.status(path)
                    if observed.get("instance") == owner[0]:
                        row["state"] = observed["state"]
                        if row["state"] == "running":
                            self.healthy_since.setdefault(host, now)
                            if now - self.healthy_since[host] >= 30:
                                self.attempts[host] = 0
                        else:
                            self.healthy_since.pop(host, None)
                    else:
                        self.healthy_since.pop(host, None)
                    # A missing/damaged/replaced receipt is not child death.
                else:
                    if owner:
                        row["previous_child_exit"] = owner[1].poll()
                    row["owned"] = False
                    self.healthy_since.pop(host, None)
                    try:
                        with capture_lock(remote.paths(path)["lock"]):
                            pass
                    except ContextError:
                        observed = remote.status(path)
                        row.update(state=observed["state"], instance=observed.get("instance"),
                                   process_observation="external_lock_owner")
                    else:
                        if now < self.retry_at.get(host, 0):
                            row.update(state="retry_wait", retry_in_seconds=round(self.retry_at[host] - now, 1))
                        else:
                            self.attempts[host] = self.attempts.get(host, 0) + 1
                            self.retry_at[host] = now + min(60, 2 ** min(self.attempts[host], 6))
                            def retain(identity, process):
                                self.owned[host] = (identity, process)
                            observed = remote.start_receiver(path, on_spawn=retain)
                            current = self.owned.get(host)
                            row.update(state=observed["state"], instance=observed.get("instance"),
                                       owned=bool(current and current[0] == observed.get("instance")))
            except (ContextError, OSError, ValueError):
                # No PID kill or new child after an uncertain original-object poll.
                row.update(state="error", detail="Cannot supervise receiver; source values omitted")
                spawned = self.owned.get(host)
                if spawned is not None and spawned is not owner:
                    row.update(owned=True, instance=spawned[0])
                self.healthy_since.pop(host, None)
            row["restart_attempts"] = self.attempts.get(host, 0)
            self.observations[host] = row
        return dict(self.observations)

    def stop_owned(self):
        from aegis.context import remote
        for host, (identity, process) in self.owned.items():
            row = dict(self.observations.get(host, {}))
            try:
                row["shutdown"] = remote.stop_receiver(self.sources[host][0], expected_instance=identity)["state"]
                row["child_exit"] = process.poll()
            except (ContextError, OSError, ValueError):
                row["shutdown"] = "unknown"
            self.observations[host] = row
        # Cooperative instance request only. No hard teardown SLA, PID reattach,
        # forced termination, registration change or foreign receiver stop.
        return dict(self.observations)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--instance")
    parser.add_argument('--launch-ticket',type=Path)
    args = parser.parse_args()
    try:
        run_supervisor(args.config, instance=args.instance, interval=10, launch_ticket=args.launch_ticket)
    except ContextError:
        # pythonw has no stderr; details live in sanitized local status, not a traceback.
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
