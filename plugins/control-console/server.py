"""Local stdio MCP adapter for the existing CodexTeam workflow metadata state machine."""
from __future__ import annotations

import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable

import board_sync as board_sync_module
from board_sync import BoardSync, BoardSyncError
from board_readback import BoardReadback
from thread_dispatch import DispatchError, ThreadDispatch


MAX_LINE_BYTES = 1_048_576
MAX_TEXT = 4096


def _unbound_executable_task_ids(tasks: Any, bound_task_ids: set[str], executable_statuses, is_maintenance_task=None) -> list[str]:
    """Return executable board rows that have no explicit dispatch binding."""
    if not isinstance(tasks, list):
        return []
    is_maintenance_task = is_maintenance_task or (lambda _task: False)
    return [
        task["task_id"]
        for task in tasks
        if isinstance(task, dict)
        and task.get("status") in executable_statuses
        and isinstance(task.get("task_id"), str)
        and task["task_id"] not in bound_task_ids
        and not is_maintenance_task(task)
    ]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("module_unavailable")
    module = importlib.util.module_from_spec(spec)
    # Register before execution so decorators and type-aware module code can
    # resolve ``__module__`` during import (for example dataclasses).
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class SafeInputError(ValueError):
    pass


class ControlConsole:
    def __init__(self, project_root: Path, state_path: Path, board_bindings_path: Path | None = None,
                 board_roles_path: Path | None = None, board_cli_path: Path | None = None,
                 dispatch_bindings_path: Path | None = None, thread_db_path: Path | None = None,
                 codex_path: Path | None = None):
        self.project_root = project_root.resolve(strict=True)
        if not self.project_root.is_dir():
            raise SafeInputError("project_root_invalid")
        self.state_path = self._contained(state_path, "state", must_exist=False)
        if not self.state_path.parent.is_dir():
            raise SafeInputError("state_parent_missing")
        # The plugin may be copied into a local marketplace cache. Source modules
        # remain owned by the explicitly configured project root.
        root = self.project_root
        self.workflow_runtime = _load_module("control_console_workflow_runtime", root / "tools/workflow-runtime/workflow_runtime.py")
        self.delta_helper = _load_module("control_console_coordination_delta", root / "tools/workflow-quality/read_coordination_delta.py")
        self.workflow = self.workflow_runtime.Workflow(self.state_path)
        configured_bindings = board_bindings_path or root / "var/config/board-bindings.json"
        self.board_bindings_path = self._contained(configured_bindings, "board_bindings", must_exist=False)
        configured_roles = self._contained(board_roles_path or root / "var/board/roles.json", "board_roles", must_exist=False)
        configured_cli = self._contained(board_cli_path or root / "web-board/submit_progress.py", "board_cli", must_exist=False)
        self.board_sync = BoardSync(root, self.board_bindings_path,
            roles_path=configured_roles, cli_path=configured_cli)
        self.board_readback = BoardReadback()
        configured_dispatch = self._contained(dispatch_bindings_path or root / "var/config/dispatch-bindings.json",
            "dispatch_bindings", must_exist=False)
        explicit_thread_db = Path(thread_db_path).expanduser().resolve() if thread_db_path is not None else None
        explicit_codex = Path(codex_path).expanduser().resolve() if codex_path is not None else None
        self.thread_dispatch = ThreadDispatch(root, bindings_path=configured_dispatch,
            thread_db=explicit_thread_db, codex_path=explicit_codex)

    def _contained(self, raw: str | os.PathLike[str], field: str, *, must_exist: bool = True) -> Path:
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = self.project_root / path
            resolved = path.resolve(strict=must_exist)
            resolved.relative_to(self.project_root)
        except (OSError, RuntimeError, ValueError):
            raise SafeInputError(f"{field}_outside_or_invalid") from None
        if must_exist and not resolved.exists():
            raise SafeInputError(f"{field}_missing")
        return resolved

    @staticmethod
    def _string(value: Any, field: str, *, max_len: int = MAX_TEXT) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > max_len:
            raise SafeInputError(f"{field}_invalid")
        return value.strip()

    @staticmethod
    def _exact_keys(value: Any, allowed: set[str], required: set[str], field: str) -> dict[str, Any]:
        if not isinstance(value, dict) or set(value) - allowed or required - set(value):
            raise SafeInputError(f"{field}_invalid_shape")
        return value

    def submit(self, args: dict[str, Any]) -> dict[str, Any]:
        contract = args["contract"]
        required = {"task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref"}
        self._exact_keys(contract, required, required, "contract")
        root = self._contained(contract["artifact_root"], "artifact_root")
        package_ref = self._string(contract["package_ref"], "package_ref")
        ref_path = package_ref.split("#", 1)[0]
        if not ref_path:
            raise SafeInputError("package_ref_invalid")
        self._contained(ref_path, "package_ref")
        payload = dict(contract)
        payload["artifact_root"] = str(root)
        return self.workflow.submit(payload)

    def submit_package(self, args: dict[str, Any]) -> dict[str, Any]:
        contract = args["contract"]
        required = {"task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref", "package_spec"}
        self._exact_keys(contract, required, required, "contract")
        root = self._contained(contract["artifact_root"], "artifact_root")
        package_ref = self._string(contract["package_ref"], "package_ref")
        ref_path = package_ref.split("#", 1)[0]
        if not ref_path:
            raise SafeInputError("package_ref_invalid")
        self._contained(ref_path, "package_ref")
        payload = dict(contract)
        payload["artifact_root"] = str(root)
        return self.workflow.submit_package(payload, self._string(args["actor"], "actor"))

    def propose_package(self, args: dict[str, Any]) -> dict[str, Any]:
        """Let a role report a bounded feature/Bug proposal without dispatching it."""
        contract = args["contract"]
        required = {"task_id", "scope_version", "worker", "acceptor", "dependencies",
                    "artifact_root", "package_ref", "package_spec"}
        self._exact_keys(contract, required, required, "contract")
        root = self._contained(contract["artifact_root"], "artifact_root")
        package_ref = self._string(contract["package_ref"], "package_ref")
        ref_path = package_ref.split("#", 1)[0]
        if not ref_path:
            raise SafeInputError("package_ref_invalid")
        self._contained(ref_path, "package_ref")
        payload = dict(contract)
        payload["artifact_root"] = str(root)
        proposal_id = args.get("proposal_id")
        if proposal_id is not None:
            proposal_id = self._string(proposal_id, "proposal_id", max_len=300)
        proposal_type = args.get("proposal_type", "feature")
        priority = args.get("priority", "normal")
        return self.workflow.propose_package(
            payload, self._string(args["proposer"], "proposer"), proposal_type, priority, proposal_id)

    def promote_proposal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.promote_proposal(
            self._string(args["proposal_id"], "proposal_id", max_len=300),
            self._string(args["actor"], "actor"))

    def reject_proposal(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.reject_proposal(
            self._string(args["proposal_id"], "proposal_id", max_len=300),
            self._string(args["actor"], "actor"), self._string(args["reason"], "reason"))

    def list_proposals(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"proposals": self.workflow.list_proposals(args.get("status", "pending"), args.get("limit", 100))}

    def claim(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = self._string(args["task_id"], "task_id")
        actor = self._string(args["actor"], "actor")
        lease_seconds = args.get("lease_seconds", 900)
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 86400:
            raise SafeInputError("lease_seconds_invalid")
        return self.workflow.claim(actor, lease_seconds, task_id=task_id)

    def set_execution_authorization(self, args: dict[str, Any]) -> dict[str, Any]:
        decision = self.workflow.set_execution_authorization(
            self._string(args["task_id"], "task_id"), self._string(args["actor"], "actor"),
            self._string(args["decision"], "decision"), self._string(args["scope_version"], "scope_version"),
            args["package_generation"], self._string(args["reason"], "reason"))
        return decision

    def execution_authorization(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args["package_generation"]
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        operation = args.get("operation", "write")
        if operation not in ("claim", "start", "write", "checkpoint", "report", "block"):
            raise SafeInputError("operation_invalid")
        return self.workflow.execution_authorization(
            self._string(args["task_id"], "task_id"), self._string(args["scope_version"], "scope_version"),
            generation, self._string(args["actor"], "actor"),
            self._string(args["claim_token"], "claim_token") if args.get("claim_token") is not None else None,
            operation)

    def set_entry_requirements(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args.get("package_generation")
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        return self.workflow.set_entry_requirements(
            self._string(args["task_id"], "task_id"), self._string(args["actor"], "actor"),
            self._string(args["scope_version"], "scope_version"), generation, args["requirements"])

    def write_artifact(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args.get("package_generation")
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        content = args.get("content")
        if not isinstance(content, str) or len(content) > 1_048_576:
            raise SafeInputError("content_invalid")
        return self.workflow.write_artifact(
            self._string(args["task_id"], "task_id"), self._string(args["actor"], "actor"),
            self._string(args["claim_token"], "claim_token"),
            self._string(args["scope_version"], "scope_version"), generation,
            self._string(args["artifact_path"], "artifact_path"),
            content)

    def original_entry_readback(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args.get("package_generation")
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        return self.workflow.original_entry_readback(
            self._string(args["task_id"], "task_id"), self._string(args["actor"], "actor"),
            self._string(args["scope_version"], "scope_version"), generation,
            self._string(args["evidence_type"], "evidence_type"),
            self._string(args["artifact_path"], "artifact_path"))

    def checkpoint(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args["package_generation"]
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        artifacts = args["artifacts"]
        if not isinstance(artifacts, list):
            raise SafeInputError("artifacts_invalid")
        return self.workflow.checkpoint(
            self._string(args["task_id"], "task_id"), self._string(args["actor"], "actor"),
            self._string(args["claim_token"], "claim_token"), self._string(args["scope_version"], "scope_version"),
            generation, self._string(args["action"], "action"), self._string(args["evidence"], "evidence"),
            self._string(args["next_action"], "next_action"), artifacts)

    def execution_checkpoint(self, args: dict[str, Any]) -> dict[str, Any]:
        generation = args["package_generation"]
        if type(generation) is not int or generation < 1:
            raise SafeInputError("package_generation_invalid")
        return self.workflow.execution_checkpoint(self._string(args["task_id"], "task_id"),
                                                  self._string(args["scope_version"], "scope_version"),
                                                  generation)

    def start(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.start(self._string(args["task_id"], "task_id"),
                                   self._string(args["actor"], "actor"),
                                   self._string(args["claim_token"], "claim_token"))

    def report(self, args: dict[str, Any]) -> dict[str, Any]:
        result = args["result"]
        if not isinstance(result, dict):
            raise SafeInputError("result_invalid")
        return self.workflow.result(self._string(args["task_id"], "task_id"),
                                    self._string(args["actor"], "actor"),
                                    self._string(args["claim_token"], "claim_token"), result)

    def accept(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.accept(self._string(args["task_id"], "task_id"),
                                    self._string(args["actor"], "actor"),
                                    self._string(args["decision"], "decision"))

    def reject_result(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.reject_result(self._string(args["task_id"], "task_id"),
                                           self._string(args["actor"], "actor"),
                                           self._string(args["reason"], "reason"),
                                           self._string(args["evidence"], "evidence"),
                                           self._string(args["next_action"], "next_action"))

    def recover(self, args: dict[str, Any]) -> dict[str, Any]:
        if type(args["confirm_no_inflight"]) is not bool:
            raise SafeInputError("confirm_no_inflight_invalid")
        revoke_active = args.get("revoke_active", False)
        if type(revoke_active) is not bool:
            raise SafeInputError("revoke_active_invalid")
        reason = args.get("reason")
        if reason is not None:
            reason = self._string(reason, "reason")
        if revoke_active and reason is None:
            raise SafeInputError("active_revocation_reason_required")
        return self.workflow.recover(self._string(args["task_id"], "task_id"),
                                     self._string(args["actor"], "actor"), args["confirm_no_inflight"],
                                     revoke_active, reason)

    def progress(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.progress(self._string(args["task_id"], "task_id"),
                                      self._string(args["actor"], "actor"),
                                      self._string(args["claim_token"], "claim_token"),
                                      self._string(args["action"], "action"),
                                      self._string(args["evidence"], "evidence"),
                                      self._string(args["next_action"], "next_action"))

    @staticmethod
    def _string_list(value: Any, field: str, *, max_items: int = 100) -> list[str]:
        if not isinstance(value, list) or len(value) > max_items or any(
                not isinstance(item, str) or not item.strip() or len(item) > MAX_TEXT for item in value):
            raise SafeInputError(f"{field}_invalid")
        return [item.strip() for item in value]

    def block(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.block(self._string(args["task_id"], "task_id"),
                                   self._string(args["actor"], "actor"),
                                   self._string(args["claim_token"], "claim_token"),
                                   self._string(args["blocker"], "blocker"),
                                   self._string(args["evidence"], "evidence"),
                                   self._string(args["last_valid_action"], "last_valid_action"),
                                   self._string(args["next_action"], "next_action"))

    def analyze_blocked(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.workflow.analyze_blocked(self._string(args["task_id"], "task_id"),
                                             self._string(args["actor"], "actor"),
                                             self._string(args["analysis"], "analysis"),
                                             self._string(args["evidence"], "evidence"),
                                             self._string(args["disposition"], "disposition"),
                                             self._string(args["next_action"], "next_action"))

    def revise(self, args: dict[str, Any]) -> dict[str, Any]:
        spec = args["package_spec"]
        self._exact_keys(spec, {"goal", "inputs", "acceptance", "write_bounds", "next_action"},
                         {"goal", "inputs", "acceptance", "write_bounds", "next_action"}, "package_spec")
        return self.workflow.revise(self._string(args["task_id"], "task_id"),
                                    self._string(args["actor"], "actor"),
                                    self._string(args["new_scope_version"], "new_scope_version"), spec)

    def board_status(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = args.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise SafeInputError("limit_invalid")
        result = self.board_sync.status(self.workflow, limit)
        checks = []
        snapshot: dict[str, Any] = {}

        def read_once():
            if "response" not in snapshot and "error" not in snapshot:
                try:
                    snapshot["response"] = self.board_readback._http_get()
                except Exception as exc:
                    snapshot["error"] = exc
            if "error" in snapshot:
                raise snapshot["error"]
            return snapshot["response"]

        reader = BoardReadback(http_get=read_once)
        for binding in result.get("bindings", []):
            task_ids = binding.get("task_ids", [])
            try:
                readback = reader.read(self.workflow, self.board_sync, task_ids)
            except Exception:
                readback = {"status": "readback_unavailable", "reason": "readback_failed"}
            readback_state = readback.get("status") if isinstance(readback, dict) else "unknown"
            if readback_state == "readback_ok":
                missing = readback.get("missing_task_ids", [])
                api_state = "responding_incomplete" if missing else "healthy"
            elif readback_state == "readback_not_published":
                missing = task_ids
                api_state = "responding_no_report"
            elif readback_state == "readback_unavailable":
                missing = []
                api_state = "unavailable"
            else:
                missing = []
                api_state = "unknown"
            card = readback.get("card") if isinstance(readback, dict) else None
            reason = readback.get("reason") if isinstance(readback, dict) else None
            if not isinstance(reason, str) or reason not in {"binding_unavailable", "board_service_unavailable", "board_http_unavailable",
                              "board_response_too_large", "board_response_invalid", "board_response_ambiguous",
                              "binding_ambiguous_or_task_unbound", "task_ids_invalid", "readback_failed"}:
                reason = None
            checks.append({"role": binding.get("role"), "task_ids": task_ids,
                           "api_state": api_state, "readback_state": readback_state,
                           "reason": reason,
                           "report_id": card.get("report_id") if isinstance(card, dict) else None,
                           "returned_task_count": len(card.get("tasks", [])) if isinstance(card, dict)
                               and isinstance(card.get("tasks"), list) else 0,
                           "missing_task_count": len(missing) if isinstance(missing, list) else 0,
                           "next_action": ("恢复服务后重新调用状态检查；此处未自动派送或重启。"
                               if api_state == "unavailable" else
                               "按原报告ID和任务范围核对读回。" if api_state == "healthy" else
                               "确认该绑定报告是否应已发布，再沿原API处理。" if api_state == "responding_no_report" else
                               "核对绑定和任务白名单；此结果不能证明API健康。")})
        states = {row["api_state"] for row in checks}
        if not checks or states == {"unknown"}:
            overall = "unknown"
        elif "unknown" in states or "unavailable" in states or "responding_incomplete" in states:
            overall = "unavailable" if states == {"unavailable"} else "degraded"
        elif states == {"healthy"}:
            overall = "healthy"
        else:
            overall = "responding"
        result["api_health"] = {"state": overall, "sampled_bindings": len(checks),
            "checks": checks,
            "warning": "共享看板API未返回可读响应；handoff状态仍是有界样本。" if overall in {"unavailable", "degraded"} else None,
            "next_action": ("恢复原服务后重新查询状态；本次未自动派送或重启。"
                            if overall == "unavailable" else
                            "逐绑定核对读回状态与handoff下一步。" if overall in {"healthy", "responding"} else
                            "核对配置白名单和读取范围；健康状态仍未知。"),
            "coverage_note": "每次状态调用共用一次固定loopback GET快照，按绑定逐一校验；仅检查配置白名单，不轮询。"}
        return result

    def board_overview(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.board_readback.overview(self.workflow, self.board_sync, args["task_ids"])

    def board_readback_result(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.board_readback.read(self.workflow, self.board_sync, args.get("task_ids"))

    def board_flush(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = args.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise SafeInputError("limit_invalid")
        task_ids = args.get("task_ids")
        if task_ids is not None:
            task_ids = self._string_list(task_ids, "task_ids", max_items=100)
            if not task_ids or any(len(task_id) > 300 for task_id in task_ids) \
                    or len(task_ids) != len(set(task_ids)):
                raise SafeInputError("task_ids_invalid")
        try:
            return self.board_sync.flush(self.workflow, limit, task_ids=task_ids)
        except BoardSyncError:
            return {"considered": 0, "results": [], "state": "configuration_error"}

    def _board_binding_update(self, args: dict[str, Any], *, append: bool) -> dict[str, Any]:
        """Validate task identity against SQLite before changing the explicit allowlist."""
        actor = self._string(args["actor"], "actor", max_len=200)
        role = self._string(args["role"], "role", max_len=120)
        thread_id = self._string(args["thread_id"], "thread_id", max_len=128)
        raw_tasks = args.get("tasks")
        if not isinstance(raw_tasks, list) or not raw_tasks or len(raw_tasks) > 100:
            raise SafeInputError("tasks_invalid")
        tasks: list[dict[str, str]] = []
        for item in raw_tasks:
            if not isinstance(item, dict) or set(item) != {"task_id", "worker", "acceptor"}:
                raise SafeInputError("task_invalid_shape")
            checked = {
                key: self._string(item[key], key, max_len=256)
                for key in ("task_id", "worker", "acceptor")
            }
            tasks.append(checked)
        ids = [item["task_id"] for item in tasks]
        if len(ids) != len(set(ids)):
            raise SafeInputError("task_ids_duplicate")
        rows = self.workflow.list_board(task_ids=ids).get("tasks", [])
        by_id = {row.get("task_id"): row for row in rows if isinstance(row, dict)}
        if len(by_id) != len(ids):
            raise SafeInputError("task_not_found")
        for item in tasks:
            row = by_id[item["task_id"]]
            if row.get("worker") != item["worker"] or row.get("acceptor") != item["acceptor"]:
                raise SafeInputError("task_identity_mismatch")
        existing = self.board_sync.configured_bindings()
        existing_ids = {item["task_id"] for binding in existing for item in binding["tasks"]}
        if existing_ids.intersection(ids):
            raise SafeInputError("task_already_bound")
        try:
            if append:
                updated = board_sync_module.append_binding_tasks(
                    self.board_bindings_path, role, thread_id, tasks,
                    expected_worker=tasks[0]["worker"], expected_acceptor=tasks[0]["acceptor"])
            else:
                updated = board_sync_module.add_binding(
                    self.board_bindings_path, role, thread_id, tasks,
                    expected_worker=tasks[0]["worker"], expected_acceptor=tasks[0]["acceptor"])
        except BoardSyncError as exc:
            return {"state": "configuration_error", "reason": str(exc), "actor": actor}
        return {"state": "configured", "actor": actor, "role": role,
                "thread_id": thread_id, "task_ids": ids,
                "binding_count": len(updated)}

    def board_binding_add(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._board_binding_update(args, append=False)

    def board_binding_append(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._board_binding_update(args, append=True)

    def board_reconcile(self, args: dict[str, Any]) -> dict[str, Any]:
        receipt = args.get("receipt")
        if receipt is not None and not isinstance(receipt, (dict, str)):
            raise SafeInputError("receipt_invalid")
        return self.workflow.reconcile_board_publish(
            self._string(args["handoff_id"], "handoff_id"), self._string(args["owner"], "owner"),
            self._string(args["outcome"], "outcome"), receipt, self._string(args["evidence"], "evidence"))

    def board_mutation_sync(self, task_id: str) -> dict[str, Any]:
        try:
            results = self.board_sync.sync_after_change(self.workflow, task_id)
            return {"state": "idle" if not results else "processed", "results": results}
        except BoardSyncError as exc:
            # The workflow mutation has already committed; transport setup must not
            # turn it into an apparent business failure.
            return {"state": "configuration_error", "reason": str(exc)}
        except Exception:
            return {"state": "unavailable", "reason": "board_sync_failed_after_workflow_commit"}

    def dispatch_mutation_handoffs(self, task_id: str, actor: str) -> dict[str, Any]:
        try:
            return self.thread_dispatch.dispatch_after_change(self.workflow, task_id, actor)
        except DispatchError as exc:
            return {"state": "configuration_error", "reason": str(exc), "results": []}
        except Exception:
            return {"state": "unavailable", "reason": "dispatch_failed_after_workflow_commit", "results": []}

    def dispatch_flush(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.thread_dispatch.dispatch_pending(
                self.workflow, self._string(args["actor"], "actor"))
        except DispatchError as exc:
            return {"state": "configuration_error", "reason": str(exc), "results": []}
        except Exception:
            return {"state": "unavailable", "reason": "dispatch_unavailable", "results": []}

    def outbox_status(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = args.get("limit", 100)
        if type(limit) is not int or not 1 <= limit <= 500:
            raise SafeInputError("limit_invalid")
        try:
            scopes: dict[str, set[str]] = {}
            for binding in self.board_sync.configured_bindings():
                scopes.setdefault(binding["thread_id"], set()).update(t["task_id"] for t in binding["tasks"])
            for binding in self.thread_dispatch.bindings():
                scopes.setdefault(binding.get("recipient", binding["thread_id"]), set()).update(binding["task_ids"])
        except (BoardSyncError, DispatchError):
            scopes = {}
        handoffs = []
        for recipient, task_ids in sorted(scopes.items()):
            if task_ids:
                handoffs.extend(self.workflow.list_handoffs(state="all", recipient=recipient,
                    task_ids=sorted(task_ids), limit=limit))
        handoffs.sort(key=lambda row: (row.get("created_at", 0), row.get("handoff_id", "")))
        return {"handoffs": [{k: row.get(k) for k in ("handoff_id", "event_id", "task_id", "generation",
                    "scope_version", "recipient", "kind", "state", "created_at", "updated_at")}
                    for row in handoffs[-limit:]]}

    def _last_recovery(self, db: Any, task_id: str) -> dict[str, Any] | None:
        row = db.execute("""SELECT event_id,recovered_by,recovered_at,prior_status,recovery_mode,reason
                            FROM recovery_events WHERE task_id=? ORDER BY event_id DESC LIMIT 1""",
                         (task_id,)).fetchone()
        if row is None:
            return None
        return {"event_id": row["event_id"], "recovered_by": row["recovered_by"],
                "recovered_at": row["recovered_at"], "prior_status": row["prior_status"],
                "mode": row["recovery_mode"], "reason": row["reason"]}

    def status(self, args: dict[str, Any]) -> dict[str, Any]:
        task_id = self._string(args["task_id"], "task_id")
        rows = self.workflow.list_tasks("pending")
        for row in rows:
            if row["task_id"] == task_id:
                with closing(self.workflow._connect()) as db:
                    recovery = self._last_recovery(db, task_id)
                return {**row, "claim_token_exposed": False, "last_recovery": recovery}
        # Accepted packages are omitted from the core's pending view.
        with closing(self.workflow._connect()) as db:
            row = db.execute("SELECT task_id,status,scope_version,worker,acceptor,dependencies,lease_until FROM tasks WHERE task_id=?",
                             (task_id,)).fetchone()
        if row is None:
            raise SafeInputError("unknown_task_id")
        with closing(self.workflow._connect()) as db:
            recovery = self._last_recovery(db, task_id)
        return {"task_id": row["task_id"], "status": row["status"], "scope_version": row["scope_version"],
                "worker": row["worker"], "acceptor": row["acceptor"], "dependencies": json.loads(row["dependencies"]),
                "ready": False, "lease_expired": False, "claim_token_exposed": False, "last_recovery": recovery}

    def coordination_delta(self, args: dict[str, Any]) -> dict[str, Any]:
        roles = args["roles"]
        if (not isinstance(roles, list) or not 1 <= len(roles) <= 20
                or any(not isinstance(role, str) or not role.strip() or len(role) > 120 for role in roles)
                or len(set(roles)) != len(roles)):
            raise SafeInputError("roles_invalid")
        root_value = args.get("root", "var/thread-sync")
        root = self._contained(root_value, "delta_root")
        if not root.is_dir():
            raise SafeInputError("delta_root_invalid")
        return self.delta_helper.read_delta(root, roles)

    def intake_control(self, args: dict[str, Any]) -> dict[str, Any]:
        # The legacy feedback collector depends on a separate private service.
        return {"status": "unconfigured", "reason": "external_feedback_intake_not_in_export"}

    def heartbeat_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        """Read or update the user-controlled heartbeat policy."""
        module = _load_module('control_console_heartbeat_policy', Path(__file__).with_name('heartbeat_policy.py'))
        action = args.get('action', 'get')
        try:
            policy = module.load_policy(self.project_root)
            if action == 'get':
                return {"policy": policy.to_dict(), "path": str(module.policy_path(self.project_root))}
            if action != 'set':
                raise SafeInputError('heartbeat_policy_action_invalid')
            actor = self._string(args.get('actor'), 'actor', max_len=200)
            enabled = args.get('enabled') if 'enabled' in args else None
            interval = args.get('interval_seconds') if 'interval_seconds' in args else None
            return module.save_policy(self.project_root, enabled=enabled,
                                      interval_seconds=interval, actor=actor)
        except module.HeartbeatPolicyError as exc:
            raise SafeInputError(exc.args[0]) from None

    def heartbeat_tick(self, args: dict[str, Any]) -> dict[str, Any]:
        """Run one enabled heartbeat tick and fan out every eligible handoff."""
        module = _load_module('control_console_heartbeat_policy', Path(__file__).with_name('heartbeat_policy.py'))
        try:
            policy = module.load_policy(self.project_root)
            board = self.workflow.list_board(limit=500)
            tasks = board.get('tasks', []) if isinstance(board, dict) else []
            proposals = self.workflow.list_proposals("pending", 500)
            dispatch_configuration = None
            try:
                bindings = self.thread_dispatch.bindings()
                if not bindings:
                    dispatch_configuration = {
                        "state": "unconfigured",
                        "reason": "dispatch_allowlist_empty",
                    }
                    bound_task_ids = set()
                else:
                    bound_task_ids = {
                        task_id
                        for binding in bindings
                        for task_id in binding["task_ids"]
                    }
            except DispatchError as exc:
                dispatch_configuration = {
                    "state": "configuration_error",
                    "reason": str(exc),
                }
                bound_task_ids = set()
            eligible_unbound = _unbound_executable_task_ids(
                tasks, bound_task_ids, getattr(module, "EXECUTABLE_STATUSES", {"submitted"}),
                getattr(module, "_is_heartbeat_maintenance_task", None)
            )
            decision = module.choose_tick_action(
                policy, tasks if isinstance(tasks, list) else [],
                available_task_ids=bound_task_ids,
            )
            if eligible_unbound and decision.get("action") == "board_tasks":
                decision = {
                    **decision,
                    "unbound_task_ids": eligible_unbound[:100],
                    "unbound_count": len(eligible_unbound),
                }
            elif policy.enabled and eligible_unbound:
                decision = {
                    "action": "binding_review",
                    "reason": "eligible_tasks_unbound",
                    "task_ids": eligible_unbound[:100],
                    "count": len(eligible_unbound),
                }
            elif decision.get("action") == "optimization_review" and proposals:
                decision = {"action": "proposal_review", "reason": "role_proposals_waiting_for_owner",
                            "proposal_ids": [item["proposal_id"] for item in proposals],
                            "count": len(proposals)}
            dispatch = {"state": "not_run", "results": []}
            if policy.enabled and dispatch_configuration is not None:
                dispatch = {**dispatch_configuration, "results": []}
            elif policy.enabled and decision.get("action") == "board_tasks":
                try:
                    dispatch = self.thread_dispatch.dispatch_pending(self.workflow, "heartbeat")
                except DispatchError as exc:
                    dispatch = {"state": "configuration_error", "reason": str(exc), "results": []}
                except Exception:
                    dispatch = {"state": "unavailable", "reason": "heartbeat_dispatch_unavailable", "results": []}
            return {"policy": policy.to_dict(), "decision": decision,
                    "dispatch": dispatch,
                    "task_count": len(tasks) if isinstance(tasks, list) else 0,
                    "proposal_count": len(proposals),
                    "executed": bool(dispatch.get("results"))}
        except module.HeartbeatPolicyError as exc:
            raise SafeInputError(exc.args[0]) from None

    def execution_control(self, args: dict[str, Any]) -> dict[str, Any]:
        module = _load_module('control_console_execution_control', Path(__file__).with_name('execution_control.py'))
        try:
            control = module.ExecutionControl(self.project_root, self.state_path)
            action = args.get('action', 'status')
            if action == 'status': return control.status()
            actor = self._string(args.get('actor'), 'actor', max_len=200)
            if action == 'start': return control.start(actor)
            if action == 'stop': return control.request_stop(actor)
            raise SafeInputError('execution_action_invalid')
        except module.ExecutionControlError as exc:
            raise SafeInputError(exc.code) from None


TOOL_DEFS = [
    {"name":"workflow_execution_control", "description":"当前授权指针范围内的确定性执行服务status/start/stop；不接受任意命令或config路径。start只表示进程创建，空闲不调模型，stop不清标记、不恢复暂停业务。",
     "inputSchema":{"type":"object","properties":{"action":{"type":"string","enum":["status","start","stop"],"default":"status"},"actor":{"type":"string","minLength":1}},"additionalProperties":False}},
    {"name": "intake_control", "description": "查询可选反馈采集入口；独立采集器未随包提供时返回unconfigured。",
     "inputSchema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["status", "start", "stop"]}, "resume_stopped": {"type": "boolean", "default": False}}, "additionalProperties": False}},
    {"name": "heartbeat_policy", "description": "读取或修改用户控制的自主推进心跳设置；默认关闭。set只修改启用开关和唤醒间隔，不启动后台进程。",
     "inputSchema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["get", "set"], "default": "get"}, "enabled": {"type": "boolean"}, "interval_seconds": {"type": "integer", "minimum": 60, "maximum": 86400}, "actor": {"type": "string", "minLength": 1}}, "additionalProperties": False}},
    {"name": "heartbeat_tick", "description": "按当前策略读取完整任务看板；有可执行任务时向全部已绑定岗位派送，空看板才返回optimization_review。",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "workflow_board_binding_add", "description": "在现有看板投影外显式添加一个经过任务身份核对的岗位绑定；只改绑定白名单，不改任务状态。",
     "inputSchema": {"type": "object", "properties": {"actor": {"type": "string", "minLength": 1}, "role": {"type": "string", "minLength": 1}, "thread_id": {"type": "string", "minLength": 1}, "tasks": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "worker": {"type": "string", "minLength": 1}, "acceptor": {"type": "string", "minLength": 1}}, "required": ["task_id", "worker", "acceptor"], "additionalProperties": False}}}, "required": ["actor", "role", "thread_id", "tasks"], "additionalProperties": False}},
    {"name": "workflow_board_binding_append", "description": "向已有岗位绑定追加经过任务身份核对的任务；不创建缺失岗位、不改任务状态。",
     "inputSchema": {"type": "object", "properties": {"actor": {"type": "string", "minLength": 1}, "role": {"type": "string", "minLength": 1}, "thread_id": {"type": "string", "minLength": 1}, "tasks": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "worker": {"type": "string", "minLength": 1}, "acceptor": {"type": "string", "minLength": 1}}, "required": ["task_id", "worker", "acceptor"], "additionalProperties": False}}}, "required": ["actor", "role", "thread_id", "tasks"], "additionalProperties": False}},
    {"name": "workflow_submit", "description": "提交一个位于项目授权根内的工作包元数据。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"contract": {"type": "object", "properties": {
         "task_id": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1},
         "worker": {"type": "string", "minLength": 1}, "acceptor": {"type": "string", "minLength": 1},
         "dependencies": {"type": "array", "items": {"type": "string"}}, "artifact_root": {"type": "string", "minLength": 1},
         "package_ref": {"type": "string", "minLength": 1}}, "required": ["task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref"], "additionalProperties": False}},
         "required": ["contract"], "additionalProperties": False}},
    {"name": "workflow_submit_package", "description": "提交结构化工作契约；acceptor须显式确认。运行时校验字段形状，不解析自然语言语义。Actor不是认证。",
     "inputSchema": {"type": "object", "properties": {"actor": {"type": "string", "minLength": 1}, "contract": {"type": "object", "properties": {
         "task_id": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1},
         "worker": {"type": "string", "minLength": 1}, "acceptor": {"type": "string", "minLength": 1},
         "dependencies": {"type": "array", "items": {"type": "string"}}, "artifact_root": {"type": "string", "minLength": 1},
         "package_ref": {"type": "string", "minLength": 1}, "package_spec": {"type": "object", "properties": {
             "goal": {"type": "string", "minLength": 1}, "inputs": {"type": "array", "items": {"type": "string", "minLength": 1}},
             "acceptance": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
             "write_bounds": {"type": "array", "items": {"type": "string", "minLength": 1}}, "next_action": {"type": "string", "minLength": 1}},
             "required": ["goal", "inputs", "acceptance", "write_bounds", "next_action"], "additionalProperties": False}},
         "required": ["task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref", "package_spec"], "additionalProperties": False}},
         "required": ["actor", "contract"], "additionalProperties": False}},
     {"name": "workflow_propose_package", "description": "岗位提交功能需求、Bug、优化或跟进提案。提案不会直接派送，必须由contract中的acceptor显式promote后才进入正式submitted。",
      "inputSchema": {"type": "object", "properties": {
          "proposer": {"type": "string", "minLength": 1}, "proposal_id": {"type": "string", "minLength": 1},
          "proposal_type": {"type": "string", "enum": ["feature", "bug", "optimization", "followup"]},
          "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
          "contract": {"type": "object", "properties": {
              "task_id": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1},
              "worker": {"type": "string", "minLength": 1}, "acceptor": {"type": "string", "minLength": 1},
              "dependencies": {"type": "array", "items": {"type": "string"}}, "artifact_root": {"type": "string", "minLength": 1},
              "package_ref": {"type": "string", "minLength": 1}, "package_spec": {"type": "object", "properties": {
                  "goal": {"type": "string", "minLength": 1}, "inputs": {"type": "array", "items": {"type": "string", "minLength": 1}},
                  "acceptance": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                  "write_bounds": {"type": "array", "items": {"type": "string", "minLength": 1}}, "next_action": {"type": "string", "minLength": 1}},
                  "required": ["goal", "inputs", "acceptance", "write_bounds", "next_action"], "additionalProperties": False}},
              "required": ["task_id", "scope_version", "worker", "acceptor", "dependencies", "artifact_root", "package_ref", "package_spec"],
              "additionalProperties": False}},
          "required": ["proposer", "contract"], "additionalProperties": False}},
     {"name": "workflow_promote_proposal", "description": "由提案指定的acceptor确认并转为正式submitted任务，然后才可被心跳派送。",
      "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}},
          "required": ["proposal_id", "actor"], "additionalProperties": False}},
     {"name": "workflow_reject_proposal", "description": "由提案指定的acceptor拒绝提案并保留原因。",
      "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "reason": {"type": "string", "minLength": 1}},
          "required": ["proposal_id", "actor", "reason"], "additionalProperties": False}},
     {"name": "workflow_list_proposals", "description": "读取岗位提交的待主责确认提案，不领取、不派送、不修改状态。",
      "inputSchema": {"type": "object", "properties": {"status": {"type": "string", "enum": ["pending", "proposed", "promoted", "rejected", "all"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "additionalProperties": False}},
    {"name": "workflow_claim", "description": "由指定worker原子领取精确task_id；返回的claim_token须保密。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "lease_seconds": {"type": "integer", "minimum": 1, "maximum": 86400}}, "required": ["task_id", "actor"], "additionalProperties": False}},
    {"name": "workflow_set_execution_authorization", "description": "仅指定acceptor可显式暂停或恢复当前scope/generation；暂停阻止新领取/开始，保留在途结果。Actor为本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "decision": {"type": "string", "enum": ["pause", "resume"]}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "reason": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "decision", "scope_version", "package_generation", "reason"], "additionalProperties": False}},
    {"name": "workflow_execution_authorization", "description": "只读检查当前显式授权、scope/generation、worker与token对精确操作是否仍有效；不返回token。传db事务的同进程调用可用于受控写入前的原子检查。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "actor": {"type": "string", "minLength": 1}, "claim_token": {"type": "string", "minLength": 1}, "operation": {"type": "string", "enum": ["claim", "start", "write", "checkpoint", "report", "block"]}}, "required": ["task_id", "scope_version", "package_generation", "actor"], "additionalProperties": False}},
    {"name": "workflow_set_entry_requirements", "description": "由具名acceptor在当前代首次受控写入/报告前一次声明结构化原入口证据要求；要求按task/scope/generation绑定且不可改写。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "requirements": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "object", "properties": {"evidence_type": {"type": "string", "minLength": 1, "maxLength": 120}, "artifact_path": {"type": "string", "minLength": 1}}, "required": ["evidence_type", "artifact_path"], "additionalProperties": False}}}, "required": ["task_id", "actor", "scope_version", "package_generation", "requirements"], "additionalProperties": False}},
    {"name": "workflow_write_artifact", "description": "在同一SQLite写事务中核验当前scope/generation、claim与pause状态并创建package write_bounds内的新文件；不覆盖。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "claim_token": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "artifact_path": {"type": "string", "minLength": 1}, "content": {"type": "string", "maxLength": 1048576}}, "required": ["task_id", "actor", "claim_token", "scope_version", "package_generation", "artifact_path", "content"], "additionalProperties": False}},
    {"name": "workflow_original_entry_readback", "description": "具名acceptor在真实原入口读取当前result内的匹配artifact并登记本代路径/SHA证据；不能读回未提交或任意文件。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "evidence_type": {"type": "string", "minLength": 1, "maxLength": 120}, "artifact_path": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "scope_version", "package_generation", "evidence_type", "artifact_path"], "additionalProperties": False}},
    {"name": "workflow_checkpoint", "description": "worker为当前started包登记有界动作/证据/下一缺口和artifact_root内已存在文件引用；不接受文件内容。暂停时仅保全在途成果。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "actor": {"type": "string", "minLength": 1}, "claim_token": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}, "action": {"type": "string", "minLength": 1}, "evidence": {"type": "string", "minLength": 1}, "next_action": {"type": "string", "minLength": 1}, "artifacts": {"type": "array", "maxItems": 20, "items": {"type": "object", "properties": {"path": {"type": "string", "minLength": 1}}, "required": ["path"], "additionalProperties": False}}}, "required": ["task_id", "actor", "claim_token", "scope_version", "package_generation", "action", "evidence", "next_action", "artifacts"], "additionalProperties": False}},
    {"name": "workflow_execution_checkpoint", "description": "只读返回同scope/generation最近最多5个进展/断点引用，单次最多20个artifact引用，不读文件正文。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}, "scope_version": {"type": "string", "minLength": 1}, "package_generation": {"type": "integer", "minimum": 1}}, "required": ["task_id", "scope_version", "package_generation"], "additionalProperties": False}},
    {"name": "workflow_start", "description": "由指定worker开始已领取的精确工作包。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "claim_token": {"type": "string"}}, "required": ["task_id", "actor", "claim_token"], "additionalProperties": False}},
    {"name": "workflow_report", "description": "由指定worker为精确工作包提交结果；结果本身不构成验收。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "claim_token": {"type": "string"}, "result": {"type": "object"}}, "required": ["task_id", "actor", "claim_token", "result"], "additionalProperties": False}},
    {"name": "workflow_accept", "description": "仅工作包指定acceptor可记录验收决定。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "decision": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "decision"], "additionalProperties": False}},
    {"name": "workflow_reject_result", "description": "指定acceptor拒绝已提交result并提供理由、证据和接回动作；保留原result，不接受token或执行者身份。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "reason": {"type": "string", "minLength": 1}, "evidence": {"type": "string", "minLength": 1}, "next_action": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "reason", "evidence", "next_action"], "additionalProperties": False}},
    {"name": "workflow_recover", "description": "仅指定acceptor在确认无worker在途执行后恢复过期包；未过期claimed/running包必须显式设置revoke_active并提供reason。不会自动恢复。Actor是本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "confirm_no_inflight": {"type": "boolean"}, "revoke_active": {"type": "boolean"}, "reason": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "confirm_no_inflight"], "additionalProperties": False}},
    {"name": "workflow_progress", "description": "worker仅在running包上记录实际动作、证据引用和下一步。claim_token保密。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "claim_token": {"type": "string"}, "action": {"type": "string", "minLength": 1}, "evidence": {"type": "string", "minLength": 1}, "next_action": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "claim_token", "action", "evidence", "next_action"], "additionalProperties": False}},
    {"name": "workflow_block", "description": "worker提交running包的具体阻塞与证据，交回指定acceptor分析；不自动修改契约。claim_token保密。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "claim_token": {"type": "string"}, "blocker": {"type": "string", "minLength": 1}, "evidence": {"type": "string", "minLength": 1}, "last_valid_action": {"type": "string", "minLength": 1}, "next_action": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "claim_token", "blocker", "evidence", "last_valid_action", "next_action"], "additionalProperties": False}},
    {"name": "workflow_analyze_blocked", "description": "指定acceptor记录blocked判断与下一步；分析本身不解除阻塞。Actor为本地断言，不是认证。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "analysis": {"type": "string", "minLength": 1}, "evidence": {"type": "string", "minLength": 1}, "disposition": {"type": "string", "minLength": 1}, "next_action": {"type": "string", "minLength": 1}}, "required": ["task_id", "actor", "analysis", "evidence", "disposition", "next_action"], "additionalProperties": False}},
    {"name": "workflow_revise", "description": "指定acceptor在分析当前generation后修订原task_id的scope_version与结构化package_spec；其他包字段保持不变。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "actor": {"type": "string"}, "new_scope_version": {"type": "string", "minLength": 1}, "package_spec": {"type": "object", "properties": {
         "goal": {"type": "string", "minLength": 1}, "inputs": {"type": "array", "items": {"type": "string", "minLength": 1}},
         "acceptance": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
         "write_bounds": {"type": "array", "items": {"type": "string", "minLength": 1}}, "next_action": {"type": "string", "minLength": 1}},
         "required": ["goal", "inputs", "acceptance", "write_bounds", "next_action"], "additionalProperties": False}},
         "required": ["task_id", "actor", "new_scope_version", "package_spec"], "additionalProperties": False}},
    {"name": "workflow_board_status", "description": "只读查看显式看板白名单、未绑定配置及board handoff状态；不返回payload或claim token。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "additionalProperties": False}},
    {"name": "workflow_board_overview", "description": "按指定任务跨岗位只读核对状态、版本和代次，标记混合验收组。differences 区分最新报告未覆盖、字段不一致和格式问题。仅核对显式绑定，不返回正文或身份，不绑定、不派发、不签收。",
     "inputSchema": {"type": "object", "properties": {"task_ids": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True, "items": {"type": "string", "minLength": 1, "maxLength": 300}}}, "required": ["task_ids"], "additionalProperties": False}},
    {"name": "workflow_board_readback", "description": "只读GET固定本机共享看板API；仅返回当前配置角色/线程绑定和task子集，不返回其他角色卡，也不改任务状态。",
     "inputSchema": {"type": "object", "properties": {"task_ids": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True, "items": {"type": "string", "minLength": 1, "maxLength": 300}}}, "additionalProperties": False}},
    {"name": "workflow_board_flush", "description": "显式派送同库pending board handoff；可用task_ids精确限定一个完整配置白名单；unknown/sending/submitted/failed不会自动重发。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100},
         "task_ids": {"type": "array", "minItems": 1, "maxItems": 100, "uniqueItems": True,
                      "items": {"type": "string", "minLength": 1, "maxLength": 300}}}, "additionalProperties": False}},
    {"name": "workflow_board_reconcile", "description": "仅绑定任务的acceptor可用证据归并中断的sending board handoff为submitted或unknown；不重发。",
     "inputSchema": {"type": "object", "properties": {"handoff_id": {"type": "string", "minLength": 1}, "owner": {"type": "string", "minLength": 1}, "outcome": {"type": "string", "enum": ["submitted", "unknown"]}, "receipt": {"type": ["object", "string", "null"]}, "evidence": {"type": "string", "minLength": 1}}, "required": ["handoff_id", "owner", "outcome", "evidence"], "additionalProperties": False}},
    {"name": "workflow_dispatch_flush", "description": "显式派送一条精确白名单内当前ready/blocked/result handoff到原线程；queued不是实际执行证据，unknown不重发。Actor为本地断言。",
     "inputSchema": {"type": "object", "properties": {"actor": {"type": "string", "minLength": 1}}, "required": ["actor"], "additionalProperties": False}},
    {"name": "workflow_board_list", "description": "读取结构化任务当前投影，不返回claim token。",
     "inputSchema": {"type": "object", "properties": {"task_ids": {"type": "array", "items": {"type": "string", "minLength": 1}}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "additionalProperties": False}},
    {"name": "workflow_outbox_status", "description": "只读查看精确绑定目标的handoff状态；不暴露token、handoff正文或回执载荷。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "additionalProperties": False}},
    {"name": "workflow_status", "description": "读取精确工作包状态，不返回claim_token。",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "minLength": 1}}, "required": ["task_id"], "additionalProperties": False}},
    {"name": "coordination_delta", "description": "直接读取现有线程投影delta helper；只读，不标记已读、不轮询或唤醒。",
     "inputSchema": {"type": "object", "properties": {"roles": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "string", "minLength": 1}}, "root": {"type": "string"}}, "required": ["roles"], "additionalProperties": False}},
]


HANDLERS: dict[str, tuple[Callable[[dict[str, Any]], dict[str, Any]], set[str], set[str]]] = {
    "workflow_execution_control": (ControlConsole.execution_control, {"action", "actor"}, set()),
    "intake_control": (ControlConsole.intake_control, {"action", "resume_stopped"}, set()),
    "heartbeat_policy": (ControlConsole.heartbeat_policy, {"action", "enabled", "interval_seconds", "actor"}, set()),
    "heartbeat_tick": (ControlConsole.heartbeat_tick, set(), set()),
    "workflow_submit": (ControlConsole.submit, {"contract"}, {"contract"}),
    "workflow_submit_package": (ControlConsole.submit_package, {"actor", "contract"}, {"actor", "contract"}),
    "workflow_propose_package": (ControlConsole.propose_package,
        {"proposer", "proposal_id", "proposal_type", "priority", "contract"}, {"proposer", "contract"}),
    "workflow_promote_proposal": (ControlConsole.promote_proposal,
        {"proposal_id", "actor"}, {"proposal_id", "actor"}),
    "workflow_reject_proposal": (ControlConsole.reject_proposal,
        {"proposal_id", "actor", "reason"}, {"proposal_id", "actor", "reason"}),
    "workflow_list_proposals": (ControlConsole.list_proposals,
        {"status", "limit"}, set()),
    "workflow_claim": (ControlConsole.claim, {"task_id", "actor", "lease_seconds"}, {"task_id", "actor"}),
    "workflow_set_execution_authorization": (ControlConsole.set_execution_authorization,
        {"task_id", "actor", "decision", "scope_version", "package_generation", "reason"},
        {"task_id", "actor", "decision", "scope_version", "package_generation", "reason"}),
    "workflow_execution_authorization": (ControlConsole.execution_authorization,
        {"task_id", "scope_version", "package_generation", "actor", "claim_token", "operation"},
        {"task_id", "scope_version", "package_generation", "actor"}),
    "workflow_set_entry_requirements": (ControlConsole.set_entry_requirements,
        {"task_id", "actor", "scope_version", "package_generation", "requirements"},
        {"task_id", "actor", "scope_version", "package_generation", "requirements"}),
    "workflow_write_artifact": (ControlConsole.write_artifact,
        {"task_id", "actor", "claim_token", "scope_version", "package_generation", "artifact_path", "content"},
        {"task_id", "actor", "claim_token", "scope_version", "package_generation", "artifact_path", "content"}),
    "workflow_original_entry_readback": (ControlConsole.original_entry_readback,
        {"task_id", "actor", "scope_version", "package_generation", "evidence_type", "artifact_path"},
        {"task_id", "actor", "scope_version", "package_generation", "evidence_type", "artifact_path"}),
    "workflow_checkpoint": (ControlConsole.checkpoint,
        {"task_id", "actor", "claim_token", "scope_version", "package_generation", "action", "evidence", "next_action", "artifacts"},
        {"task_id", "actor", "claim_token", "scope_version", "package_generation", "action", "evidence", "next_action", "artifacts"}),
    "workflow_execution_checkpoint": (ControlConsole.execution_checkpoint,
        {"task_id", "scope_version", "package_generation"},
        {"task_id", "scope_version", "package_generation"}),
    "workflow_start": (ControlConsole.start, {"task_id", "actor", "claim_token"}, {"task_id", "actor", "claim_token"}),
    "workflow_report": (ControlConsole.report, {"task_id", "actor", "claim_token", "result"}, {"task_id", "actor", "claim_token", "result"}),
    "workflow_accept": (ControlConsole.accept, {"task_id", "actor", "decision"}, {"task_id", "actor", "decision"}),
    "workflow_reject_result": (ControlConsole.reject_result, {"task_id", "actor", "reason", "evidence", "next_action"}, {"task_id", "actor", "reason", "evidence", "next_action"}),
    "workflow_recover": (ControlConsole.recover, {"task_id", "actor", "confirm_no_inflight", "revoke_active", "reason"}, {"task_id", "actor", "confirm_no_inflight"}),
    "workflow_progress": (ControlConsole.progress, {"task_id", "actor", "claim_token", "action", "evidence", "next_action"}, {"task_id", "actor", "claim_token", "action", "evidence", "next_action"}),
    "workflow_block": (ControlConsole.block, {"task_id", "actor", "claim_token", "blocker", "evidence", "last_valid_action", "next_action"}, {"task_id", "actor", "claim_token", "blocker", "evidence", "last_valid_action", "next_action"}),
    "workflow_analyze_blocked": (ControlConsole.analyze_blocked, {"task_id", "actor", "analysis", "evidence", "disposition", "next_action"}, {"task_id", "actor", "analysis", "evidence", "disposition", "next_action"}),
    "workflow_revise": (ControlConsole.revise, {"task_id", "actor", "new_scope_version", "package_spec"}, {"task_id", "actor", "new_scope_version", "package_spec"}),
    "workflow_board_status": (ControlConsole.board_status, {"limit"}, set()),
    "workflow_board_overview": (ControlConsole.board_overview, {"task_ids"}, {"task_ids"}),
    "workflow_board_readback": (ControlConsole.board_readback_result, {"task_ids"}, set()),
    "workflow_board_flush": (ControlConsole.board_flush, {"limit", "task_ids"}, set()),
    "workflow_board_binding_add": (ControlConsole.board_binding_add, {"actor", "role", "thread_id", "tasks"}, {"actor", "role", "thread_id", "tasks"}),
    "workflow_board_binding_append": (ControlConsole.board_binding_append, {"actor", "role", "thread_id", "tasks"}, {"actor", "role", "thread_id", "tasks"}),
    "workflow_board_reconcile": (ControlConsole.board_reconcile, {"handoff_id", "owner", "outcome", "receipt", "evidence"}, {"handoff_id", "owner", "outcome", "evidence"}),
    "workflow_dispatch_flush": (ControlConsole.dispatch_flush, {"actor"}, {"actor"}),
    "workflow_board_list": (lambda self, args: self.workflow.list_board(task_ids=args.get("task_ids"), limit=args.get("limit", 100)), {"task_ids", "limit"}, set()),
    "workflow_outbox_status": (ControlConsole.outbox_status, {"limit"}, set()),
    "workflow_status": (ControlConsole.status, {"task_id"}, {"task_id"}),
    "coordination_delta": (ControlConsole.coordination_delta, {"roles", "root"}, {"roles"}),
}


def _tool_error(message: str) -> dict[str, Any]:
    payload = json.dumps({"error": message}, ensure_ascii=False, separators=(",", ":"))
    return {"content": [{"type": "text", "text": payload}], "isError": True}


class DesktopQueries:
    """No workflow writer, dispatcher, execution controller or board publisher is constructed."""
    filters = {"q","status","worker","project","limit","offset"}
    tools = [
        {"name":"workflow_status","description":"读取指定任务的状态、范围和历史。仅限本机查询。",
         "annotations":{"readOnlyHint":True},
         "inputSchema":{"type":"object","additionalProperties":False,"required":["task_id"],
                        "properties":{"task_id":{"type":"string","minLength":1,"maxLength":160},
                                      "before":{"type":"integer","minimum":0,"maximum":2**53-1}}}},
        {"name":"workflow_list","description":"按项目、状态、负责人或关键词分页查询本机任务。",
         "annotations":{"readOnlyHint":True},
         "inputSchema":{"type":"object","additionalProperties":False,"properties":{
             **{key:{"type":"string","maxLength":160} for key in ("q","status","worker","project")},
             "limit":{"type":"integer","minimum":1,"maximum":100},
             "offset":{"type":"integer","minimum":0,"maximum":10000000}}}},
    ]

    def __init__(self, root, state):
        self.root=Path(__file__).resolve().parents[2]
        self.state=self.root/"var/workflow.sqlite3"
        if root!=self.root or state!=self.state:
            raise SafeInputError("desktop_configuration_mismatch")
        self.check_state()
        sys.path.insert(0,str(self.root/"web-board"))
        import console_host
        if console_host.HOME!=self.root:
            raise SafeInputError("desktop_configuration_mismatch")
        self.snapshot=console_host.public_snapshot

    def check_state(self):
        if self.state.resolve()!=self.state or not self.state.is_file() or self.state.stat().st_nlink!=1:
            raise SafeInputError("desktop_database_unavailable")

    def call(self,params):
        name=params.get("name")
        args=params.get("arguments",{})
        if name not in ("workflow_status","workflow_list"):
            return _tool_error("desktop_read_only")
        allowed=self.filters if name=="workflow_list" else {"task_id","before"}
        if not isinstance(args,dict) or set(args)-allowed:
            return _tool_error("arguments_invalid_shape")
        for key,value in args.items():
            if key in ("limit","offset","before"):
                if type(value)!=int or not 0<=value<=2**53-1:
                    return _tool_error("arguments_invalid_shape")
            elif not isinstance(value,str) or len(value)>160:
                return _tool_error("arguments_invalid_shape")
        if name=="workflow_status" and not args.get("task_id","").strip():
            return _tool_error("arguments_invalid_shape")
        try:
            self.check_state()
            data=self.snapshot(**args)
            if name=="workflow_status":
                data=data["detail"]
                if data is None:
                    return _tool_error("task_not_found")
            else:
                data={k:data[k] for k in ("tasks","total","matched","offset","limit","has_more","project_issue")}
            return {"content":[{"type":"text","text":json.dumps(data,ensure_ascii=False)}],"structuredContent":data}
        except Exception:
            return _tool_error("desktop_query_unavailable")


def _dispatch(console: ControlConsole, request: Any) -> dict[str, Any] | None:
    invalid_request = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if not isinstance(request, dict):
        return invalid_request
    has_id = "id" in request
    method = request.get("method")
    # JSON-RPC notifications never invoke handlers. Only explicitly recognized
    # MCP notification methods are accepted without an id.
    if not has_id:
        if method in {"notifications/initialized", "notifications/cancelled", "notifications/progress"}:
            return None
        return invalid_request
    request_id = request.get("id")
    # JSON booleans are Python ints, so use exact type checks. Null, arrays,
    # objects, booleans, and non-integral numbers are invalid ids.
    if type(request_id) not in (str, int):
        return invalid_request
    if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
        return invalid_request
    if method in {"notifications/initialized", "notifications/cancelled", "notifications/progress"}:
        return invalid_request
    params = request.get("params", {})
    if not isinstance(params, dict):
        response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}
        return response if has_id else None
    if method == "notifications/initialized":
        return None
    if method == "ping":
        response = {"jsonrpc": "2.0", "id": request_id, "result": {}}
    elif method == "initialize":
        response = {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "codexteam-control-console", "version": "1.0.0"},
            "instructions": "本机stdio适配器；actor为调用者断言而非认证；工作状态复用原SQLite。执行控制只启动当前显式授权指针绑定的独占消费者，idle不调用模型；无任意shell或业务恢复。"}}
        if isinstance(console,DesktopQueries):
            response["result"]["instructions"]="桌面只读查询。任务变更和报告导入请使用本机管理窗口。"
            response["result"]["serverInfo"]={"name":"nai-desktop-queries","version":"1.0.0"}
    elif method == "tools/list":
        response = {"jsonrpc": "2.0", "id": request_id, "result": {"tools": console.tools if isinstance(console,DesktopQueries) else TOOL_DEFS}}
    elif method == "tools/call" and isinstance(console,DesktopQueries):
        response={"jsonrpc":"2.0","id":request_id,"result":console.call(params)}
    elif method == "tools/call":
        name = params.get("name")
        entry = HANDLERS.get(name) if isinstance(name, str) else None
        if entry is None:
            tool_result = _tool_error("unknown_tool")
        else:
            handler, allowed, required = entry
            arguments = params.get("arguments", {})
            try:
                if not isinstance(arguments, dict) or set(arguments) - allowed or required - set(arguments):
                    raise SafeInputError("arguments_invalid_shape")
                # A caller-supplied string cannot establish a Windows desktop identity.
                if str(arguments.get("actor","")).strip().lower().startswith("win:"):
                    raise SafeInputError("desktop_identity_requires_local_confirmation")
                value = handler(console, arguments)
                if name in {"workflow_submit", "workflow_submit_package", "workflow_claim", "workflow_start",
                            "workflow_report", "workflow_accept", "workflow_reject_result", "workflow_recover", "workflow_progress",
                            "workflow_block", "workflow_analyze_blocked", "workflow_revise",
                            "workflow_set_execution_authorization", "workflow_checkpoint",
                            "workflow_set_entry_requirements", "workflow_write_artifact",
                            "workflow_original_entry_readback"}:
                    task_id = arguments.get("task_id")
                    if name in {"workflow_submit", "workflow_submit_package"}:
                        task_id = (arguments.get("contract") or {}).get("task_id")
                    if isinstance(task_id, str) and isinstance(value, dict):
                        value = {**value, "board_sync": console.board_mutation_sync(task_id)}
                        actor = arguments.get("actor")
                        if isinstance(actor, str) and actor.strip():
                            value["dispatch"] = console.dispatch_mutation_handoffs(task_id, actor)
                tool_result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, separators=(",", ":"))}], "structuredContent": value}
            except SafeInputError as exc:
                tool_result = _tool_error(str(exc))
            except console.workflow_runtime.WorkflowError as exc:
                # Core messages are stable operation errors but may contain paths or row values.
                reason = "workflow_rejected" if exc.exit_code in (2, 3) else "workflow_storage_error"
                tool_result = _tool_error(reason)
            except (OSError, ValueError, TypeError, KeyError):
                tool_result = _tool_error("operation_invalid_or_unavailable")
            except Exception:
                tool_result = _tool_error("internal_error")
        response = {"jsonrpc": "2.0", "id": request_id, "result": tool_result}
    else:
        response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
    return response if has_id else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--desktop-read-only",action="store_true")
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--state", required=True, help="explicit local SQLite state file")
    parser.add_argument("--board-bindings", default="var/config/board-bindings.json")
    parser.add_argument("--board-roles", default="var/board/roles.json")
    parser.add_argument("--board-cli", default="web-board/submit_progress.py")
    parser.add_argument("--dispatch-bindings", default="var/config/dispatch-bindings.json")
    parser.add_argument("--thread-db", type=Path)
    parser.add_argument("--codex", type=Path)
    args = parser.parse_args(argv)
    try:
        project_root = Path(args.project_root).expanduser().resolve(strict=True)
        state_path = Path(args.state).expanduser()
        if not state_path.is_absolute():
            state_path = project_root / state_path
        installed=(Path(__file__).resolve().parents[2]/"nai-release.json").exists()
        if args.desktop_read_only or installed:
            console=DesktopQueries(project_root,state_path)
        else:
            console = ControlConsole(project_root, state_path, Path(args.board_bindings),
                Path(args.board_roles), Path(args.board_cli), Path(args.dispatch_bindings),
                args.thread_db, args.codex)
    except (OSError, SafeInputError, RuntimeError):
        print(json.dumps({"error": "startup_configuration_invalid"}), file=sys.stderr, flush=True)
        return 2

    for raw in sys.stdin.buffer:
        if len(raw) > MAX_LINE_BYTES:
            try:
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
            except (BrokenPipeError, OSError):
                return 0
            continue
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = _dispatch(console, request)
        if response is not None:
            try:
                # JSON-RPC stdio is UTF-8 even when this Windows host uses a legacy
                # encoding for the text wrapper.
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
            except (BrokenPipeError, OSError):
                return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
