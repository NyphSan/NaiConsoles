"""Fixed adapter to the project's existing bounded Codex queue dispatcher."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any, Callable


class DispatchError(ValueError):
    pass


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise DispatchError("dispatch_bindings_unavailable") from None
    if not isinstance(value, list) or len(value) > 32:
        raise DispatchError("dispatch_bindings_invalid")
    out = []
    seen = set()
    for row in value:
        required = {"thread_id", "cwd", "task_ids", "authority_ref"}
        if not isinstance(row, dict) or not required.issubset(row) \
                or set(row) - required - {"recipient", "task_authority_refs"}:
            raise DispatchError("dispatch_binding_invalid_shape")
        if any(not isinstance(row[key], str) or not row[key].strip() for key in ("thread_id", "cwd", "authority_ref")):
            raise DispatchError("dispatch_binding_invalid_value")
        recipient = row.get("recipient", row["thread_id"])
        if not isinstance(recipient, str) or not recipient.strip():
            raise DispatchError("dispatch_binding_invalid_value")
        ids = row["task_ids"]
        if not isinstance(ids, list) or not ids or len(ids) > 100 \
                or any(not isinstance(x, str) or not x.strip() for x in ids) or len(set(ids)) != len(ids):
            raise DispatchError("dispatch_task_ids_invalid")
        if recipient in seen:
            raise DispatchError("dispatch_recipient_duplicate")
        authority_refs = row.get("task_authority_refs")
        if authority_refs is not None:
            if not isinstance(authority_refs, dict) or any(
                    not isinstance(k, str) or not k.strip() or
                    not isinstance(v, str) or not v.strip()
                    for k, v in authority_refs.items()):
                raise DispatchError("dispatch_task_authority_refs_invalid")
            if set(authority_refs) - set(ids):
                raise DispatchError("dispatch_task_authority_refs_unknown_task")
        seen.add(recipient)
        out.append({**row, "recipient": recipient})
    return out


class ThreadDispatch:
    def __init__(self, project_root: Path, *, pump: Callable[..., list[dict[str, Any]]] | None = None,
                 codex_path: Path | None = None, thread_db: Path | None = None,
                 bindings_path: Path | None = None):
        self.root = project_root.resolve(strict=True)
        self.bindings_path = bindings_path or (self.root / "var/config/dispatch-bindings.json")
        self.runtime_dir = self.root / "tools/workflow-runtime"
        self.dispatch_path = self.runtime_dir / "workflow_dispatch.py"
        self.codex_path = codex_path
        self.thread_db = thread_db
        self._pump = pump

    def dispatch_after_change(self, workflow: Any, changed_task_id: str, actor: str) -> dict[str, Any]:
        return self.dispatch_pending(workflow, actor, changed_task_id=changed_task_id)

    def dispatch_pending(self, workflow: Any, actor: str, *, changed_task_id: str | None = None) -> dict[str, Any]:
        bindings = self.bindings()
        if not bindings:
            return {"state": "unconfigured", "reason": "dispatch_allowlist_empty", "results": []}
        selected: list[tuple[dict[str, Any], list[str]]] = []
        for binding in bindings:
            handoffs = workflow.list_handoffs(state="pending", recipient=binding["recipient"],
                                               limit=100, task_ids=binding["task_ids"])
            allowed = set(binding["task_ids"])
            if changed_task_id is not None and changed_task_id in allowed:
                allowed.add(changed_task_id)
            eligible = [item for item in handoffs if item.get("kind") in {"ready", "blocked", "result"}
                        and item.get("task_id") in allowed]
            if eligible:
                selected.append((binding, [item["task_id"] for item in eligible]))
        if not selected:
            return {"state": "idle", "results": []}
        normalized_bindings = []
        for selected_binding, selected_tasks in selected:
            row = selected_binding
            cwd = Path(row["cwd"]).resolve(strict=True)
            authority = Path(row["authority_ref"]).resolve(strict=True)
            try:
                cwd.relative_to(self.root)
                authority.relative_to(self.root)
            except ValueError:
                raise DispatchError("dispatch_binding_outside_project") from None
            if cwd != self.root or not authority.is_file():
                raise DispatchError("dispatch_binding_invalid_target")
            normalized_bindings.append({**row, "cwd": str(cwd), "authority_ref": str(authority),
                                        "task_ids": selected_tasks})
        if self.codex_path is None or not self.codex_path.is_file():
            return {"state": "unavailable", "reason": "codex_executable_missing", "results": []}
        if not self.thread_db.is_file():
            return {"state": "unavailable", "reason": "thread_database_missing", "results": []}
        if not self.dispatch_path.is_file():
            raise DispatchError("dispatcher_source_missing")
        pump = self._pump
        if pump is None:
            spec = importlib.util.spec_from_file_location("control_console_workflow_dispatch", self.dispatch_path)
            if spec is None or spec.loader is None:
                raise DispatchError("dispatcher_unavailable")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            pump = module.pump
        result = []
        had_success = False
        failures = []
        for binding in normalized_bindings:
            try:
                pumped = pump(workflow, [binding], thread_db=self.thread_db,
                              codex=self.codex_path, dispatcher=actor)
                if not isinstance(pumped, list):
                    raise DispatchError("dispatcher_result_invalid")
                result.extend(pumped)
                had_success = had_success or bool(pumped)
            except DispatchError as exc:
                failure = {
                    "state": "configuration_error",
                    "reason": str(exc),
                    "thread_id": binding["thread_id"],
                    "recipient": binding["recipient"],
                    "task_ids": list(binding["task_ids"]),
                }
                failures.append(failure)
                result.append(failure)
            except (ValueError, KeyError, OSError) as exc:
                reason = str(exc).strip() or type(exc).__name__
                failure = {
                    "state": "configuration_error",
                    "reason": reason,
                    "reason_category": type(exc).__name__,
                    "thread_id": binding["thread_id"],
                    "recipient": binding["recipient"],
                    "task_ids": list(binding["task_ids"]),
                }
                failures.append(failure)
                result.append(failure)
            except Exception as exc:
                failure = {
                    "state": "unavailable",
                    "reason": "dispatch_binding_failed",
                    "reason_category": type(exc).__name__,
                    "thread_id": binding["thread_id"],
                    "recipient": binding["recipient"],
                    "task_ids": list(binding["task_ids"]),
                }
                failures.append(failure)
                result.append(failure)
        if failures:
            return {
                "state": "partial" if had_success else failures[0]["state"],
                "results": result,
            }
        states = {row.get("state") for row in result if isinstance(row, dict)}
        state = "processed" if result else "idle"
        if "unknown" in states:
            state = "unknown"
        elif "queued" in states:
            state = "queued"
        return {"state": state, "results": result}

    def bindings(self) -> list[dict[str, Any]]:
        return _read(self.bindings_path)
