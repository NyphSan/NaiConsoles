"""Bounded, single-instance polling service for the existing Workflow outbox.

The service reuses the configured SQLite state, Supervisor and
WorkflowAgentExecutor.  Importing this module never starts a service or a model.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Mapping

from workflow_runtime import Workflow
from workflow_supervisor import Supervisor


class ServiceError(ValueError):
    """Raised for invalid service configuration or filesystem state."""


class LockUnavailable(ServiceError):
    """Raised when another process currently owns the OS file lock."""


_REQUIRED_CONFIG = {
    "db_path", "bindings", "poll_seconds", "max_executor_calls",
    "health_path", "stop_path", "lock_path",
}
_OPTIONAL_CONFIG = {"idle_exit_seconds"}
_MAX_POLL_SECONDS = 3600
_MAX_IDLE_SECONDS = 86400
_MAX_EXECUTOR_CALLS = 10000
_MAX_RUNTIME_SECONDS = 86400
_HISTORY_LIMIT = 100


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _path_from_config(value: Any, label: str, config_dir: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(f"{label} must be a non-empty path")
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raw = config_dir / raw
    return raw.resolve(strict=False)


def _safe_binding_config(bindings: Any, config_dir: Path) -> list[dict[str, Any]]:
    if not isinstance(bindings, list):
        raise ServiceError("bindings must be a list")
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(bindings):
        if not isinstance(item, Mapping):
            raise ServiceError(f"bindings[{index}] must be an object")
        binding = deepcopy(dict(item))
        for key in ("authority_ref", "cwd", "artifact_root"):
            if key in binding and binding[key] is not None:
                binding[key] = str(_path_from_config(binding[key], f"bindings[{index}].{key}", config_dir))
        normalized.append(binding)
    return normalized


class ServiceConfig:
    def __init__(self, path: Path, raw: Mapping[str, Any], digest: str):
        self.path = path
        self.digest = digest
        config_dir = path.parent
        self.db_path = _path_from_config(raw["db_path"], "db_path", config_dir)
        self.health_path = _path_from_config(raw["health_path"], "health_path", config_dir)
        self.stop_path = _path_from_config(raw["stop_path"], "stop_path", config_dir)
        self.lock_path = _path_from_config(raw["lock_path"], "lock_path", config_dir)
        self.bindings = _safe_binding_config(raw["bindings"], config_dir)
        poll = raw["poll_seconds"]
        if isinstance(poll, bool) or not isinstance(poll, (int, float)) or not 1 <= poll <= _MAX_POLL_SECONDS:
            raise ServiceError(f"poll_seconds must be between 1 and {_MAX_POLL_SECONDS}")
        self.poll_seconds = float(poll)
        calls = raw["max_executor_calls"]
        if type(calls) is not int or not 0 <= calls <= _MAX_EXECUTOR_CALLS:
            raise ServiceError(f"max_executor_calls must be between 0 and {_MAX_EXECUTOR_CALLS}")
        self.max_executor_calls = calls
        idle = raw.get("idle_exit_seconds", 0)
        if isinstance(idle, bool) or not isinstance(idle, (int, float)) or not 0 <= idle <= _MAX_IDLE_SECONDS:
            raise ServiceError(f"idle_exit_seconds must be between 0 and {_MAX_IDLE_SECONDS}")
        self.idle_exit_seconds = float(idle)
        all_paths = [path, self.db_path, self.health_path, self.stop_path, self.lock_path]
        normalized_paths = [os.path.normcase(str(p)) for p in all_paths]
        if len(normalized_paths) != len(set(normalized_paths)):
            raise ServiceError("config, database, health, stop, and lock paths must be distinct")

    @classmethod
    def load(cls, config_path: str | os.PathLike[str]) -> "ServiceConfig":
        try:
            path = Path(config_path).expanduser().resolve(strict=True)
        except OSError as exc:
            raise ServiceError("config_file_unavailable") from exc
        if not path.is_file():
            raise ServiceError("config_path must name a file")
        raw_bytes = path.read_bytes()
        try:
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError("config_json_invalid") from exc
        if not isinstance(raw, dict) or not _REQUIRED_CONFIG.issubset(raw) \
                or set(raw) - (_REQUIRED_CONFIG | _OPTIONAL_CONFIG):
            raise ServiceError("config_fields_invalid")
        return cls(path, raw, hashlib.sha256(raw_bytes).hexdigest())

    def same_authority(self) -> bool:
        try:
            current = self.path.read_bytes()
        except OSError:
            return False
        return hashlib.sha256(current).hexdigest() == self.digest

    def public(self) -> dict[str, Any]:
        return {
            "db_path": str(self.db_path), "bindings": deepcopy(self.bindings),
            "poll_seconds": self.poll_seconds, "max_executor_calls": self.max_executor_calls,
            "idle_exit_seconds": self.idle_exit_seconds,
            "health_path": str(self.health_path), "stop_path": str(self.stop_path),
            "lock_path": str(self.lock_path),
        }


class ProcessFileLock:
    """OS-managed exclusive byte lock; a leftover lock file is harmless."""

    def __init__(self, path: Path):
        self.path = path
        self._stream = None
        self._platform = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                self._platform = "windows"
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._platform = "posix"
        except (OSError, BlockingIOError):
            stream.close()
            return False
        self._stream = stream
        return True

    def release(self) -> None:
        stream = self._stream
        if stream is None:
            return
        try:
            stream.seek(0)
            if self._platform == "windows":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            elif self._platform == "posix":
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()
            self._stream = None

    def __enter__(self) -> "ProcessFileLock":
        if not self.acquire():
            raise LockUnavailable("service_lock_already_owned")
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


def _default_executor_factory(flow: Workflow, config: Mapping[str, Any]) -> Callable[..., Mapping[str, Any]]:
    del config
    from workflow_agent_executor import WorkflowAgentExecutor
    agent = WorkflowAgentExecutor(flow)

    def execute(handoff: Mapping[str, Any], binding: Mapping[str, Any]) -> Mapping[str, Any]:
        task_id = handoff.get("task_id")
        task_binding = deepcopy(dict(binding))
        task_binding["task_ids"] = [task_id]
        return agent(handoff, task_binding)

    return execute


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _metadata_tick(tick: Mapping[str, Any]) -> dict[str, Any]:
    processed = []
    for item in tick.get("processed", []):
        if not isinstance(item, Mapping):
            continue
        keys = ("handoff_id", "task_id", "kind", "state", "outcome", "execution_confirmed",
                "started_confirmed", "effective_progress", "needs_owner", "attention_reason",
                "verified_event_kinds", "turn_status")
        projected = {key: deepcopy(item[key]) for key in keys if key in item}
        processed.append(projected)
    deferred = []
    for item in tick.get("deferred", []):
        if isinstance(item, Mapping):
            deferred.append({key: str(item[key])[:240] for key in ("handoff_id", "task_id", "reason") if key in item})
    return {"idle": bool(tick.get("idle")), "executor_calls": int(tick.get("executor_calls", 0)),
            "processed": processed, "deferred": deferred}


class WorkflowService:
    def __init__(self, config_path: str | os.PathLike[str], *,
                 executor_factory: Callable[[Workflow, Mapping[str, Any]], Callable[..., Mapping[str, Any]]] | None = None,
                 after_tick: Callable[[Workflow, Mapping[str, Any]], Any] | None = None,
                 workflow_factory: Callable[[str], Workflow] = Workflow):
        self.config = ServiceConfig.load(config_path)
        self.executor_factory = executor_factory or _default_executor_factory
        self.after_tick = after_tick
        self.workflow_factory = workflow_factory

    def _initial_health(self) -> dict[str, Any]:
        prior: dict[str, Any] = {}
        try:
            loaded = json.loads(self.config.health_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prior = loaded
        except (OSError, json.JSONDecodeError):
            pass
        errors = prior.get("errors", [])
        attention = prior.get("attention", [])
        safe_errors = []
        if isinstance(errors, list):
            for item in errors[-_HISTORY_LIMIT:]:
                if isinstance(item, Mapping):
                    safe_errors.append({key: str(item[key])[:240] for key in
                                        ("at", "category", "task_id", "handoff_id") if key in item})
        safe_attention = []
        if isinstance(attention, list):
            for item in attention[-_HISTORY_LIMIT:]:
                if isinstance(item, Mapping):
                    safe_attention.append({key: str(item[key])[:240] for key in
                                           ("at", "handoff_id", "task_id", "kind", "reason") if key in item})
        last_progress = prior.get("last_effective_progress")
        if isinstance(last_progress, Mapping):
            last_progress = {key: deepcopy(last_progress[key]) for key in
                             ("at", "handoff_id", "task_id", "kind", "verified_event_kinds")
                             if key in last_progress}
        else:
            last_progress = None
        return {
            "pid": os.getpid(), "started_at": _utc_now(), "last_poll": None,
            "executor_calls": 0, "last_effective_progress": last_progress,
            "errors": safe_errors, "attention": safe_attention,
            "status": "starting",
        }

    def _record_error(self, health: dict[str, Any], category: str,
                      *, task_id: str | None = None, handoff_id: str | None = None) -> None:
        item: dict[str, Any] = {"at": _utc_now(), "category": str(category)[:120]}
        if task_id:
            item["task_id"] = str(task_id)[:240]
        if handoff_id:
            item["handoff_id"] = str(handoff_id)[:240]
        health["errors"].append(item)
        health["errors"] = health["errors"][-_HISTORY_LIMIT:]

    def _apply_tick(self, health: dict[str, Any], tick: Mapping[str, Any]) -> dict[str, Any]:
        safe = _metadata_tick(tick)
        health["last_poll"] = _utc_now()
        health["executor_calls"] += safe["executor_calls"]
        for item in safe["processed"]:
            if item.get("effective_progress"):
                health["last_effective_progress"] = {
                    "at": health["last_poll"], "handoff_id": item.get("handoff_id"),
                    "task_id": item.get("task_id"), "kind": item.get("kind"),
                    "verified_event_kinds": item.get("verified_event_kinds", []),
                }
            if item.get("needs_owner"):
                health["attention"].append({
                    "at": health["last_poll"], "handoff_id": item.get("handoff_id"),
                    "task_id": item.get("task_id"), "kind": item.get("kind"),
                    "reason": str(item.get("attention_reason") or "owner_attention_required")[:240],
                })
            if item.get("state") in {"unknown", "failed"}:
                self._record_error(health, f"handoff_{item['state']}",
                                   task_id=item.get("task_id"), handoff_id=item.get("handoff_id"))
        health["attention"] = health["attention"][-_HISTORY_LIMIT:]
        return safe

    def run(self, *, max_runtime_seconds: float | None = None) -> dict[str, Any]:
        if max_runtime_seconds is not None and (
                isinstance(max_runtime_seconds, bool) or not isinstance(max_runtime_seconds, (int, float))
                or not 1 <= max_runtime_seconds <= _MAX_RUNTIME_SECONDS):
            raise ServiceError(f"max_runtime_seconds must be between 1 and {_MAX_RUNTIME_SECONDS}")
        lock = ProcessFileLock(self.config.lock_path)
        if not lock.acquire():
            return {"status": "already_running", "pid": None, "executor_calls": 0,
                    "errors": 0, "attention": 0}
        health = self._initial_health()
        status = "stopped"
        try:
            if not self.config.same_authority():
                status = "configuration_changed"
                self._record_error(health, "configuration_changed_before_start")
                health["status"] = status
                _atomic_json(self.config.health_path, health)
                return self._result(health, status)
            if self.config.stop_path.exists():
                status = "stop_requested"
                health["status"] = status
                _atomic_json(self.config.health_path, health)
                return self._result(health, status)
            if self.config.max_executor_calls == 0:
                status = "max_executor_calls_reached"
                health["status"] = status
                _atomic_json(self.config.health_path, health)
                return self._result(health, status)
            if not self.config.db_path.is_file():
                raise ServiceError("configured_workflow_database_missing")
            flow = self.workflow_factory(str(self.config.db_path))
            started_mono = time.monotonic()
            idle_since: float | None = None
            executor = self.executor_factory(flow, self.config.public())
            supervisor = Supervisor(flow, self.config.bindings, executor, batch_limit=1)
            while True:
                if self.config.stop_path.exists():
                    status = "stop_requested"
                    break
                if not self.config.same_authority():
                    status = "configuration_changed"
                    self._record_error(health, "configuration_changed")
                    break
                if health["executor_calls"] >= self.config.max_executor_calls:
                    status = "max_executor_calls_reached"
                    break
                if max_runtime_seconds is not None and time.monotonic() - started_mono >= max_runtime_seconds:
                    status = "runtime_limit_reached"
                    break
                if idle_since is not None and self.config.idle_exit_seconds > 0 \
                        and time.monotonic() - idle_since >= self.config.idle_exit_seconds:
                    status = "idle_exit"
                    break
                remaining_calls = self.config.max_executor_calls - health["executor_calls"]
                supervisor.batch_limit = max(1, min(1, remaining_calls))
                try:
                    raw_tick = supervisor.tick()
                    safe_tick = self._apply_tick(health, raw_tick)
                    if safe_tick["processed"] and self.after_tick is not None:
                        try:
                            self.after_tick(flow, safe_tick)
                        except Exception as exc:
                            self._record_error(health, f"after_tick_{type(exc).__name__}")
                    _atomic_json(self.config.health_path, health)
                except Exception as exc:
                    status = "service_error"
                    self._record_error(health, type(exc).__name__)
                    break
                if not self.config.same_authority():
                    status = "configuration_changed"
                    self._record_error(health, "configuration_changed_after_tick")
                    break
                if health["executor_calls"] >= self.config.max_executor_calls:
                    status = "max_executor_calls_reached"
                    break
                if safe_tick["idle"]:
                    if idle_since is None:
                        idle_since = time.monotonic()
                else:
                    idle_since = None
                delay = self.config.poll_seconds
                if idle_since is not None and self.config.idle_exit_seconds > 0:
                    delay = min(delay, max(0.0, self.config.idle_exit_seconds - (time.monotonic() - idle_since)))
                if max_runtime_seconds is not None:
                    delay = min(delay, max(0.0, max_runtime_seconds - (time.monotonic() - started_mono)))
                time.sleep(delay)
        except Exception as exc:
            status = "service_error"
            self._record_error(health, type(exc).__name__)
        finally:
            health["status"] = status
            try:
                _atomic_json(self.config.health_path, health)
            except OSError:
                self._record_error(health, "health_write_failed")
            lock.release()
        return self._result(health, status)

    @staticmethod
    def _result(health: Mapping[str, Any], status: str) -> dict[str, Any]:
        return {
            "status": status, "pid": health.get("pid"), "started_at": health.get("started_at"),
            "last_poll": health.get("last_poll"), "executor_calls": health.get("executor_calls", 0),
            "last_effective_progress": deepcopy(health.get("last_effective_progress")),
            "error_count": len(health.get("errors", [])), "attention_count": len(health.get("attention", [])),
        }


def run_service(config_path: str | os.PathLike[str], *,
                executor_factory: Callable[[Workflow, Mapping[str, Any]], Callable[..., Mapping[str, Any]]] | None = None,
                after_tick: Callable[[Workflow, Mapping[str, Any]], Any] | None = None,
                workflow_factory: Callable[[str], Workflow] = Workflow,
                max_runtime_seconds: float | None = None) -> dict[str, Any]:
    """Run a bounded service instance; importing or testing this is inert."""
    return WorkflowService(config_path, executor_factory=executor_factory,
                           after_tick=after_tick, workflow_factory=workflow_factory).run(
                               max_runtime_seconds=max_runtime_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--max-runtime-seconds", type=float)
    args = parser.parse_args(argv)
    try:
        result = run_service(args.config, max_runtime_seconds=args.max_runtime_seconds)
    except ServiceError as exc:
        print(json.dumps({"status": "configuration_error", "error": type(exc).__name__}))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] in {"stop_requested", "idle_exit", "max_executor_calls_reached",
                                      "runtime_limit_reached", "already_running"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
