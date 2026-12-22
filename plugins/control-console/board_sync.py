"""Thin adapter from the shared workflow projection to the existing local board CLI.

This module never owns task state. Bindings and publication handoffs live in the
existing workflow SQLite; the JSON binding file is only an explicit task allowlist.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import http.client
import uuid
from urllib.parse import urlparse
from typing import Any, Callable


class BoardSyncError(ValueError):
    pass


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _read_bindings(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise BoardSyncError("board_bindings_unavailable") from None
    if not isinstance(data, dict) or set(data) != {"schema_version", "bindings"} or data["schema_version"] != 1:
        raise BoardSyncError("board_bindings_invalid_shape")
    if not isinstance(data["bindings"], list) or len(data["bindings"]) > 32:
        raise BoardSyncError("board_bindings_invalid_shape")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in data["bindings"]:
        if not isinstance(item, dict) or set(item) != {"role", "thread_id", "tasks"}:
            raise BoardSyncError("board_binding_invalid_shape")
        role, thread_id = item["role"], item["thread_id"]
        if not isinstance(role, str) or not role.strip() or len(role) > 120:
            raise BoardSyncError("board_role_invalid")
        if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 128:
            raise BoardSyncError("board_thread_id_invalid")
        key = (role.strip(), thread_id.strip())
        if key in seen:
            raise BoardSyncError("board_binding_duplicate")
        seen.add(key)
        tasks = item["tasks"]
        if not isinstance(tasks, list) or not 1 <= len(tasks) <= 100:
            raise BoardSyncError("board_tasks_invalid")
        checked: list[dict[str, str]] = []
        task_ids: set[str] = set()
        for task in tasks:
            if not isinstance(task, dict) or set(task) != {"task_id", "worker", "acceptor"}:
                raise BoardSyncError("board_task_invalid_shape")
            for field in ("task_id", "worker", "acceptor"):
                if not isinstance(task[field], str) or not task[field].strip() or len(task[field]) > 256:
                    raise BoardSyncError(f"board_{field}_invalid")
            if task["task_id"].strip() in task_ids or task["worker"].strip() == task["acceptor"].strip():
                raise BoardSyncError("board_task_duplicate_or_identity_invalid")
            task_ids.add(task["task_id"].strip())
            checked.append({k: task[k].strip() for k in ("task_id", "worker", "acceptor")})
        out.append({"role": role.strip(), "thread_id": thread_id.strip(), "tasks": checked})
    return out


def add_binding(path: Path, role: str, thread_id: str,
                tasks: list[dict[str, str]], *, expected_worker: str | None = None,
                expected_acceptor: str | None = None) -> list[dict[str, Any]]:
    """Add one explicit role/thread binding with an atomic, validated write."""
    current = _read_bindings(path)
    role, thread_id = role.strip(), thread_id.strip()
    if not role or not thread_id:
        raise BoardSyncError("board_role_thread_required")
    if any(item["role"] == role and item["thread_id"] == thread_id for item in current):
        raise BoardSyncError("board_binding_duplicate")
    if not isinstance(tasks, list) or not tasks:
        raise BoardSyncError("board_tasks_invalid")
    checked: list[dict[str, str]] = []
    seen: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {"task_id", "worker", "acceptor"}:
            raise BoardSyncError("board_task_invalid_shape")
        values: dict[str, str] = {}
        for field in ("task_id", "worker", "acceptor"):
            value = task[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise BoardSyncError(f"board_{field}_invalid")
            values[field] = value.strip()
        if values["task_id"] in seen or values["worker"] == values["acceptor"]:
            raise BoardSyncError("board_task_duplicate_or_identity_invalid")
        if expected_worker is not None and values["worker"] != expected_worker:
            raise BoardSyncError("board_worker_mismatch")
        if expected_acceptor is not None and values["acceptor"] != expected_acceptor:
            raise BoardSyncError("board_acceptor_mismatch")
        seen.add(values["task_id"])
        checked.append(values)
    updated = current + [{"role": role, "thread_id": thread_id, "tasks": checked}]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"schema_version": 1, "bindings": updated}, handle,
                      ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return updated


def append_binding_tasks(path: Path, role: str, thread_id: str,
                         tasks: list[dict[str, str]], *,
                         expected_worker: str | None = None,
                         expected_acceptor: str | None = None) -> list[dict[str, Any]]:
    """Append tasks to one existing explicit binding, preserving its identity.

    This maintenance helper never creates a missing role/thread binding and never
    changes existing task identities. New tasks must satisfy the same strict
    worker/acceptor contract before an atomic replacement is made.
    """
    current = _read_bindings(path)
    role, thread_id = role.strip(), thread_id.strip()
    matches = [item for item in current
               if item["role"] == role and item["thread_id"] == thread_id]
    if not matches:
        raise BoardSyncError("board_binding_not_found")
    if not isinstance(tasks, list) or not tasks:
        raise BoardSyncError("board_tasks_invalid")
    binding = matches[0]
    existing_ids = {task["task_id"] for task in binding["tasks"]}
    checked: list[dict[str, str]] = []
    new_ids: set[str] = set()
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {"task_id", "worker", "acceptor"}:
            raise BoardSyncError("board_task_invalid_shape")
        values: dict[str, str] = {}
        for field in ("task_id", "worker", "acceptor"):
            value = task[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise BoardSyncError(f"board_{field}_invalid")
            values[field] = value.strip()
        if values["task_id"] in existing_ids or values["task_id"] in new_ids:
            raise BoardSyncError("board_task_duplicate_or_identity_invalid")
        if values["worker"] == values["acceptor"]:
            raise BoardSyncError("board_task_duplicate_or_identity_invalid")
        if expected_worker is not None and values["worker"] != expected_worker:
            raise BoardSyncError("board_worker_mismatch")
        if expected_acceptor is not None and values["acceptor"] != expected_acceptor:
            raise BoardSyncError("board_acceptor_mismatch")
        new_ids.add(values["task_id"])
        checked.append(values)
    updated = [dict(item, tasks=list(item["tasks"])) for item in current]
    for item in updated:
        if item["role"] == role and item["thread_id"] == thread_id:
            item["tasks"].extend(checked)
            break
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump({"schema_version": 1, "bindings": updated}, handle,
                      ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return updated


def _board_state(status: str) -> str:
    return {
        "submitted": "待开始",
        "claimed": "进行中",
        "running": "进行中",
        "blocked": "有问题",
        "recovery_required": "有问题",
        "result": "已完成",
        "accepted": "已完成",
    }.get(status, "未知")


def _acceptance(row: dict[str, Any]) -> dict[str, Any]:
    accepted = row.get("acceptance") or {}
    state = accepted.get("state")
    value = {"pending": "未验收", "not_ready": "未验收", "accepted": "已验收", "unknown": "未知",
             "部分验收": "部分验收", "不适用": "不适用", "未验收": "未验收", "已验收": "已验收"}.get(state, "未知")
    result = accepted.get("evidence")
    artifacts = result.get("artifacts", []) if isinstance(result, dict) else []
    evidence = [{"label": str(item.get("path", "artifact")), "path": str(item.get("path", ""))}
                for item in artifacts if isinstance(item, dict) and isinstance(item.get("path"), str)]
    version = accepted.get("scope_version") or row.get("scope_version", "")
    decision = accepted.get("decision")
    scope = f"{version}；验收范围：{decision}" if isinstance(decision, str) and decision.strip() else version
    return {"state": value, "scope": scope, "acceptor": row.get("acceptor", ""), "evidence": evidence}


def _uuid_identity(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value[7:] if value.startswith("thread:") else value
    try:
        return str(uuid.UUID(candidate))
    except (ValueError, AttributeError):
        return None


def _progress_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _board_task(row: dict[str, Any], bound_role: str = "", bound_thread_id: str = "",
                role_rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    spec = row.get("package_spec") or {}
    recent = row.get("last_valid_action")
    blocker = row.get("blocker")
    progress_parts = []
    if isinstance(recent, dict):
        action = recent.get("action")
        if isinstance(action, str) and action.strip():
            progress_parts.append(action.strip())
        refs = recent.get("evidence")
        if isinstance(refs, list):
            progress_parts.extend(x for x in refs if isinstance(x, str) and x.strip())
    elif isinstance(recent, str) and recent.strip():
        progress_parts.append(recent.strip())
    analysis = row.get("owner_analysis")
    if isinstance(analysis, str) and analysis.strip():
        progress_parts.append("负责人分析：" + analysis.strip())
    goal = row.get("goal") or spec.get("goal") or "旧包：原始结构化目标未记录"
    acceptance = _acceptance(row)
    if row.get("legacy"):
        acceptance["state"] = "未知"
    acceptance_evidence = list(acceptance["evidence"])
    package_ref = row.get("package_ref")
    if isinstance(package_ref, str) and package_ref.strip():
        package_path = package_ref.split("#", 1)[0]
        if package_path:
            acceptance_evidence.append({"label": "原执行包依据", "path": package_path})
    worker = row.get("worker", "")
    worker_uuid = _uuid_identity(worker)
    owner_role = bound_role
    owner_thread_id = None
    if worker_uuid is not None:
        matches = [item for item in (role_rows or [])
                   if isinstance(item, dict) and _uuid_identity(item.get("thread_id")) == worker_uuid
                   and isinstance(item.get("role"), str) and item["role"].strip()]
        if len(matches) == 1:
            owner_role = matches[0]["role"]
            owner_thread_id = worker_uuid
    return {
        "id": row["task_id"], "title": goal[:160], "state": _board_state(row.get("status", "")),
        "acceptance": acceptance, "goal": goal,
        "progress": "；".join(progress_parts) if progress_parts else "无新的有效进展记录",
        "dependencies": row.get("dependencies", []),
        "blocker": blocker if isinstance(blocker, str) else "" if not blocker else _canonical(blocker),
        "next": row.get("next_action") or spec.get("next_action") or "沿原包记录确认下一步",
        "evidence": acceptance_evidence,
        "actual_owner": owner_role or bound_role,
        **({"actual_owner_thread_id": owner_thread_id} if owner_thread_id else {}),
        "executor": worker,
        "workflow_status": row.get("status"),
        "scope_version": row.get("scope_version"),
        "package_generation": row.get("package_generation"),
        "progress_at": _progress_timestamp(row.get("last_valid_action_at")),
        "execution_authorization": row.get("execution_authorization"),
    }


class BoardSync:
    def __init__(self, project_root: Path, bindings_path: Path,
                 publish_cli: Callable[[dict[str, Any]], tuple[str, dict[str, Any]] | None] | None = None,
                 can_publish: Callable[[], bool] | None = None, *,
                 roles_path: Path | None = None, cli_path: Path | None = None):
        self.root = project_root.resolve(strict=True)
        self.bindings_path = bindings_path
        self.roles_path = (roles_path or self.root / "var/board/roles.json").resolve()
        self.cli_path = (cli_path or self.root / "web-board/submit_progress.py").resolve()
        self.publish_cli = publish_cli or self._publish_cli
        self.can_publish = can_publish or self._can_publish

    def configured_bindings(self) -> list[dict[str, Any]]:
        return _read_bindings(self.bindings_path)

    @staticmethod
    def _can_publish() -> bool:
        # URL selects only a loopback board. A connection probe does not publish.
        try:
            parsed = urlparse(os.environ.get("NAICONSOLES_BOARD_URL", "http://127.0.0.1:8768/api/progress"))
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
                return False
            if parsed.path!="/api/progress" or parsed.query or parsed.fragment:
                return False
            conn=http.client.HTTPConnection(parsed.hostname,parsed.port or 80,timeout=1)
            try:
                conn.request("HEAD","/api/progress")
                response=conn.getresponse()
                return response.status==200 and response.getheader("X-Nai-Access")=="report-submission"
            finally:
                conn.close()
        except (OSError, ValueError, http.client.HTTPException):
            return False

    def _roles(self) -> dict[tuple[str, str], dict[str, Any]]:
        try:
            data = json.loads(self.roles_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise BoardSyncError("board_roles_unavailable") from None
        if not isinstance(data, list):
            raise BoardSyncError("board_roles_invalid")
        roles: dict[tuple[str, str], dict[str, Any]] = {}
        for row in data:
            if isinstance(row, dict) and isinstance(row.get("role"), str) and isinstance(row.get("thread_id"), str):
                roles[(row["role"], row["thread_id"])] = row
        return roles

    @staticmethod
    def _verified_tasks(workflow: Any, binding: dict[str, Any]) -> tuple[list, list, dict]:
        """Verify the original contract identities before reading or publishing a group."""
        ids = [t["task_id"] for t in binding["tasks"]]
        rows = workflow.list_board(task_ids=ids)["tasks"]
        actual = {row["task_id"]: row for row in rows}
        if len(actual) != len(rows) or not set(actual).issubset(ids):
            raise BoardSyncError("board_projection_ambiguous")
        valid, invalid = [], []
        for t in binding["tasks"]:
            row = actual.get(t["task_id"])
            if row and row.get("worker") == t["worker"] and row.get("acceptor") == t["acceptor"]:
                valid.append(t)
            else:
                invalid.append(t["task_id"])
        return valid, invalid, actual

    def _matching_bindings(self, workflow: Any, changed_task_id: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        configured = _read_bindings(self.bindings_path)
        configured_task_ids = {task["task_id"] for binding in configured for task in binding["tasks"]}
        if not configured:
            pending = ([{"state": "board_binding_missing", "task_id": changed_task_id,
                         "task_ids": [changed_task_id]}]
                       if changed_task_id is not None else [])
            return [], pending
        roles = self._roles()
        ready: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for binding in configured:
            key = (binding["role"], binding["thread_id"])
            if key not in roles:
                pending.append({"role": key[0], "thread_id": key[1], "state": "invalid_role_thread"})
                continue
            if changed_task_id is not None and all(t["task_id"] != changed_task_id for t in binding["tasks"]):
                continue
            try:
                valid, invalid, actual = self._verified_tasks(workflow, binding)
            except Exception:
                pending.append({"role": key[0], "thread_id": key[1], "state": "projection_unavailable"})
                continue
            if invalid:
                pending.append({"role": key[0], "thread_id": key[1], "state": "pending_binding",
                                "task_ids": invalid})
            if valid:
                acceptors = {t["acceptor"] for t in valid}
                if len(acceptors) != 1:
                    pending.append({"role": key[0], "thread_id": key[1], "state": "mixed_acceptors"})
                    continue
                ready.append({**binding, "tasks": valid, "actor": next(iter(acceptors)),
                              "rows": [actual[t["task_id"]] for t in valid]})
        if changed_task_id is not None and changed_task_id not in configured_task_ids:
            pending.append({"state": "board_binding_missing", "task_id": changed_task_id,
                            "task_ids": [changed_task_id]})
        return ready, pending

    def _owner_warning(self, context: dict[str, str]) -> str | None:
        """Flag potential conflicts only. A reporting thread need not execute its old tasks."""
        worker, owner = context.get("worker"), context.get("acceptor")
        if not worker or not owner:
            return None
        thread = _uuid_identity(worker)
        same_worker = False
        for group in self.configured_bindings():
            other = [t for t in group["tasks"] if t["acceptor"] != owner]
            if other and thread and thread == _uuid_identity(group["thread_id"]):
                return "reporting_thread_has_other_acceptor"
            same_worker |= any(t["worker"] == worker for t in other)
        return "worker_has_other_acceptor" if same_worker else None

    def sync_after_change(self, workflow: Any, changed_task_id: str) -> list[dict[str, Any]]:
        bindings, pending = self._matching_bindings(workflow, changed_task_id)
        results: list[dict[str, Any]] = []
        for row in pending:
            result = {key: row[key] for key in ("state", "role", "thread_id", "task_id", "task_ids")
                      if key in row}
            if row["state"] == "board_binding_missing":
                result["next_action"] = (
                    "原负责人核对该任务的scope与worker/acceptor后，按授权流程显式维护看板绑定；"
                    "本诊断不会自动绑定或发布。")
                try:
                    projection = workflow.list_board(task_ids=[changed_task_id])
                    rows = projection.get("tasks", []) if isinstance(projection, dict) else []
                    task = next((item for item in rows if isinstance(item, dict)
                                 and item.get("task_id") == changed_task_id), None)
                    if task is None:
                        result["context_state"] = "task_projection_not_found"
                    else:
                        context = {key: task[key] for key in ("scope_version", "worker", "acceptor")
                                   if isinstance(task.get(key), str) and task[key].strip()}
                        result["task_context"] = context
                        result["context_state"] = "available"
                        conflict = self._owner_warning(context)
                        if conflict:
                            result["binding_conflict"] = conflict
                            result["next_action"] = (
                                "既有岗位范围包含其他验收人的任务。请保留旧绑定，核对独立授权范围；"
                                "勿覆盖旧项或合并发布。显式配置的多组可用 workflow_board_overview 只读核对。")
                except Exception:
                    # The diagnostic remains actionable when projection context is unavailable.
                    result["context_state"] = "task_projection_unavailable"
            results.append(result)
        for binding in bindings:
            ids = [t["task_id"] for t in binding["tasks"]]
            workflow.bind_board(binding["role"], binding["thread_id"], ids, binding["actor"])
            projection = workflow.list_board(task_ids=ids)
            rows = [row for row in projection["tasks"] if row.get("task_id") in set(ids)]
            rows.sort(key=lambda row: ids.index(row["task_id"]))
            roles = list(self._roles().values())
            board_tasks = [_board_task(row, binding["role"], binding["thread_id"], roles)
                           for row in rows]
            latest = max((float(row.get("updated_at", 0)) for row in rows), default=0)
            reported_at = datetime.fromtimestamp(latest, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            fingerprint = [{"id": row["task_id"], "generation": row.get("package_generation"),
                            "scope_version": row.get("scope_version"), "status": row.get("status"),
                            "updated_at": row.get("updated_at")} for row in rows]
            seed = _canonical({"projection_version": 2, "role": binding["role"],
                               "thread_id": binding["thread_id"], "fingerprint": fingerprint,
                               "tasks": board_tasks})
            report_id = "cc-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
            payload = {"schema_version": 1, "role": binding["role"], "thread_id": binding["thread_id"],
                       "report_id": report_id, "reported_at": reported_at,
                       "coverage_note": "仅同步配置白名单中的本轮治理task；任务状态与验收状态分别投影。",
                       "tasks": board_tasks}
            prepared = workflow.prepare_board_publish(report_id, binding["role"], binding["thread_id"],
                                                       payload, task_ids=ids)
            results.append(self._publish_handoff(workflow, prepared.get("handoff", prepared)))
        return results

    @staticmethod
    def _recent_for_scope(workflow: Any, role: str, thread: str, ids: list[str],
                          limit: int, *, pending_only: bool = False) -> list[dict[str, Any]]:
        allowed = set(ids)
        state = "pending" if pending_only else "all"

        def matches(row):
            payload = row.get("payload")
            if not isinstance(payload, dict) or payload.get("role") != role or payload.get("thread_id") != thread:
                return False
            if pending_only and row.get("state") != "pending":
                return False
            refs = payload.get("task_refs")
            if not isinstance(refs, list) or not refs:
                return False
            values = [r.get("task_id") for r in refs if isinstance(r, dict)]
            if len(values) != len(refs) or any(not isinstance(i, str) or not i for i in values):
                return False
            selected = set(values)
            if len(values) != len(selected) or selected != allowed:
                return False
            # Older reports may omit task_ids. They are read-only evidence,
            # never eligible for a scoped send without all three projections.
            for key, field in (("task_ids", None), ("tasks", "id")):
                if key not in payload and not pending_only:
                    continue
                items = payload.get(key)
                if not isinstance(items, list) or len(items) != len(selected):
                    return False
                labels = items if field is None else [r.get(field) for r in items if isinstance(r, dict)]
                if any(not isinstance(i, str) for i in labels) or set(labels) != selected:
                    return False
            return True

        recent = getattr(workflow, "recent_board_handoffs", None)
        if recent is not None:
            return recent(recipient=thread, state=state, limit=limit, matches=matches)
        # Compatibility with small legacy adapters that do not expose a cursor.
        rows = workflow.list_handoffs(state=state, recipient=thread, kind="board_sync",
                                      task_ids=ids, limit=500)
        if pending_only and len(rows) >= 500:
            raise BoardSyncError("board_runtime_upgrade_required")
        rows = [r for r in rows if matches(r)]
        rows.sort(key=lambda r: (float(r.get("updated_at") or 0),
                                 float(r.get("created_at") or 0)), reverse=True)
        return rows[:limit]

    def status(self, workflow: Any, limit: int = 100) -> dict[str, Any]:
        bindings_config = self.configured_bindings()
        if not bindings_config:
            return {"status": "unconfigured", "reason": "board_allowlist_empty", "bindings": [],
                    "configured_pending": [], "handoff_summary": {"sampled": 0, "per_binding_limit": limit,
                    "state_counts_in_sample": {}, "counts_are_totals": False,
                    "coverage_note": "未配置绑定，无handoff样本。"}, "handoffs": []}
        configured = {(row["role"], row["thread_id"]): {task["task_id"] for task in row["tasks"]}
                      for row in bindings_config}
        acceptors = {(row["role"], row["thread_id"]): {
            task["task_id"]: task["acceptor"] for task in row["tasks"]} for row in bindings_config}
        ready, pending = self._matching_bindings(workflow)
        # Keep durable bindings separate from diagnostic reads. A status query
        # must neither bind a task nor describe a missing registration as live.
        stored = {(row["role"], row["thread_id"]): row for row in workflow.list_board_bindings()
                  if (row.get("role"), row.get("thread_id")) in configured}
        bindings = []
        handoffs = []
        for current in ready:
            key = (current["role"], current["thread_id"])
            ids = [task["task_id"] for task in current["tasks"]]
            binding = stored.get(key)
            if binding is None or set(binding.get("task_ids", [])) != set(ids):
                reason = "runtime_binding_missing" if binding is None else "runtime_binding_mismatch"
                pending.append({"role": key[0], "thread_id": key[1], "state": "pending_binding",
                                "reason": reason, "task_ids": ids,
                                "next_action": "核对本机绑定和原验收人，按当前任务范围同步。状态查询不会自动绑定或派送。"})
            else:
                bindings.append(binding)
            candidates = self._recent_for_scope(workflow, key[0], key[1], ids, limit)
            allowed_ids = set(ids)
            binding_handoffs = []
            for row in candidates:
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                task_ids = payload.get("task_ids")
                if not isinstance(task_ids, list):
                    refs = payload.get("task_refs")
                    if not isinstance(refs, list):
                        continue
                    task_ids = [ref.get("task_id") for ref in refs if isinstance(ref, dict)]
                if any(not isinstance(item, str) or item not in allowed_ids for item in task_ids):
                    continue
                safe_ids = sorted(set(task_ids))
                if not safe_ids:
                    continue
                raw_state = row.get("state")
                state = raw_state if isinstance(raw_state, str) and raw_state in {
                    "pending", "sending", "submitted", "failed", "unknown", "superseded"} else "unknown"
                binding_handoffs.append({
                    **{key: row.get(key) for key in ("handoff_id", "event_id", "task_id", "generation",
                                                       "scope_version", "recipient", "created_at", "updated_at")},
                    "task_ids": safe_ids,
                    "acceptors": sorted({acceptors[key][item]
                                         for item in safe_ids}),
                    "state": state,
                    "receipt": self._safe_receipt(row.get("receipt")),
                })
            latest_submitted = {}
            for item in binding_handoffs:
                if item["state"] == "submitted":
                    scope = tuple(item["task_ids"])
                    latest_submitted[scope] = max(latest_submitted.get(scope, 0),
                        float(item.get("updated_at") or item.get("created_at") or 0))
            for item in binding_handoffs:
                scope = tuple(item["task_ids"])
                item["classification"] = ("historical_failure"
                    if item["state"] == "failed" and latest_submitted.get(scope, 0) >
                    float(item.get("updated_at") or item.get("created_at") or 0) else item["state"])
                item["next_action"] = self._handoff_next_action(
                    item["state"], item["receipt"], item["classification"])
            handoffs.extend(binding_handoffs)
        counts = {state: 0 for state in ("pending", "sending", "submitted", "failed", "historical_failure",
                                         "unknown", "superseded")}
        for item in handoffs:
            counts[item["classification"]] = counts.get(item["classification"], 0) + 1
        return {"bindings": [{"role": x.get("role"), "thread_id": x.get("thread_id"),
                              "task_ids": x.get("task_ids", []),
                              "acceptors": sorted(set(acceptors[(x.get("role"), x.get("thread_id"))].values())),
                              "updated_at": x.get("updated_at")}
                             for x in bindings],
                "configured_pending": pending,
                "handoff_summary": {"sampled": len(handoffs), "per_binding_limit": limit,
                                    "state_counts_in_sample": counts, "counts_are_totals": False,
                                    "coverage_note": ("按同岗位、同接收方及相同完整任务集合取最新limit条；更早记录覆盖未知，计数非总量。"
                                        if hasattr(workflow, "recent_board_handoffs") else
                                        "旧版运行时仅取首批候选，后续覆盖未知，计数非总量。")},
                "handoffs": handoffs}

    @staticmethod
    def _safe_receipt(receipt: Any) -> dict[str, Any]:
        if not isinstance(receipt, dict):
            return {}
        safe: dict[str, Any] = {}
        reason = receipt.get("reason")
        if isinstance(reason, str) and reason in {"board_cli_missing", "board_rejected", "board_delivery_unknown",
                      "publisher_exception", "reported_at_conflict"}:
            safe["reason"] = reason
        exit_code = receipt.get("exit_code")
        if type(exit_code) is int and -1 <= exit_code <= 255:
            safe["exit_code"] = exit_code
        http_status = receipt.get("http_status")
        if type(http_status) is int and 100 <= http_status <= 599:
            safe["http_status"] = http_status
        return safe

    @staticmethod
    def _handoff_next_action(state: str, receipt: Any, classification: str | None = None) -> str:
        safe = BoardSync._safe_receipt(receipt)
        if classification == "historical_failure":
            return "已有较新同范围报告成功提交；保留此失败历史，不作为当前阻塞。"
        if state == "pending":
            return "先用只读读回确认共享看板；服务恢复后由原责任方显式派送。"
        if state == "failed" and safe.get("reason") == "reported_at_conflict":
            return "沿原看板API提交当前事实；保留旧报告，不改旧时间后重发。"
        if state == "failed":
            return "核对安全错误分类和原任务；修因后生成新报告，不自动重发。"
        if state in {"unknown", "sending"}:
            return "先按报告ID只读核对；确认结果后由绑定acceptor归并，不重发。"
        if state == "submitted":
            return "用只读读回核对报告ID和任务范围。"
        if state == "superseded":
            return "按当前任务事实生成新报告，保留旧快照。"
        return "由绑定acceptor核对原handoff。"

    def flush(self, workflow: Any, limit: int = 100,
              task_ids: list[str] | None = None) -> dict[str, Any]:
        bindings = self.configured_bindings()
        if not bindings:
            return {"state": "unconfigured", "reason": "board_allowlist_empty", "considered": 0, "results": []}
        if task_ids is None:
            # Preserve the existing explicit unscoped flush behavior.
            handoffs = []
            for binding in bindings:
                handoffs.extend(workflow.list_handoffs(state="pending", recipient=binding["thread_id"],
                    kind="board_sync", task_ids=[task["task_id"] for task in binding["tasks"]], limit=1))
                if handoffs:
                    break
        else:
            if (not isinstance(task_ids, list) or not task_ids or len(task_ids) > 100
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 300 for item in task_ids)
                    or len(task_ids) != len(set(task_ids))):
                raise BoardSyncError("task_ids_invalid")
            selected = set(task_ids)
            exact = [binding for binding in bindings
                     if {task["task_id"] for task in binding["tasks"]} == selected]
            if len(exact) != 1:
                raise BoardSyncError("task_ids_not_exact_configured_binding")
            ready, _ = self._matching_bindings(workflow)
            binding = next((row for row in ready
                            if {task["task_id"] for task in row["tasks"]} == selected), None)
            if binding is None:
                raise BoardSyncError("task_ids_binding_not_current")
            handoffs = self._recent_for_scope(workflow, binding["role"], binding["thread_id"],
                                              task_ids, 1, pending_only=True)
        sent = [self._publish_handoff(workflow, row) for row in handoffs]
        # Unknown/sending/submitted/failed are deliberately excluded. Failed records
        # require a fresh report id; a later real state change creates one.
        return {"considered": len(handoffs), "results": sent}

    def _publish_handoff(self, workflow: Any, handoff: dict[str, Any]) -> dict[str, Any]:
        handoff_id = handoff.get("handoff_id")
        try:
            if not self.can_publish():
                return {"handoff_id": handoff_id, "state": "pending", "reason": "board_endpoint_unavailable"}
        except Exception:
            return {"handoff_id": handoff_id, "state": "pending", "reason": "board_endpoint_check_failed"}
        try:
            reserved = workflow.reserve_board_publish(handoff_id, "control_console_board_publisher")
        except Exception:
            return {"handoff_id": handoff_id, "state": "not_reserved"}
        if not reserved.get("reserved"):
            return {"handoff_id": handoff_id, "state": reserved.get("state", reserved.get("reason", "unknown"))}
        handoff = reserved.get("handoff", {})
        try:
            outcome, receipt = self.publish_cli(handoff["payload"])
        except Exception:
            outcome, receipt = "unknown", {"reason": "publisher_exception"}
        try:
            recorded = workflow.record_board_publish(handoff_id, "control_console_board_publisher", outcome, receipt)
            return {"handoff_id": handoff_id, "state": recorded.get("state", outcome)}
        except Exception:
            # The board request may have reached the local service. Keep `sending`
            # in the durable outbox and never resubmit it automatically.
            return {"handoff_id": handoff_id, "state": "sending"}

    def _publish_cli(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if not self.cli_path.is_file():
            return "failed", {"reason": "board_cli_missing"}
        fd, name = tempfile.mkstemp(prefix="control-console-board-", suffix=".json")
        path = Path(name)
        try:
            with open(fd, "w", encoding="utf-8", closefd=True) as stream:
                stream.write(_canonical(payload))
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(self.cli_path), "--file", str(path)],
                                    cwd=str(self.root), capture_output=True, text=True, encoding="utf-8",
                                    timeout=25, check=False)
            if result.returncode == 0:
                try:
                    reply = json.loads(result.stdout)
                    code = int(reply.get("status", 200)) if isinstance(reply, dict) else 200
                except (ValueError, json.JSONDecodeError):
                    code = 200
                return "submitted", {"exit_code": result.returncode, "http_status": code}
            if result.returncode == 1:
                reason = "board_rejected"
                try:
                    body = json.loads(result.stdout)
                    error = body.get("error") if isinstance(body, dict) else None
                    if error == "HTTP 409 Conflict: reported_at is older than the latest report for this role":
                        reason = "reported_at_conflict"
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
                return "failed", {"exit_code": 1, "reason": reason}
            if result.returncode == 2:
                return "unknown", {"exit_code": 2, "reason": "board_delivery_unknown"}
            return "unknown", {"exit_code": result.returncode, "reason": "board_delivery_unknown"}
        except (OSError, subprocess.TimeoutExpired):
            # A timeout or broken pipe can occur after the request reached the board.
            return "unknown", {"reason": "board_delivery_unknown"}
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
