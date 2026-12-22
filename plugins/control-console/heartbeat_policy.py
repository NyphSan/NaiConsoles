"""User-controlled heartbeat policy and deterministic task selection.

The policy is deliberately separate from the scheduler.  The host may wake the
console, but the console decides whether a tick is enabled and what it should
look at first.  Writes are atomic and the default is disabled.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Mapping


POLICY_RELATIVE_PATH = Path("var") / "config" / "heartbeat-policy.json"
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 24 * 60 * 60
DEFAULT_INTERVAL_SECONDS = 600
POLICY_VERSION = 1
EXECUTABLE_STATUSES = frozenset({"submitted", "ready", "running", "blocked"})
REVIEW_PENDING_STATUSES = frozenset({"result"})


def _is_heartbeat_maintenance_task(task: Mapping[str, Any]) -> bool:
    """The heartbeat is a driver, so its own implementation card is never work."""
    task_id = str(task.get("task_id", "")).upper()
    goal = str(task.get("goal", "")).lower()
    return "HEARTBEAT" in task_id or "心跳" in goal


class HeartbeatPolicyError(ValueError):
    """The local user-controlled heartbeat policy is invalid."""


@dataclass(frozen=True)
class HeartbeatPolicy:
    enabled: bool = False
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    priority: str = "board_then_optimize"
    version: int = POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "enabled": self.enabled,
            "interval_seconds": self.interval_seconds,
            "priority": self.priority,
        }


def policy_path(project_root: str | os.PathLike[str]) -> Path:
    root = Path(project_root).expanduser().resolve(strict=True)
    path = root / POLICY_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _validate(raw: Mapping[str, Any]) -> HeartbeatPolicy:
    if raw.get("version", POLICY_VERSION) != POLICY_VERSION:
        raise HeartbeatPolicyError("policy_version_unsupported")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise HeartbeatPolicyError("enabled_must_be_boolean")
    interval = raw.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)
    if type(interval) is not int or isinstance(interval, bool):
        raise HeartbeatPolicyError("interval_seconds_must_be_integer")
    if not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS:
        raise HeartbeatPolicyError("interval_seconds_out_of_range")
    priority = raw.get("priority", "board_then_optimize")
    if priority != "board_then_optimize":
        raise HeartbeatPolicyError("priority_mode_unsupported")
    return HeartbeatPolicy(enabled=enabled, interval_seconds=interval, priority=priority)


def load_policy(project_root: str | os.PathLike[str]) -> HeartbeatPolicy:
    path = policy_path(project_root)
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return HeartbeatPolicy()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HeartbeatPolicyError("policy_unreadable") from exc
    if not isinstance(raw, dict):
        raise HeartbeatPolicyError("policy_must_be_object")
    return _validate(raw)


def save_policy(project_root: str | os.PathLike[str], *, enabled: bool | None = None,
                interval_seconds: int | None = None, actor: str = "local-owner") -> dict[str, Any]:
    current = load_policy(project_root)
    candidate = _validate({
        "version": POLICY_VERSION,
        "enabled": current.enabled if enabled is None else enabled,
        "interval_seconds": current.interval_seconds if interval_seconds is None else interval_seconds,
        "priority": current.priority,
    })
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 200:
        raise HeartbeatPolicyError("actor_invalid")
    path = policy_path(project_root)
    payload = {
        **candidate.to_dict(),
        "updated_at": time.time(),
        "updated_by": actor,
    }
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return {"policy": candidate.to_dict(), "updated_by": actor, "path": str(path)}


def choose_tick_action(policy: HeartbeatPolicy, tasks: list[Mapping[str, Any]],
                       available_task_ids: set[str] | None = None) -> dict[str, Any]:
    """Select all executable board work before optimization review.

    A heartbeat is a coordination tick. It only treats tasks with an explicit
    dispatch binding as executable. This prevents archived or unbound rows from
    being presented as active work. It still returns the complete deterministic
    set instead of silently reducing several responsibilities to the first row.
    """
    if not policy.enabled:
        return {"action": "disabled", "reason": "heartbeat_disabled"}
    candidates = []
    review_pending_count = 0
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        task_id = task.get("task_id")
        status = task.get("status")
        if not (isinstance(task_id, str) and task_id.strip()):
            continue
        if _is_heartbeat_maintenance_task(task):
            continue
        if status in REVIEW_PENDING_STATUSES:
            review_pending_count += 1
            continue
        if available_task_ids is not None and task_id not in available_task_ids:
            continue
        if status in EXECUTABLE_STATUSES:
            candidates.append(task)
    if candidates:
        return {
            "action": "board_tasks",
            "task_ids": [task["task_id"] for task in candidates],
            "tasks": [
                {"task_id": task["task_id"], "status": task.get("status")}
                for task in candidates
            ],
            "count": len(candidates),
        }
    decision = {"action": "optimization_review", "reason": "no_executable_board_task"}
    if review_pending_count:
        decision["review_pending_count"] = review_pending_count
    return decision
