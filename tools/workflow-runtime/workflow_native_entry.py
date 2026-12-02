"""Bounded private stdio transport for one Codex app-server turn.

This module owns transport and dynamic-tool callback routing only. Callers own
task state transitions and business logic through the supplied handler.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence


class NativeEntryError(RuntimeError):
    """The native app-server entry did not satisfy its bounded contract."""

    def __init__(self, code: str, *, stage: str | None = None,
                 rpc_error_code: int | None = None, rpc_error_type: str | None = None,
                 thread_id: str | None = None, turn_id: str | None = None,
                 process_exit_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.stage = stage
        self.rpc_error_code = rpc_error_code
        self.rpc_error_type = rpc_error_type
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.process_exit_code = process_exit_code


@dataclass(frozen=True)
class RunBinding:
    task_id: str
    actor: str
    scope_version: str
    role: str
    model: str
    effort: str
    cwd: str


_ROLE_MODEL = {
    "owner": ("gpt-6.1-sol", "high"),
    "worker": ("gpt-6-luna", "high"),
    "probe": ("gpt-6-luna", "high"),
}
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_MAX_TOOL_CALLS = 32
_DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "shell_tool", "unified_exec", "view_image",
    "shell_snapshot", "code_mode", "multi_agent", "multi_agent_v2",
    "default_mode_request_user_input", "goals", "sleep_tool", "skill_search",
)


def _binding_dict(binding: RunBinding | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(binding, RunBinding):
        value = {
            "task_id": binding.task_id,
            "actor": binding.actor,
            "scope_version": binding.scope_version,
            "role": binding.role,
            "model": binding.model,
            "effort": binding.effort,
            "cwd": binding.cwd,
        }
    elif isinstance(binding, Mapping):
        value = dict(binding)
    else:
        raise TypeError("binding must be RunBinding or a mapping")

    required = {"task_id", "actor", "scope_version", "role", "model", "effort", "cwd"}
    if not required.issubset(value):
        raise ValueError("binding_missing_required_fields")
    for key in ("task_id", "actor", "scope_version", "role", "model", "effort", "cwd"):
        if not isinstance(value[key], str) or not value[key].strip():
            raise ValueError(f"binding_{key}_invalid")
    expected = _ROLE_MODEL.get(value["role"])
    if expected is None or (value["model"], value["effort"]) != expected:
        raise ValueError("binding_role_model_mismatch")
    cwd = Path(value["cwd"]).resolve(strict=True)
    if not cwd.is_dir():
        raise ValueError("binding_cwd_not_directory")
    value["cwd"] = str(cwd)
    return value


def _normalize_tools(tools: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
        raise TypeError("tools must be a sequence of function specs")
    normalized: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for item in tools:
        if not isinstance(item, Mapping):
            raise ValueError("dynamic_tool_spec_invalid")
        spec = dict(item)
        if spec.get("type", "function") != "function":
            raise ValueError("dynamic_tool_type_unsupported")
        name, description, schema = spec.get("name"), spec.get("description"), spec.get("inputSchema")
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
            raise ValueError("dynamic_tool_name_invalid")
        if name in by_name:
            raise ValueError("dynamic_tool_name_duplicate")
        if not isinstance(description, str) or not description.strip():
            raise ValueError("dynamic_tool_description_invalid")
        if not isinstance(schema, Mapping) or schema.get("type") != "object":
            raise ValueError("dynamic_tool_input_schema_must_be_object")
        clean = {"type": "function", "name": name, "description": description, "inputSchema": dict(schema)}
        if "deferLoading" in spec:
            clean["deferLoading"] = bool(spec["deferLoading"])
        normalized.append(clean)
        by_name[name] = clean
    return normalized, by_name


def _skill_config_entry(value: Any, *, key_hint: str | None = None) -> dict[str, str] | None:
    """Keep only a discovered skill's public name/path metadata."""
    if isinstance(value, Mapping):
        result = {key: value[key] for key in ("name", "path")
                  if isinstance(value.get(key), str) and value[key].strip()}
        if result:
            return result
    if isinstance(key_hint, str) and key_hint.strip():
        kind = "path" if ("/" in key_hint or "\\" in key_hint or key_hint.casefold().endswith("skill.md")) else "name"
        return {kind: key_hint.strip()}
    return None


def _merge_skill_config_entries(*groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for group in groups:
        for raw in group:
            entry = _skill_config_entry(raw)
            if entry is None:
                continue
            identities = {(key, value.casefold()) for key, value in entry.items()}
            if identities & seen:
                continue
            seen.update(identities)
            merged.append({**entry, "enabled": False})
    return merged


def _tool_output(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping) and set(value) == {"contentItems", "success"}:
        content = value["contentItems"]
        if not isinstance(content, list) or type(value["success"]) is not bool:
            raise ValueError("handler_output_invalid")
        for item in content:
            if not isinstance(item, Mapping) or item.get("type") not in {"inputText", "inputImage", "inputAudio"}:
                raise ValueError("handler_content_item_invalid")
        return {"contentItems": [dict(x) for x in content], "success": value["success"]}
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return {"contentItems": [{"type": "inputText", "text": text}], "success": True}


class _AppServer:
    def __init__(
        self,
        process: subprocess.Popen[str],
        *,
        binding: dict[str, Any],
        tool_map: dict[str, dict[str, Any]],
        handler: Callable[[dict[str, Any]], Any],
        on_event: Callable[[dict[str, Any]], None] | None,
        timeout_seconds: float,
        max_tool_calls: int,
    ) -> None:
        self.process = process
        self.binding = binding
        self.tool_map = tool_map
        self.handler = handler
        self.on_event = on_event
        self.timeout_seconds = timeout_seconds
        self.max_tool_calls = max_tool_calls
        self.phase = "initialize"
        self.messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.write_lock = threading.Lock()
        self.next_id = 0
        self.started_turn = False
        self.turn_start_pending = False
        self.completed: dict[str, Any] | None = None
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.tool_calls: list[dict[str, Any]] = []
        self.first_callback: dict[str, Any] | None = None
        self.usage: dict[str, Any] | None = None
        self.usage_steps: list[dict[str, Any]] = []
        self.max_last_input_tokens: int | None = None
        self.first_input_tokens: int | None = None
        self.tool_output_bytes = 0
        self.isolated_config_counts: dict[str, int] = {}
        self.context_profile = "package"
        self.context_profile_capabilities: dict[str, str] = {}
        self.context_profile_skill_counts = {"listed": 0, "disabled": 0, "metadata_incomplete": 0}
        self.unexpected_items: list[str] = []
        self.reader = threading.Thread(target=self._read_stdout, name="app-server-stdout", daemon=True)
        self.reader.start()

    def _read_stdout(self) -> None:
        try:
            assert self.process.stdout is not None
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                    if isinstance(message, dict):
                        self.messages.put(message)
                    else:
                        self.messages.put({"_invalid": True})
                except json.JSONDecodeError:
                    self.messages.put({"_invalid": True})
        finally:
            self.messages.put(None)

    def send(self, message: Mapping[str, Any]) -> None:
        if self.process.stdin is None or self.process.poll() is not None:
            raise NativeEntryError("app_server_process_closed")
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self.write_lock:
            self.process.stdin.write(line)
            self.process.stdin.flush()

    def request(self, method: str, params: Mapping[str, Any], *, deadline: float) -> dict[str, Any]:
        self.next_id += 1
        request_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)})
        while True:
            message = self._next(deadline)
            if message.get("id") == request_id:
                if "error" in message:
                    error = message.get("error")
                    if not isinstance(error, dict):
                        error = {}
                    data = error.get("data")
                    rpc_error_type = data.get("type") if isinstance(data, dict) else None
                    raise NativeEntryError(
                        "rpc_error_response", stage=self.phase,
                        rpc_error_code=error.get("code") if type(error.get("code")) is int else None,
                        rpc_error_type=rpc_error_type if isinstance(rpc_error_type, str) else None,
                        thread_id=self.thread_id, turn_id=self.turn_id)
                result = message.get("result")
                if not isinstance(result, dict):
                    raise NativeEntryError(f"app_server_{method}_invalid_response")
                return result
            self._handle(message)

    def _next(self, deadline: float) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NativeEntryError("app_server_timeout")
        try:
            message = self.messages.get(timeout=remaining)
        except queue.Empty:
            raise NativeEntryError("app_server_timeout") from None
        if message is None:
            raise NativeEntryError("app_server_stream_closed")
        if message.get("_invalid"):
            raise NativeEntryError("app_server_invalid_jsonl")
        return message

    def _handle(self, message: dict[str, Any]) -> None:
        if "method" not in message:
            return
        method = message.get("method")
        params = message.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "item/tool/call":
            self._handle_tool(message, params)
            return
        if method == "turn/started":
            turn = params.get("turn")
            if (isinstance(turn, dict) and isinstance(turn.get("id"), str)
                    and params.get("threadId") == self.thread_id):
                if self.turn_id is None and self.turn_start_pending:
                    self.turn_id = turn["id"]
                if turn.get("id") == self.turn_id:
                    self.started_turn = True
        elif method == "turn/completed":
            turn = params.get("turn")
            if isinstance(turn, dict) and turn.get("id") == self.turn_id:
                self.completed = turn
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage")
            if (params.get("threadId") == self.thread_id
                    and params.get("turnId") == self.turn_id
                    and isinstance(usage, dict)):
                self.usage = usage
                last = usage.get("last") if isinstance(usage.get("last"), dict) else {}
                total = usage.get("total") if isinstance(usage.get("total"), dict) else {}
                step = {
                    "step": len(self.usage_steps) + 1,
                    "last": {key: value for key, value in last.items()
                             if key in {"totalTokens", "inputTokens", "cachedInputTokens",
                                        "cacheWriteInputTokens", "outputTokens", "reasoningOutputTokens"}
                             and type(value) is int},
                    "total": {key: value for key, value in total.items()
                              if key in {"totalTokens", "inputTokens", "cachedInputTokens",
                                         "cacheWriteInputTokens", "outputTokens", "reasoningOutputTokens"}
                              and type(value) is int},
                }
                if type(usage.get("modelContextWindow")) is int:
                    step["model_context_window"] = usage["modelContextWindow"]
                self.usage_steps.append(step)
                last_input = step["last"].get("inputTokens")
                # A zero snapshot is not evidence that the turn received input.
                if type(last_input) is int and last_input > 0:
                    if self.first_input_tokens is None:
                        self.first_input_tokens = last_input
                    self.max_last_input_tokens = max(self.max_last_input_tokens or 0, last_input)
        elif method == "item/started" or method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict):
                item_type = item.get("type")
                if item_type not in {"dynamicToolCall", "agentMessage", "reasoning", "plan", "userMessage"}:
                    self.unexpected_items.append(str(item_type or "unknown"))
        if self.on_event is not None:
            self.on_event({"method": method, "params": params})

    def _handle_tool(self, message: dict[str, Any], params: dict[str, Any]) -> None:
        call_id = message.get("id")
        name = params.get("tool")
        valid = (
            isinstance(call_id, (str, int))
            and params.get("threadId") == self.thread_id
            and params.get("turnId") == self.turn_id
            and isinstance(name, str)
            and name in self.tool_map
            and len(self.tool_calls) < self.max_tool_calls
        )
        if not valid:
            if isinstance(call_id, (str, int)):
                self.send({"jsonrpc": "2.0", "id": call_id, "result": {
                    "contentItems": [{"type": "inputText", "text": "Rejected: tool call is outside this owned turn contract."}],
                    "success": False,
                }})
            raise NativeEntryError("dynamic_tool_call_outside_contract")
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            self.send({"jsonrpc": "2.0", "id": call_id, "result": {
                "contentItems": [{"type": "inputText", "text": "Rejected: arguments must be an object."}],
                "success": False,
            }})
            raise NativeEntryError("dynamic_tool_arguments_invalid")
        summary = {
            "call_id": str(params.get("callId", "")),
            "tool": name,
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
        }
        self.tool_calls.append(summary)
        context = {
            "binding": dict(self.binding),
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "call_id": str(params.get("callId", "")),
            "request_id": call_id,
            "namespace": params.get("namespace"),
            "tool": name,
            "arguments": arguments,
        }
        try:
            result = _tool_output(self.handler(context))
            output_bytes = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            summary["output_bytes"] = output_bytes
            self.tool_output_bytes += output_bytes
            self.send({"jsonrpc": "2.0", "id": call_id, "result": result})
            if self.first_callback is None:
                self.first_callback = summary
        except Exception as exc:
            failure_output = {
                "contentItems": [{"type": "inputText", "text": "The registered callback failed."}],
                "success": False,
            }
            output_bytes = len(json.dumps(failure_output, ensure_ascii=False,
                                          separators=(",", ":")).encode("utf-8"))
            summary["output_bytes"] = output_bytes
            self.tool_output_bytes += output_bytes
            self.send({"jsonrpc": "2.0", "id": call_id, "result": failure_output})
            failure = NativeEntryError("dynamic_tool_handler_failed")
            failure.callback_tool = name
            failure.callback_error_type = type(exc).__name__
            # Fixed local validation codes only; never arbitrary exception text,
            # model arguments, credentials, or file content.
            if type(exc).__name__ in {"WorkflowAgentExecutorError", "ContextPacketError"} \
                    and re.fullmatch(r"[A-Za-z0-9_]{1,160}", str(exc)):
                failure.callback_error_code = str(exc)
            raise failure from None
        if self.on_event is not None:
            self.on_event({"method": "item/tool/call", "params": {
                k: v for k, v in params.items() if k != "arguments"
            } | {"tool": name, "outputBytes": summary.get("output_bytes")}})

    def run(self, prompt: str, tools: list[dict[str, Any]], context_profile: str) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout_seconds
        self.phase = "initialize"
        self.request("initialize", {
            "clientInfo": {"name": "codexteam-workflow-native-entry", "title": "CodexTeam workflow native entry", "version": "1"},
            "capabilities": {"experimentalApi": True},
        }, deadline=deadline)
        self.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        self.phase = "config_read"
        config_result = self.request("config/read", {
            "cwd": self.binding["cwd"],
            "includeLayers": False,
        }, deadline=deadline)
        config = config_result.get("config")
        if not isinstance(config, dict):
            raise NativeEntryError("app_server_config_read_invalid", stage=self.phase)
        self.context_profile = context_profile
        discovered_skills: list[dict[str, Any]] = []
        self.context_profile_skill_counts = {"listed": 0, "disabled": 0, "metadata_incomplete": 0}
        isolated_config: dict[str, Any] = {}
        for key in ("mcp_servers", "plugins"):
            configured = config.get(key) or {}
            if not isinstance(configured, dict):
                raise NativeEntryError("app_server_config_section_invalid", stage=self.phase)
            isolated_config[key] = {str(name): {"enabled": False} for name in configured}
        isolated_config["features"] = {name: False for name in _DISABLED_FEATURES}
        unavailable_profile_value = ("not_attempted_standard_profile" if context_profile == "standard"
                                     else "not_observed_in_config_read")
        self.context_profile_capabilities = {
            "memories.use_memories": unavailable_profile_value,
            "skills.config": unavailable_profile_value,
            "skills.bundled.enabled": unavailable_profile_value,
            "skills.list": ("not_attempted_standard_profile" if context_profile == "standard"
                            else "not_attempted"),
        }
        if context_profile == "package":
            self.phase = "skills_list"
            try:
                skills_result = self.request("skills/list", {
                    "cwds": [self.binding["cwd"]],
                    "forceReload": False,
                }, deadline=deadline)
            except NativeEntryError as exc:
                if exc.code != "rpc_error_response":
                    raise
                self.context_profile_capabilities["skills.list"] = "partial_rpc_error"
            else:
                data = skills_result.get("data")
                if not isinstance(data, list):
                    self.context_profile_capabilities["skills.list"] = "partial_invalid_result"
                    self.context_profile_skill_counts["metadata_incomplete"] += 1
                else:
                    target_cwd = os.path.normcase(os.path.abspath(self.binding["cwd"]))
                    cwd_rows = [row for row in data if isinstance(row, dict)
                                and isinstance(row.get("cwd"), str)
                                and os.path.normcase(os.path.abspath(row["cwd"])) == target_cwd]
                    if not cwd_rows:
                        self.context_profile_capabilities["skills.list"] = "partial_cwd_not_returned"
                        self.context_profile_skill_counts["metadata_incomplete"] += 1
                    else:
                        has_errors = False
                        for row in cwd_rows:
                            errors = row.get("errors", [])
                            if not isinstance(errors, list) or errors:
                                has_errors = True
                            skills = row.get("skills")
                            if not isinstance(skills, list):
                                has_errors = True
                                self.context_profile_skill_counts["metadata_incomplete"] += 1
                                continue
                            for skill in skills:
                                self.context_profile_skill_counts["listed"] += 1
                                entry = _skill_config_entry(skill)
                                if entry is None:
                                    self.context_profile_skill_counts["metadata_incomplete"] += 1
                                else:
                                    discovered_skills.append(entry)
                        if has_errors or self.context_profile_skill_counts["metadata_incomplete"]:
                            self.context_profile_capabilities["skills.list"] = "partial_metadata_or_errors"
                        else:
                            self.context_profile_capabilities["skills.list"] = "complete"
            self.phase = "config_read"
            memories = config.get("memories")
            isolated_config["memories"] = {"use_memories": False}
            self.context_profile_capabilities["memories.use_memories"] = (
                "override_sent_config_field_observed"
                if isinstance(memories, dict) and "use_memories" in memories
                else "override_sent_field_not_explicit_in_config_read"
            )
            skills = config.get("skills")
            known_skills: list[dict[str, Any]] = []
            if isinstance(skills, dict):
                configured_skills = skills.get("config")
                if isinstance(configured_skills, dict):
                    known_skills = [entry for name, value in configured_skills.items()
                                    if (entry := _skill_config_entry(value, key_hint=str(name))) is not None]
                elif isinstance(configured_skills, list):
                    known_skills = [entry for value in configured_skills
                                    if (entry := _skill_config_entry(value)) is not None]
                bundled = skills.get("bundled")
                isolated_config.setdefault("skills", {}).setdefault("bundled", {})["enabled"] = False
                self.context_profile_capabilities["skills.bundled.enabled"] = (
                    "override_sent_config_field_observed"
                    if isinstance(bundled, dict) and "enabled" in bundled
                    else "override_sent_default_not_explicit_in_config_read"
                )
            else:
                isolated_config.setdefault("skills", {})["bundled"] = {"enabled": False}
                self.context_profile_capabilities["skills.bundled.enabled"] = "override_sent_default_not_explicit_in_config_read"
            disabled_skills = _merge_skill_config_entries(known_skills, discovered_skills)
            self.context_profile_skill_counts["disabled"] = len(disabled_skills)
            isolated_config.setdefault("skills", {})["config"] = disabled_skills
            if disabled_skills:
                self.context_profile_capabilities["skills.config"] = (
                    "entries_disabled_complete" if self.context_profile_capabilities["skills.list"] == "complete"
                    else "entries_disabled_partial"
                )
            elif self.context_profile_capabilities["skills.list"] != "complete":
                self.context_profile_capabilities["skills.config"] = "partial_no_disable_entries"
            else:
                self.context_profile_capabilities["skills.config"] = "complete_no_discovered_entries"
        self.isolated_config_counts = {
            **{key: len(isolated_config[key]) for key in ("mcp_servers", "plugins")},
            "features": len(_DISABLED_FEATURES),
            "context_profile_overrides": (
                int("memories" in isolated_config)
                + int(isolated_config.get("skills", {}).get("bundled", {}).get("enabled") is False)
                + int(bool(isolated_config.get("skills", {}).get("config")))
            ),
        }

        self.phase = "thread_start"
        thread_result = self.request("thread/start", {
            "model": self.binding["model"],
            "cwd": self.binding["cwd"],
            "ephemeral": True,
            "dynamicTools": tools,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "config": isolated_config,
            "developerInstructions": "Use only the explicitly supplied dynamic tools. Do not run commands, inspect files, change files, or contact external services. Invoke a tool only when the user prompt explicitly requests it.",
        }, deadline=deadline)
        thread = thread_result.get("thread")
        if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
            raise NativeEntryError("app_server_thread_start_invalid")
        if thread.get("ephemeral") is not True:
            raise NativeEntryError("app_server_thread_not_ephemeral")
        self.thread_id = thread["id"]
        self.phase = "turn_start"
        self.turn_start_pending = True
        try:
            turn_result = self.request("turn/start", {
                "threadId": self.thread_id,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
                "model": self.binding["model"],
                "effort": self.binding["effort"],
                "cwd": self.binding["cwd"],
                "approvalPolicy": "never",
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            }, deadline=deadline)
        finally:
            self.turn_start_pending = False
        turn = turn_result.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
            raise NativeEntryError("app_server_turn_start_invalid")
        if self.turn_id is not None and self.turn_id != turn["id"]:
            raise NativeEntryError("app_server_turn_id_mismatch")
        self.turn_id = turn["id"]
        if turn.get("status") not in {"inProgress", "pending"}:
            raise NativeEntryError("app_server_turn_not_started", stage=self.phase,
                                   thread_id=self.thread_id, turn_id=self.turn_id)

        self.phase = "turn_events"
        while self.completed is None:
            message = self._next(deadline)
            self._handle(message)
        status = self.completed.get("status")
        if self.unexpected_items:
            status = "unexpected_builtin_item"
        return {
            "transport": "private_app_server_stdio",
            "thread_id": self.thread_id,
            "turn_id": self.turn_id,
            "status": status,
            "turn_started_event": self.started_turn,
            "tool_calls": list(self.tool_calls),
            "first_callback": self.first_callback,
            "turn_completed": True,
            "usage": self.usage,
            "usage_status": "observed" if self.usage is not None else "unknown",
            "usage_steps": list(self.usage_steps),
            "usage_summary": {
                "first_input_tokens": self.first_input_tokens,
                "max_last_input_tokens": self.max_last_input_tokens,
                "latest_last_input_tokens": (self.usage_steps[-1].get("last", {}).get("inputTokens")
                                              if self.usage_steps else None),
                "latest_total_input_tokens": (self.usage_steps[-1].get("total", {}).get("inputTokens")
                                              if self.usage_steps else None),
                "latest_last_cached_input_tokens": (self.usage_steps[-1].get("last", {}).get("cachedInputTokens")
                                                    if self.usage_steps else None),
                "latest_total_cached_input_tokens": (self.usage_steps[-1].get("total", {}).get("cachedInputTokens")
                                                     if self.usage_steps else None),
                "status": "observed_positive_input" if self.first_input_tokens is not None else "unknown",
            },
            "tool_output_bytes": self.tool_output_bytes,
            "unexpected_items": list(self.unexpected_items),
            "disabled_config_overrides_sent": True,
            "isolated_config_counts": dict(self.isolated_config_counts),
            "context_profile": self.context_profile,
            "context_profile_capabilities": dict(self.context_profile_capabilities),
            "context_profile_skill_counts": dict(self.context_profile_skill_counts),
            "backend_model": "unknown",
        }


def run_owned_turn(
    binding: RunBinding | Mapping[str, Any],
    prompt: str,
    tools: Sequence[Mapping[str, Any]],
    handler: Callable[[dict[str, Any]], Any],
    on_event: Callable[[dict[str, Any]], None] | None = None,
    *,
    timeout_seconds: float = 900,
    max_tool_calls: int = 8,
    codex_executable: str | os.PathLike[str] | None = None,
    popen_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
    context_profile: str = "package",
) -> dict[str, Any]:
    """Run one private ephemeral app-server turn with caller-owned tools.

    ``handler`` receives a mapping with binding, thread_id, turn_id, call_id,
    request_id, namespace, tool, and arguments. It may return a plain value or
    the wire response ``{"contentItems": [...], "success": bool}``.
    ``context_profile`` selects ``standard`` for a read-only baseline or
    ``package`` for supported, call-local memory/skill overrides. The adapter
    never claims, accepts, or otherwise mutates workflow tasks.
    """
    bound = _binding_dict(binding)
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt_required")
    if not callable(handler):
        raise TypeError("handler must be callable")
    if on_event is not None and not callable(on_event):
        raise TypeError("on_event must be callable")
    if not isinstance(timeout_seconds, (int, float)) or not 1 <= timeout_seconds <= 7200:
        raise ValueError("timeout_seconds_must_be_1_to_7200")
    if type(max_tool_calls) is not int or not 1 <= max_tool_calls <= _MAX_TOOL_CALLS:
        raise ValueError("max_tool_calls_must_be_1_to_32")
    if not isinstance(context_profile, str) or context_profile not in {"standard", "package"}:
        raise ValueError("context_profile_must_be_standard_or_package")
    dynamic_tools, by_name = _normalize_tools(tools)
    executable = str(codex_executable) if codex_executable is not None else shutil.which("codex")
    if not executable:
        raise NativeEntryError("codex_cli_not_found")
    process = popen_factory(
        [executable, "app-server", "--stdio"],
        cwd=bound["cwd"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    session = _AppServer(process, binding=bound, tool_map=by_name, handler=handler,
                         on_event=on_event, timeout_seconds=float(timeout_seconds),
                         max_tool_calls=max_tool_calls)
    failure: NativeEntryError | None = None
    try:
        return session.run(prompt, dynamic_tools, context_profile)
    except NativeEntryError as exc:
        failure = exc
        if failure.stage is None:
            failure.stage = session.phase
        if failure.thread_id is None:
            failure.thread_id = session.thread_id
        if failure.turn_id is None:
            failure.turn_id = session.turn_id
        raise
    finally:
        if process.poll() is None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=5)
        if failure is not None:
            failure.process_exit_code = process.poll()
        if process.stdout is not None:
            process.stdout.close()
