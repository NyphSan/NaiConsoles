"""Role-scoped dynamic-tool bridge for one exact Workflow handoff.

The native app-server transport is injected (or lazily loaded from
``workflow_native_entry``). This module owns the narrow mapping between a
current handoff and Workflow API calls; it does not create tasks or state.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from typing import Any, Callable, Mapping, Sequence

from workflow_context_packet import (ContextPacketError, context_packet_summary,
                                     load_context_packet, read_source_page)


class WorkflowAgentExecutorError(ValueError):
    """A handoff, binding, artifact, or callback violates the bridge contract."""


_OWNER_MODEL = ("gpt-6.1-sol", "high")
_WORKER_MODEL = ("gpt-6-luna", "high")
_MAX_ARTIFACT_BYTES = 1024 * 1024
_MAX_WRITE_BYTES = 256 * 1024
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _native_runner() -> Callable[..., Mapping[str, Any]]:
    path = Path(__file__).with_name("workflow_native_entry.py")
    spec = importlib.util.spec_from_file_location("workflow_native_entry_for_agent_executor", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("workflow_native_entry_unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.run_owned_turn


def _schema(properties: Mapping[str, Any] | None = None, required: Sequence[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": dict(properties or {}),
            "required": list(required), "additionalProperties": False}


def _tool(name: str, description: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": description, "inputSchema": dict(schema)}


_TEXT = {"type": "string", "minLength": 1, "maxLength": 4000}
_WORKER_TOOLS = [
    _tool("context", "Read only this exact package scope and its recorded constraints.", _schema()),
    _tool("claim", "Claim this exact ready package; the private token stays inside the bridge.", _schema()),
    _tool("start", "Start the claimed package.", _schema()),
    _tool("progress", "Record one concrete action, evidence, and next action.",
          _schema({"action": _TEXT, "evidence": _TEXT, "next_action": _TEXT},
                  ("action", "evidence", "next_action"))),
    _tool("artifact_write", "Create one new allowlisted UTF-8 artifact under the task artifact root.",
          _schema({"path": {"type": "string", "minLength": 1, "maxLength": 512},
                   "content": {"type": "string", "maxLength": _MAX_WRITE_BYTES}},
                  ("path", "content"))),
    _tool("report", "Report the result for the bound package; artifact paths are checked against this task.",
          _schema({"summary": _TEXT,
                   "artifacts": {"type": "array", "maxItems": 32,
                                 "items": _schema({"path": {"type": "string", "minLength": 1,
                                                           "maxLength": 512}}, ("path",))}},
                  ("summary", "artifacts"))),
    _tool("block", "Report a specific blocker with evidence and a concrete next action.",
          _schema({"blocker": _TEXT, "evidence": _TEXT,
                   "last_valid_action": {"type": ["string", "null"], "maxLength": 4000},
                   "next_action": _TEXT},
                  ("blocker", "evidence", "last_valid_action", "next_action"))),
]

_OWNER_TOOLS = [
    _tool("context", "Read the exact package criteria and recorded result metadata.", _schema()),
    _tool("read_result", "Read and hash-check one original result artifact before deciding acceptance.",
          _schema({"artifact_index": {"type": "integer", "minimum": 0, "maximum": 31}},
                  ("artifact_index",))),
    _tool("accept", "Accept the exact result only after all recorded artifacts were read and verified this turn.",
          _schema({"decision": _TEXT}, ("decision",))),
    _tool("reject", "Reject the exact result with evidence and a concrete next action.",
          _schema({"reason": _TEXT, "evidence": _TEXT, "next_action": _TEXT},
                  ("reason", "evidence", "next_action"))),
    _tool("analyze_blocked", "Record an evidenced owner analysis; automatic scope revision is not provided by this bridge.",
          _schema({"analysis": _TEXT, "evidence": _TEXT,
                   "disposition": {"type": "string", "enum": ["wait", "revise"]},
                   "next_action": _TEXT},
                  ("analysis", "evidence", "disposition", "next_action"))),
]

_READ_INPUT_TOOL = _tool("read_input", "Read a declared source range in a bounded, hash-checked page.",
                         _schema({"source_id": {"type": "string", "minLength": 1, "maxLength": 128},
                                  "start_line": {"type": "integer", "minimum": 1},
                                  "max_lines": {"type": "integer", "minimum": 1, "maximum": 40}},
                                 ("source_id", "start_line", "max_lines")))


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _required_text(value: Any, label: str, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise WorkflowAgentExecutorError(f"{label}_invalid")
    return value.strip()


def _validate_relative(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise WorkflowAgentExecutorError(f"{label}_must_be_canonical_relative_posix_path")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise WorkflowAgentExecutorError(f"{label}_must_be_canonical_relative_posix_path")
    if path.as_posix() != value or ":" in path.parts[0]:
        raise WorkflowAgentExecutorError(f"{label}_must_be_canonical_relative_posix_path")
    return path.parts


def _within_bounds(relative: str, write_bounds: Sequence[str]) -> bool:
    candidate = PurePosixPath(relative).as_posix()
    for bound in write_bounds:
        if not isinstance(bound, str) or not bound.strip():
            continue
        raw = bound.strip().replace("\\", "/").rstrip("/")
        if not raw or raw.startswith("/") or ".." in PurePosixPath(raw).parts:
            continue
        norm = PurePosixPath(raw).as_posix()
        if candidate == norm or candidate.startswith(norm + "/"):
            return True
    return False


def _root_dir(binding: Mapping[str, Any]) -> Path:
    raw = binding.get("artifact_root")
    if not isinstance(raw, str) or not raw.strip():
        raise WorkflowAgentExecutorError("binding_artifact_root_required")
    supplied = Path(raw)
    try:
        if supplied.is_symlink():
            raise WorkflowAgentExecutorError("artifact_root_symlink_refused")
        root = supplied.resolve(strict=True)
    except OSError as exc:
        raise WorkflowAgentExecutorError("artifact_root_unavailable") from exc
    if not root.is_dir():
        raise WorkflowAgentExecutorError("artifact_root_must_be_directory")
    return root


def _allowlist(binding: Mapping[str, Any]) -> set[str]:
    raw = binding.get("allowed_artifacts")
    if not isinstance(raw, (list, tuple)) or not raw:
        raise WorkflowAgentExecutorError("binding_allowed_artifacts_required")
    paths = {PurePosixPath(*_validate_relative(item, "allowed_artifact")).as_posix() for item in raw}
    if len(paths) != len(raw):
        raise WorkflowAgentExecutorError("allowed_artifacts_must_be_unique")
    return paths


def _checked_path(root: Path, relative: str, *, must_exist: bool) -> Path:
    parts = _validate_relative(relative, "artifact_path")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        exists = current.exists() or current.is_symlink()
        if exists and current.is_symlink():
            raise WorkflowAgentExecutorError("artifact_symlink_refused")
        if index < len(parts) - 1 and exists and not current.is_dir():
            raise WorkflowAgentExecutorError("artifact_parent_not_directory")
    try:
        resolved = current.resolve(strict=must_exist)
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkflowAgentExecutorError("artifact_path_outside_or_missing") from exc
    return resolved


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class WorkflowAgentExecutor:
    """Call one role-bound native turn and expose only scoped Workflow tools."""

    def __init__(self, flow: Any, native_runner: Callable[..., Mapping[str, Any]] | None = None):
        self.flow = flow
        self.native_runner = native_runner or _native_runner()

    @staticmethod
    def _exact_object(value: Any, keys: set[str], label: str) -> dict[str, Any]:
        if not isinstance(value, Mapping) or set(value) != keys:
            raise WorkflowAgentExecutorError(f"{label}_arguments_invalid")
        return dict(value)

    def _load_exact_task(self, handoff: Mapping[str, Any], binding: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(handoff, Mapping) or not isinstance(binding, Mapping):
            raise WorkflowAgentExecutorError("handoff_and_binding_required")
        task_id = handoff.get("task_id")
        generation = handoff.get("generation")
        scope = handoff.get("scope_version")
        actor = binding.get("actor")
        role = binding.get("role")
        if not isinstance(task_id, str) or not task_id or type(generation) is not int or generation < 1:
            raise WorkflowAgentExecutorError("handoff_task_or_generation_invalid")
        if binding.get("task_id") != task_id or binding.get("generation") != generation:
            raise WorkflowAgentExecutorError("binding_task_or_generation_mismatch")
        if binding.get("scope_version") != scope or handoff.get("recipient") != actor:
            raise WorkflowAgentExecutorError("binding_scope_or_recipient_mismatch")
        if task_id not in binding.get("task_ids", ()):
            raise WorkflowAgentExecutorError("task_outside_binding")
        payload = handoff.get("payload")
        if not isinstance(payload, Mapping) or payload.get("task_id") != task_id \
                or payload.get("generation") != generation or payload.get("scope_version") != scope:
            raise WorkflowAgentExecutorError("handoff_payload_identity_mismatch")
        kind = handoff.get("kind")
        if role == "worker" and (kind != "ready" or payload.get("worker") != actor):
            raise WorkflowAgentExecutorError("worker_handoff_role_mismatch")
        if role == "owner" and (kind not in ("result", "blocked") or payload.get("acceptor") != actor):
            raise WorkflowAgentExecutorError("owner_handoff_role_mismatch")
        if role not in ("worker", "owner"):
            raise WorkflowAgentExecutorError("unsupported_role")
        authority_ref = binding.get("authority_ref")
        package_ref = payload.get("package_ref")
        if not isinstance(authority_ref, str) or not isinstance(package_ref, str) or not package_ref.strip():
            raise WorkflowAgentExecutorError("authority_reference_required")
        try:
            authority = Path(authority_ref).resolve(strict=True)
            source = Path(package_ref.split("#", 1)[0]).resolve(strict=True)
            cwd = Path(binding["cwd"]).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkflowAgentExecutorError("authority_reference_unavailable") from exc
        if not authority.is_file() or not cwd.is_dir() \
                or os.path.normcase(str(authority)) != os.path.normcase(str(source)):
            raise WorkflowAgentExecutorError("authority_reference_mismatch")
        task_ids = binding.get("task_ids")
        if not isinstance(task_ids, (list, tuple)) or list(task_ids) != [task_id]:
            raise WorkflowAgentExecutorError("binding_must_be_single_task_specific")
        rows = self.flow.list_board(task_ids=[task_id]).get("tasks", [])
        if len(rows) != 1 or rows[0].get("task_id") != task_id:
            raise WorkflowAgentExecutorError("exact_task_projection_unavailable")
        task = rows[0]
        if task.get("package_generation") != generation or task.get("scope_version") != scope:
            raise WorkflowAgentExecutorError("stale_task_generation_or_scope")
        if task.get("worker") != payload.get("worker") or task.get("acceptor") != payload.get("acceptor"):
            raise WorkflowAgentExecutorError("task_actor_binding_mismatch")
        spec = task.get("package_spec")
        if not isinstance(spec, Mapping) or payload.get("package_spec") != spec:
            raise WorkflowAgentExecutorError("authoritative_package_spec_mismatch")
        expected_status = {"ready": "submitted", "result": "result", "blocked": "blocked"}[kind]
        if task.get("status") != expected_status:
            raise WorkflowAgentExecutorError("handoff_status_mismatch")
        if role == "owner" and kind == "result":
            recorded = task.get("acceptance", {}).get("evidence")
            if not isinstance(payload.get("result"), Mapping) or payload.get("result") != recorded:
                raise WorkflowAgentExecutorError("handoff_result_metadata_mismatch")
        _root_dir(binding)
        _allowlist(binding)
        bounds = spec.get("write_bounds")
        if not isinstance(bounds, list):
            raise WorkflowAgentExecutorError("package_write_bounds_invalid")
        return task, dict(spec)

    def _prompt(self, handoff: Mapping[str, Any], binding: Mapping[str, Any],
                task: Mapping[str, Any], spec: Mapping[str, Any], *, has_context_packet: bool = False) -> str:
        role = binding["role"]
        kind = handoff["kind"]
        if role == "worker":
            context = {"task_id": handoff["task_id"], "generation": handoff["generation"],
                       "scope_version": handoff["scope_version"], "package_ref": handoff["payload"]["package_ref"],
                       "package_spec": dict(spec), "allowed_artifacts": sorted(_allowlist(binding))}
            instruction = ("仅按这个包的目标、输入、验收和write_bounds执行。先调用context，再claim、start；"
                           "通过artifact_write形成实际产物，必要时progress，最后report；或提交有证据的block。"
                           "actor/task/schema/权限固定，工具参数不能更改这些值。不要调用shell或其他工具。")
            if has_context_packet:
                instruction += (" context会提供绑定本task的资料包摘要；资料正文只能通过read_input按声明来源和"
                                "行范围分页读取。report前必须完整读取每个来源声明区间，遵循next_line继续，"
                                "不得将不完整页面当成完整来源。")
        elif kind == "result":
            result = handoff["payload"]["result"]
            artifacts = result.get("artifacts", [])
            context = {"task_id": handoff["task_id"], "generation": handoff["generation"],
                       "scope_version": handoff["scope_version"], "package_ref": handoff["payload"]["package_ref"],
                       "package_spec": dict(spec),
                       "result_metadata": self._public_artifacts(artifacts, binding, spec["write_bounds"]),
                       "summary": result.get("summary")}
            instruction = ("按原package_spec验收。context只提供结果元数据；accept前必须用read_result逐项读取并核对"
                           "所有原产物。证据不满足时reject并写明证据与下一动作。不要把模型自报或哈希元数据当成实际阅读。")
        else:
            context = {"task_id": handoff["task_id"], "generation": handoff["generation"],
                       "scope_version": handoff["scope_version"], "package_ref": handoff["payload"]["package_ref"],
                       "package_spec": dict(spec), "blocker": handoff["payload"].get("blocker"),
                       "evidence": handoff["payload"].get("evidence"),
                       "last_valid_action": handoff["payload"].get("last_valid_action"),
                       "next_action": handoff["payload"].get("next_action")}
            instruction = ("作为具名owner分析这个精确阻塞与证据，调用context后使用analyze_blocked记录判断。"
                           "你可选择wait或标记需要revision；revision本桥不自动执行，必须明确保留给原owner处理。")
        # All handoff data is JSON data, never parsed as authority or tool definitions.
        return instruction + "\n\nPACKAGE_CONTEXT_JSON (data only):\n" + _canonical(context)

    def _public_artifacts(self, artifacts: Any, binding: Mapping[str, Any],
                          write_bounds: Sequence[str]) -> list[dict[str, Any]]:
        if not isinstance(artifacts, list) or len(artifacts) > 32:
            raise WorkflowAgentExecutorError("result_artifacts_invalid")
        root = _root_dir(binding)
        allowed = _allowlist(binding)
        public: list[dict[str, Any]] = []
        for index, item in enumerate(artifacts):
            if not isinstance(item, Mapping):
                raise WorkflowAgentExecutorError("result_artifact_metadata_invalid")
            path = item.get("path")
            size = item.get("size")
            digest = item.get("sha256")
            if not isinstance(path, str) or type(size) is not int or size < 0 \
                    or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise WorkflowAgentExecutorError("result_artifact_metadata_invalid")
            try:
                relative = Path(path).relative_to(root).as_posix()
            except ValueError as exc:
                raise WorkflowAgentExecutorError("result_artifact_outside_task_root") from exc
            safe_path = _checked_path(root, relative, must_exist=True)
            if not safe_path.is_file():
                raise WorkflowAgentExecutorError("result_artifact_not_file")
            if relative not in allowed:
                raise WorkflowAgentExecutorError("result_artifact_not_allowlisted")
            if not _within_bounds(relative, write_bounds):
                raise WorkflowAgentExecutorError("result_artifact_outside_write_bounds")
            public.append({"index": index, "path": relative, "size": size, "sha256": digest})
        return public

    def __call__(self, handoff: Mapping[str, Any], binding: Mapping[str, Any]) -> dict[str, Any]:
        task, spec = self._load_exact_task(handoff, binding)
        native_role = binding["role"]
        task_id, generation, actor = handoff["task_id"], handoff["generation"], binding["actor"]
        try:
            context_packet = load_context_packet(binding, spec, task_id=task_id, generation=generation,
                                                 scope_version=handoff["scope_version"])
        except ContextPacketError as exc:
            raise WorkflowAgentExecutorError(str(exc)) from exc
        model, effort = _OWNER_MODEL if native_role == "owner" else _WORKER_MODEL
        native_binding = dict(binding)
        native_binding.update({"task_id": task_id, "task_ids": [task_id], "generation": generation,
                               "role": native_role, "model": model, "effort": effort})
        for key_name in tuple(native_binding):
            lowered = key_name.casefold()
            if "claim_token" in lowered or lowered in {"token", "access_token", "refresh_token"}:
                native_binding.pop(key_name, None)
        callback_event_ids: list[str] = []
        artifact_action_receipts: list[dict[str, Any]] = []
        input_read_receipts: list[dict[str, Any]] = []
        read_coverage: dict[str, list[tuple[int, int]]] = {
            source["id"]: [] for source in context_packet["sources"]
        } if context_packet is not None else {}
        verified_reads: set[int] = set()
        state: dict[str, Any] = {"claim_token": None, "claimed": False, "started": False, "terminal": False,
                                 "last_action": None, "revision_required": False}

        def remember(value: Any) -> Any:
            if isinstance(value, Mapping):
                event_id = value.get("event_id")
                if isinstance(event_id, str) and event_id and event_id not in callback_event_ids:
                    callback_event_ids.append(event_id)
            return value

        def token() -> str:
            value = state.get("claim_token")
            if not isinstance(value, str) or not value:
                raise WorkflowAgentExecutorError("worker_claim_required")
            return value

        def artifact_metadata() -> list[dict[str, Any]]:
            result = handoff["payload"].get("result")
            if not isinstance(result, Mapping):
                raise WorkflowAgentExecutorError("recorded_result_unavailable")
            # Bounds are supplied from the validated task projection, not model input.
            return self._public_artifacts(result.get("artifacts", []), binding, spec["write_bounds"])

        def write_artifact(args: Mapping[str, Any], *, call_id: str, turn_id: str) -> dict[str, Any]:
            path_text = args["path"]
            parts = _validate_relative(path_text, "artifact_path")
            relative = PurePosixPath(*parts).as_posix()
            if relative not in _allowlist(binding):
                raise WorkflowAgentExecutorError("artifact_not_allowlisted")
            if not _within_bounds(relative, spec["write_bounds"]):
                raise WorkflowAgentExecutorError("artifact_outside_write_bounds")
            content = args["content"]
            if not isinstance(content, str):
                raise WorkflowAgentExecutorError("artifact_content_must_be_text")
            if len(content.encode("utf-8")) > _MAX_WRITE_BYTES:
                raise WorkflowAgentExecutorError("artifact_write_size_limit")
            result = remember(self.flow.write_artifact(
                task_id, actor, token(), handoff["scope_version"], generation,
                relative, content, allowed_paths=_allowlist(binding)))
            state["last_action"] = "写入受控治理产物"
            artifact_action_receipts.append({"call_id": call_id, "turn_id": turn_id, "path": relative,
                                             "size": result["size"], "sha256": result["sha256"],
                                             "write_result": "created", "event_id": result.get("event_id")})
            return {"path": relative, "size": result["size"], "sha256": result["sha256"],
                    "event_id": result.get("event_id")}

        def handler(context: Mapping[str, Any]) -> Any:
            if not isinstance(context, Mapping) or context.get("tool") not in tool_names:
                raise WorkflowAgentExecutorError("callback_tool_invalid")
            bound_context = context.get("binding")
            if not isinstance(bound_context, Mapping):
                raise WorkflowAgentExecutorError("callback_binding_missing")
            call_id, turn_id = context.get("call_id"), context.get("turn_id")
            if not isinstance(call_id, str) or not call_id or not isinstance(turn_id, str) or not turn_id:
                raise WorkflowAgentExecutorError("callback_call_or_turn_id_missing")
            if any(bound_context.get(name) != expected for name, expected in {
                    "task_id": task_id, "actor": actor, "scope_version": handoff["scope_version"],
                    "generation": generation, "role": native_role}.items()):
                raise WorkflowAgentExecutorError("callback_binding_mismatch")
            name = context["tool"]
            args = context.get("arguments")
            if not isinstance(args, Mapping):
                raise WorkflowAgentExecutorError("tool_arguments_must_be_object")
            if name == "context":
                self._exact_object(args, set(), "context")
                if native_role == "worker":
                    result = {"task_id": task_id, "generation": generation,
                              "scope_version": handoff["scope_version"], "package_spec": dict(spec),
                              "allowed_artifacts": sorted(_allowlist(binding))}
                    if context_packet is not None:
                        result["context_packet"] = context_packet_summary(context_packet)
                    return result
                if handoff["kind"] == "result":
                    result = handoff["payload"]["result"]
                    return {"task_id": task_id, "generation": generation,
                            "scope_version": handoff["scope_version"], "package_spec": dict(spec),
                            "summary": result.get("summary"), "result_metadata": artifact_metadata()}
                return {"task_id": task_id, "generation": generation,
                        "scope_version": handoff["scope_version"], "package_spec": dict(spec),
                        "blocker": handoff["payload"].get("blocker"),
                        "evidence": handoff["payload"].get("evidence"),
                        "next_action": handoff["payload"].get("next_action")}

            if name == "read_input":
                if native_role != "worker" or context_packet is None:
                    raise WorkflowAgentExecutorError("read_input_requires_bound_context_packet")
                try:
                    clean = self._exact_object(args, {"source_id", "start_line", "max_lines"}, "read_input")
                    if not state["started"] or state["terminal"]:
                        raise WorkflowAgentExecutorError("read_input_requires_started_worker")
                    page = read_source_page(binding, context_packet, **clean)
                except (ContextPacketError, WorkflowAgentExecutorError) as exc:
                    # This branch is read-only. A rejected range is not an
                    # unknown business effect and must not kill the whole turn.
                    code = str(exc)
                    correctable = code in {
                        "read_input_arguments_invalid", "read_input_page_size_out_of_bounds",
                        "read_input_start_line_out_of_bounds", "read_input_source_not_declared",
                        "read_input_requires_started_worker",
                    }
                    return {"status": "input_error", "error": code,
                            "requires_owner": not correctable or state["terminal"],
                            "max_lines": 40,
                            "declared_ranges": [{key: source[key] for key in ("id", "line_start", "line_end")}
                                                for source in context_packet["sources"]],
                            "next_action": ("按声明范围和max_lines纠正本次只读请求；不重新领取或重放写入。"
                                            if correctable else "停止本来源读取，block并交原负责人修正资料包。")}
                ranges = sorted(read_coverage[clean["source_id"]] +
                                [(page["start_line"], page["end_line"])])
                merged: list[tuple[int, int]] = []
                for left, right in ranges:
                    if merged and left <= merged[-1][1] + 1:
                        merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                    else:
                        merged.append((left, right))
                read_coverage[clean["source_id"]] = merged
                receipt = {key: page[key] for key in ("source_id", "path", "start_line", "end_line",
                                                       "next_line", "complete", "sha256")}
                receipt.update({"call_id": call_id, "turn_id": turn_id})
                input_read_receipts.append(receipt)
                return page

            if native_role == "worker":
                if name == "claim":
                    self._exact_object(args, set(), "claim")
                    if state["claim_token"] is not None:
                        raise WorkflowAgentExecutorError("claim_already_held_this_turn")
                    claimed = self.flow.claim(actor, lease_seconds=7200, task_id=task_id)
                    if not claimed.get("claimed") or claimed.get("task_id") != task_id \
                            or claimed.get("package_generation") != generation \
                            or claimed.get("scope_version") != handoff["scope_version"]:
                        raise WorkflowAgentExecutorError("exact_package_claim_failed")
                    state["claim_token"] = claimed["claim_token"]
                    state["claimed"] = True
                    remember(claimed)
                    return {"task_id": task_id, "scope_version": handoff["scope_version"],
                            "generation": generation, "claimed": True, "event_id": claimed.get("event_id"),
                            "resume_checkpoint": claimed.get("resume_checkpoint")}
                if name == "start":
                    self._exact_object(args, set(), "start")
                    started = remember(self.flow.start(task_id, actor, token()))
                    state["started"] = True
                    state["last_action"] = "start"
                    return {"task_id": task_id, "status": started.get("status"),
                            "event_id": started.get("event_id")}
                if name == "progress":
                    clean = self._exact_object(args, {"action", "evidence", "next_action"}, "progress")
                    if not state["started"] or state["terminal"]:
                        raise WorkflowAgentExecutorError("progress_requires_started_worker")
                    result = remember(self.flow.progress(task_id, actor, token(), **clean))
                    state["last_action"] = clean["action"]
                    return {"task_id": task_id, "status": result.get("status"), "event_id": result.get("event_id")}
                if name == "artifact_write":
                    clean = self._exact_object(args, {"path", "content"}, "artifact_write")
                    if not state["started"] or state["terminal"]:
                        raise WorkflowAgentExecutorError("artifact_write_requires_started_worker")
                    return write_artifact(clean, call_id=call_id, turn_id=turn_id)
                if name == "report":
                    clean = self._exact_object(args, {"summary", "artifacts"}, "report")
                    if not state["started"] or state["terminal"]:
                        raise WorkflowAgentExecutorError("report_requires_started_worker")
                    summary = _required_text(clean["summary"], "summary")
                    if context_packet is not None:
                        incomplete = [source["id"] for source in context_packet["sources"]
                                      if not any(start <= source["line_start"] and end >= source["line_end"]
                                                 for start, end in read_coverage[source["id"]])]
                        if incomplete:
                            raise WorkflowAgentExecutorError("context_sources_not_fully_read")
                    artifacts = clean["artifacts"]
                    if not isinstance(artifacts, list) or len(artifacts) > 32:
                        raise WorkflowAgentExecutorError("report_artifacts_invalid")
                    normalized = []
                    for item in artifacts:
                        artifact = self._exact_object(item, {"path"}, "report_artifact")
                        relative = PurePosixPath(*_validate_relative(artifact["path"], "artifact_path")).as_posix()
                        if relative not in _allowlist(binding) or not _within_bounds(relative, spec["write_bounds"]):
                            raise WorkflowAgentExecutorError("reported_artifact_outside_authorized_scope")
                        target = _checked_path(_root_dir(binding), relative, must_exist=True)
                        if not target.is_file() or target.stat().st_size > _MAX_ARTIFACT_BYTES:
                            raise WorkflowAgentExecutorError("reported_artifact_size_or_type_invalid")
                        normalized.append({"path": relative})
                    value = {"scope_version": handoff["scope_version"], "summary": summary,
                             "artifacts": normalized}
                    result = remember(self.flow.result(task_id, actor, token(), value))
                    state["terminal"] = True
                    return {"task_id": task_id, "status": result.get("status"),
                            "event_id": result.get("event_id"), "summary": summary,
                            "artifacts": [{"path": item["path"],
                                           "sha256": item["sha256"], "size": item["size"]}
                                          for item in result.get("result", {}).get("artifacts", [])]}
                if name == "block":
                    clean = self._exact_object(args, {"blocker", "evidence", "last_valid_action", "next_action"}, "block")
                    if not state["started"] or state["terminal"]:
                        raise WorkflowAgentExecutorError("block_requires_started_worker")
                    result = remember(self.flow.block(task_id, actor, token(), **clean))
                    state["terminal"] = True
                    return {"task_id": task_id, "status": result.get("status"), "event_id": result.get("event_id")}

            if native_role == "owner":
                if name == "read_result":
                    clean = self._exact_object(args, {"artifact_index"}, "read_result")
                    artifacts = artifact_metadata()
                    index = clean["artifact_index"]
                    if type(index) is not int or index < 0 or index >= len(artifacts):
                        raise WorkflowAgentExecutorError("artifact_index_out_of_range")
                    meta = artifacts[index]
                    root = _root_dir(binding)
                    path = _checked_path(root, meta["path"], must_exist=True)
                    if not path.is_file():
                        raise WorkflowAgentExecutorError("result_artifact_not_file")
                    flags = os.O_RDONLY
                    if hasattr(os, "O_NOFOLLOW"):
                        flags |= os.O_NOFOLLOW
                    descriptor = os.open(path, flags)
                    with os.fdopen(descriptor, "rb", closefd=True) as stream:
                        stat = os.fstat(stream.fileno())
                        if stat.st_size > _MAX_ARTIFACT_BYTES or stat.st_size != meta["size"]:
                            raise WorkflowAgentExecutorError("result_artifact_size_mismatch_or_limit")
                        data = stream.read(_MAX_ARTIFACT_BYTES + 1)
                    digest = _sha256(data)
                    if len(data) != meta["size"] or digest != meta["sha256"]:
                        raise WorkflowAgentExecutorError("result_artifact_hash_mismatch")
                    try:
                        content = data.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise WorkflowAgentExecutorError("result_artifact_not_utf8_text") from exc
                    verified_reads.add(index)
                    return {"artifact_index": index, "path": meta["path"], "size": len(data),
                            "sha256": digest, "verified": True, "content": content}
                if name == "accept":
                    clean = self._exact_object(args, {"decision"}, "accept")
                    artifacts = artifact_metadata()
                    if not artifacts or verified_reads != set(range(len(artifacts))):
                        raise WorkflowAgentExecutorError("accept_requires_verified_read_of_every_result_artifact")
                    decision = _required_text(clean["decision"], "decision")
                    result = remember(self.flow.accept(task_id, actor, decision))
                    state["terminal"] = True
                    return {"task_id": task_id, "status": result.get("status"),
                            "decision": decision, "event_id": result.get("event_id")}
                if name == "reject":
                    clean = self._exact_object(args, {"reason", "evidence", "next_action"}, "reject")
                    result = remember(self.flow.reject_result(task_id, actor, **clean))
                    state["terminal"] = True
                    return {"task_id": task_id, "status": result.get("status"), "event_id": result.get("event_id")}
                if name == "analyze_blocked":
                    if handoff["kind"] != "blocked":
                        raise WorkflowAgentExecutorError("analyze_blocked_requires_blocked_handoff")
                    clean = self._exact_object(args, {"analysis", "evidence", "disposition", "next_action"},
                                               "analyze_blocked")
                    if clean["disposition"] not in ("wait", "revise"):
                        raise WorkflowAgentExecutorError("blocked_disposition_invalid")
                    result = remember(self.flow.analyze_blocked(task_id, actor, **clean))
                    state["terminal"] = True
                    state["revision_required"] = clean['disposition'] == 'revise'
                    return {"task_id": task_id, "status": result.get("status"),
                            "disposition": result.get("disposition"), "event_id": result.get("event_id"),
                            "revision_status": "unsupported_by_bridge" if clean["disposition"] == "revise" else "not_requested"}
            raise WorkflowAgentExecutorError("tool_not_available_for_role")

        available_tools = list(_WORKER_TOOLS if native_role == "worker" else _OWNER_TOOLS)
        if native_role == "worker" and context_packet is not None:
            available_tools.append(_READ_INPUT_TOOL)
        tool_names = {item["name"] for item in available_tools}
        native_errors: list[str] = []
        try:
            raw = self.native_runner(native_binding, self._prompt(handoff, binding, task, spec,
                                                                  has_context_packet=context_packet is not None),
                                     available_tools,
                                     handler, on_event=None)
            if not isinstance(raw, Mapping):
                raise WorkflowAgentExecutorError("native_runner_receipt_invalid")
            receipt = {key: raw[key] for key in (
                "transport", "thread_id", "turn_id", "status", "turn_started_event", "tool_calls",
                "first_callback", "turn_completed", "usage_status", "backend_model", "unexpected_items")
                       if key in raw}
            receipt.setdefault("transport", "app-server-stdio")
            receipt.setdefault("backend_model", "unknown")
            receipt["callback_event_ids"] = list(callback_event_ids)
            receipt["artifact_action_receipts"] = list(artifact_action_receipts)
            receipt["input_read_receipts"] = list(input_read_receipts)
            if state['revision_required']:
                receipt['needs_owner'] = True
                receipt['attention_reason'] = 'owner_revision_required_unsupported_by_bridge'
            if native_role == "worker" and receipt.get("turn_completed") is True \
                    and receipt.get("status") == "completed" and state["started"] and not state["terminal"]:
                blocked = self.flow.block(task_id, actor, token(),
                    "native turn completed without result or blocker", 
                    f"turn_id={receipt.get('turn_id')}; turn_status=completed; no_terminal_callback=true",
                    state.get("last_action"), "具名owner分析未完成的本回合并确定接续动作")
                remember(blocked)
                state["terminal"] = True
                receipt["callback_event_ids"] = list(callback_event_ids)
                receipt["artifact_action_receipts"] = list(artifact_action_receipts)
                receipt["unexpected_items"] = list(receipt.get("unexpected_items", [])) + [
                    {"kind": "worker_turn_completed_without_report", "event_id": blocked.get("event_id")}]
            elif native_role == "worker" and receipt.get("turn_completed") is True \
                    and receipt.get("status") == "completed" and not state["started"]:
                missing_stage = "worker_turn_completed_without_start" if state["claimed"] \
                    else "worker_turn_completed_without_claim_or_start"
                receipt["unexpected_items"] = list(receipt.get("unexpected_items", [])) + [
                    {"kind": missing_stage}]
        except Exception as exc:
            # Keep only the category: errors or callback payloads must never echo a claim token.
            native_errors.append(type(exc).__name__)
            receipt = {"transport": "app-server-stdio", "status": "exception",
                       "turn_completed": False, "backend_model": "unknown",
                       "usage_status": "unknown", "unexpected_items": native_errors,
                       "callback_event_ids": list(callback_event_ids),
                       "artifact_action_receipts": list(artifact_action_receipts)}
        return receipt

