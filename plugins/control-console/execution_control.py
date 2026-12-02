"""Fixed-pointer control for the original bounded workflow application.

This adapter exposes status, owner-only start, and an owner-only stop request.
It deliberately accepts no command, config path, task ID, or subprocess options
from callers. It never starts a service on import or from ``status``.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping


MAX_RUNTIME_SECONDS = 1800
POINTER_RELATIVE_PATH = Path(".codex") / "workflow-execution.json"
STDOUT_LOG_NAME = "execution-control.stdout.log"
STDERR_LOG_NAME = "execution-control.stderr.log"


class ExecutionControlError(RuntimeError):
    """A fixed workflow pointer or authorization check failed."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _normalized(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(str(path).removeprefix("\\\\?\\")))


def _contained(root: Path, raw: Any, label: str, *, must_exist: bool) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ExecutionControlError(f"{label}_required")
    value = Path(raw).expanduser()
    if not value.is_absolute():
        value = root / value
    try:
        resolved = value.resolve(strict=must_exist)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ExecutionControlError(f"{label}_outside_or_unavailable") from exc
    return resolved


def _assert_no_symlink_chain(root: Path, path: Path, label: str) -> None:
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ExecutionControlError(f"{label}_outside_project") from exc
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ExecutionControlError(f"{label}_symlink_refused")


def _load_service_module(runtime_dir: Path) -> Any:
    service_path = runtime_dir / "workflow_service.py"
    if not service_path.is_file():
        raise ExecutionControlError("workflow_service_unavailable")
    module_name = "_codexteam_execution_control_workflow_service"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    path_text = str(runtime_dir)
    already_present = path_text in sys.path
    if not already_present:
        sys.path.insert(0, path_text)
    previous_bytecode_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(module_name, service_path)
        if spec is None or spec.loader is None:
            raise ExecutionControlError("workflow_service_unavailable")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    except ExecutionControlError:
        raise
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise ExecutionControlError("workflow_service_import_failed") from exc
    finally:
        sys.dont_write_bytecode = previous_bytecode_setting
        if not already_present:
            try:
                sys.path.remove(path_text)
            except ValueError:
                pass


def _open_log(path: Path) -> Any:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags, 0o600)
        return os.fdopen(fd, "ab", closefd=True)
    except OSError as exc:
        raise ExecutionControlError("log_open_failed") from exc


class ExecutionControl:
    """Control one project-pinned workflow service without arbitrary execution."""

    def __init__(self, root: str | os.PathLike[str], state_path: str | os.PathLike[str],
                 popen: Callable[..., Any] | None = None):
        try:
            self.root = Path(root).expanduser().resolve(strict=True)
            state = Path(state_path).expanduser()
            if not state.is_absolute():
                state = self.root / state
            self.state_path = state.resolve(strict=False)
            self.state_path.relative_to(self.root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ExecutionControlError("project_or_state_path_invalid") from exc
        if not self.root.is_dir():
            raise ExecutionControlError("project_root_not_directory")
        self.popen = popen or subprocess.Popen
        self._runtime_dir = self.root / "tools" / "workflow-runtime"
        self._application = self._runtime_dir / "workflow_application.py"

    @property
    def pointer_path(self) -> Path:
        return self.root / POINTER_RELATIVE_PATH

    def _load_authority(self) -> tuple[dict[str, Any], Any]:
        pointer = self.pointer_path
        _assert_no_symlink_chain(self.root, pointer, "authorization_pointer")
        try:
            raw_bytes = pointer.read_bytes()
            raw = json.loads(raw_bytes.decode("utf-8-sig"))
        except FileNotFoundError as exc:
            raise ExecutionControlError("authorization_pointer_missing") from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExecutionControlError("authorization_pointer_invalid") from exc
        required = {"owner", "config_path", "evidence_root", "task_ids"}
        if not isinstance(raw, dict) or set(raw) != required:
            raise ExecutionControlError("authorization_pointer_fields_invalid")
        owner = raw["owner"]
        task_ids = raw["task_ids"]
        if not isinstance(owner, str) or not owner.strip():
            raise ExecutionControlError("authorization_owner_invalid")
        if (not isinstance(task_ids, list) or not task_ids
                or any(not isinstance(item, str) or not item.strip() for item in task_ids)
                or len(task_ids) != len(set(task_ids))):
            raise ExecutionControlError("authorization_task_ids_invalid")

        config_path = _contained(self.root, raw["config_path"], "config_path", must_exist=True)
        evidence_root = _contained(self.root, raw["evidence_root"], "evidence_root", must_exist=True)
        _assert_no_symlink_chain(self.root, config_path, "config_path")
        _assert_no_symlink_chain(self.root, evidence_root, "evidence_root")
        if not config_path.is_file() or not evidence_root.is_dir():
            raise ExecutionControlError("pointer_target_type_invalid")

        service = _load_service_module(self._runtime_dir)
        try:
            config = service.ServiceConfig.load(config_path)
        except Exception as exc:
            raise ExecutionControlError("service_config_invalid") from exc
        if _normalized(config.db_path) != _normalized(self.state_path):
            raise ExecutionControlError("service_database_mismatch")
        if not self.state_path.parent.is_dir():
            raise ExecutionControlError("service_database_parent_missing")

        config_paths = (config.path, config.db_path, config.health_path, config.stop_path, config.lock_path)
        for path in config_paths:
            try:
                path.relative_to(self.root)
            except ValueError as exc:
                raise ExecutionControlError("service_config_path_outside_project") from exc
        for label, path in (("health_path", config.health_path), ("stop_path", config.stop_path),
                            ("lock_path", config.lock_path)):
            _assert_no_symlink_chain(self.root, path, label)
        if not config.stop_path.parent.is_dir() or not config.lock_path.parent.is_dir():
            raise ExecutionControlError("service_control_parent_missing")

        bindings = config.bindings
        if not isinstance(bindings, list) or not bindings:
            raise ExecutionControlError("service_bindings_invalid")
        authorized = set(task_ids)
        observed: set[str] = set()
        required_binding = {"actor", "role", "task_ids", "scope_version", "authority_ref", "cwd"}
        for binding in bindings:
            if not isinstance(binding, Mapping) or required_binding - set(binding):
                raise ExecutionControlError("service_binding_fields_invalid")
            ids = binding["task_ids"]
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(item, str) or not item.strip() for item in ids)
                    or len(ids) != len(set(ids)) or not set(ids).issubset(authorized)):
                raise ExecutionControlError("service_binding_task_ids_unauthorized")
            if not isinstance(binding["actor"], str) or not binding["actor"].strip() \
                    or binding["role"] not in ("worker", "owner") \
                    or not isinstance(binding["scope_version"], str) or not binding["scope_version"].strip():
                raise ExecutionControlError("service_binding_identity_invalid")
            observed.update(ids)
            for key in ("authority_ref", "cwd", "artifact_root"):
                path_value = binding.get(key)
                if path_value is None and key == "artifact_root":
                    continue
                if not isinstance(path_value, str):
                    raise ExecutionControlError("service_binding_path_invalid")
                path = Path(path_value)
                try:
                    path.relative_to(self.root)
                except ValueError as exc:
                    raise ExecutionControlError("service_binding_path_outside_project") from exc
        if observed != authorized:
            raise ExecutionControlError("service_binding_task_ids_incomplete")

        context = {"owner": owner, "config_path": config_path, "evidence_root": evidence_root,
                   "task_ids": list(task_ids), "config": config, "service_module": service}
        return context, config

    def status(self) -> dict[str, Any]:
        """Read the fixed pointer/config without touching the service lock or state."""
        try:
            context, config = self._load_authority()
            stop_requested = config.stop_path.exists()
            health_report = None
            if config.health_path.exists():
                if not config.health_path.is_file() or config.health_path.stat().st_size > 512 * 1024:
                    raise ExecutionControlError("health_report_invalid")
                try:
                    report = json.loads(config.health_path.read_text(encoding="utf-8-sig"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ExecutionControlError("health_report_invalid") from exc
                if not isinstance(report, dict):
                    raise ExecutionControlError("health_report_invalid")
                health_report = {key: report.get(key) for key in ("status", "pid", "started_at", "last_poll")}
            return {"status": "stop_requested" if stop_requested else "configured",
                    "owner": context["owner"], "task_ids": context["task_ids"],
                    "service_lock_active": None,
                    "service_state": "unknown",
                    "last_health_report": health_report,
                    "stop_requested": stop_requested,
                    "config_path": str(context["config_path"].relative_to(self.root)),
                    "evidence_root": str(context["evidence_root"].relative_to(self.root))}
        except ExecutionControlError as exc:
            return {"status": "configuration_error", "error": exc.code,
                    "service_lock_active": None, "stop_requested": None}

    def start(self, actor: str) -> dict[str, Any]:
        """Spawn only the pinned original application with fixed bounded argv."""
        context, config = self._load_authority()
        if actor != context["owner"]:
            raise ExecutionControlError("owner_only")
        if not config.same_authority():
            raise ExecutionControlError("service_config_changed")
        if config.stop_path.exists():
            return {"started": False, "status": "stop_requested", "reason": "stop_sentinel_exists"}
        if not self._application.is_file():
            raise ExecutionControlError("workflow_application_missing")
        _assert_no_symlink_chain(self.root, self._application, "workflow_application")
        if not config.same_authority():
            raise ExecutionControlError("service_config_changed")
        if not config.lock_path.parent.is_dir():
            raise ExecutionControlError("service_lock_parent_missing")
        lock = context["service_module"].ProcessFileLock(config.lock_path)
        try:
            acquired = lock.acquire()
        except Exception as exc:
            raise ExecutionControlError("service_lock_probe_failed") from exc
        if not acquired:
            return {"started": False, "status": "already_running", "reason": "service_os_lock_held"}
        lock.release()

        evidence_root = context["evidence_root"]
        for name in (STDOUT_LOG_NAME, STDERR_LOG_NAME):
            _assert_no_symlink_chain(self.root, evidence_root / name, "service_log")
        stdout_stream = _open_log(evidence_root / STDOUT_LOG_NAME)
        try:
            stderr_stream = _open_log(evidence_root / STDERR_LOG_NAME)
        except Exception:
            stdout_stream.close()
            raise
        argv = [sys.executable, str(self._application), "--config", str(context["config_path"]),
                "--evidence-root", str(evidence_root), "--max-runtime-seconds", str(MAX_RUNTIME_SECONDS)]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            if not config.same_authority():
                raise ExecutionControlError("service_config_changed")
            process = self.popen(argv, cwd=str(self.root), stdin=subprocess.DEVNULL,
                                 stdout=stdout_stream, stderr=stderr_stream,
                                 shell=False, close_fds=True, creationflags=creationflags)
        except ExecutionControlError:
            raise
        except Exception as exc:
            raise ExecutionControlError("service_process_creation_failed") from exc
        finally:
            stdout_stream.close()
            stderr_stream.close()
        return {"started": True, "status": "started", "pid": getattr(process, "pid", None),
                "readiness": "unverified", "business_execution": "unverified",
                "max_runtime_seconds": MAX_RUNTIME_SECONDS,
                "stdout_log": str((evidence_root / STDOUT_LOG_NAME).relative_to(self.root)),
                "stderr_log": str((evidence_root / STDERR_LOG_NAME).relative_to(self.root))}

    def request_stop(self, actor: str) -> dict[str, Any]:
        """Create only the configured stop sentinel; never signal or kill a process."""
        context, config = self._load_authority()
        if actor != context["owner"]:
            raise ExecutionControlError("owner_only")
        if not config.same_authority():
            raise ExecutionControlError("service_config_changed")
        path = config.stop_path
        _assert_no_symlink_chain(self.root, path, "stop_sentinel")
        if path.exists():
            if not path.is_file():
                raise ExecutionControlError("stop_sentinel_not_regular_file")
            return {"requested": True, "already_requested": True,
                    "stop_sentinel": str(path.relative_to(self.root)), "process_signalled": False}
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(path, flags, 0o600)
            os.close(fd)
        except FileExistsError:
            _assert_no_symlink_chain(self.root, path, "stop_sentinel")
            if not path.is_file():
                raise ExecutionControlError("stop_sentinel_not_regular_file")
            return {"requested": True, "already_requested": True,
                    "stop_sentinel": str(path.relative_to(self.root)), "process_signalled": False}
        except OSError as exc:
            raise ExecutionControlError("stop_sentinel_create_failed") from exc
        return {"requested": True, "already_requested": False,
                "stop_sentinel": str(path.relative_to(self.root)), "process_signalled": False}
