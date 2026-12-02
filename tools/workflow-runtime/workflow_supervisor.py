"""Deterministic consumer for the existing Workflow SQLite handoff outbox.

The supervisor never creates tasks or state tables.  It only reserves current,
explicitly bound ready/result/blocked handoffs and calls an injected executor.
Delivery and execution evidence stay separate: transport success is recorded as
``queued`` while actual action is derived from callback event IDs verified
against the append-only Workflow event stream.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import os
from typing import Any, Callable, Iterable, Mapping


class SupervisorError(ValueError):
    """Raised when a binding or executor violates the supervisor contract."""


class Supervisor:
    """Consume pending outbox rows for an explicit actor/task binding set.

    ``executor(handoff, binding)`` must make one bounded transport attempt and
    return its receipt, including ``callback_event_ids`` when a bound dynamic
    tool actually wrote workflow events.  It is never called for an idle tick,
    a mismatched binding, or a handoff that another consumer already reserved.
    """

    _ROLE_KINDS = {"worker": {"ready"}, "owner": {"blocked", "result"}}
    _ACTION_KINDS = {"progress", "result", "blocked", "owner_analysis", "accepted", "result_rejected"}
    _RECEIPT_FIELDS = {
        "transport", "thread_id", "turn_id", "status", "turn_started_event",
        "tool_calls", "first_callback", "turn_completed", "usage_status",
        "backend_model", "callback_event_ids", "transport_unstarted", "unexpected_items",
        "needs_owner", "attention_reason",
    }

    def __init__(self, workflow: Any, bindings: Iterable[Mapping[str, Any]],
                 executor: Callable[[dict[str, Any], dict[str, Any]], Mapping[str, Any]],
                 *, dispatcher: str = "workflow-supervisor-v1", batch_limit: int = 100):
        if not callable(executor):
            raise SupervisorError("executor must be callable")
        if not isinstance(dispatcher, str) or not dispatcher.strip():
            raise SupervisorError("dispatcher must be a non-empty string")
        if type(batch_limit) is not int or not 1 <= batch_limit <= 500:
            raise SupervisorError("batch_limit must be in 1..500")
        self.workflow = workflow
        self.executor = executor
        self.dispatcher = dispatcher
        self.batch_limit = batch_limit
        self.bindings = self._normalize_bindings(bindings)

    @classmethod
    def _normalize_bindings(cls, bindings: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        if isinstance(bindings, (str, bytes, Mapping)):
            raise SupervisorError("bindings must be an iterable of binding objects")
        normalized: list[dict[str, Any]] = []
        if hasattr(bindings, "__len__") and len(bindings) > 200:  # type: ignore[arg-type]
            raise SupervisorError("bindings must contain at most 200 entries")
        seen: set[tuple[str, str, str]] = set()
        for raw in bindings:
            if not isinstance(raw, Mapping):
                raise SupervisorError("each binding must be an object")
            required = {"actor", "role", "task_ids", "scope_version", "authority_ref", "cwd"}
            missing = required - set(raw)
            if missing:
                raise SupervisorError(f"binding missing required fields: {', '.join(sorted(missing))}")
            actor, role = raw["actor"], raw["role"]
            if not isinstance(actor, str) or not actor.strip():
                raise SupervisorError("binding actor must be a non-empty string")
            if not isinstance(role, str) or role not in cls._ROLE_KINDS:
                raise SupervisorError("binding role must be worker or owner")
            scope = raw["scope_version"]
            if not isinstance(scope, str) or not scope.strip():
                raise SupervisorError("binding scope_version must be a non-empty string")
            task_ids = raw["task_ids"]
            if (not isinstance(task_ids, (list, tuple)) or not task_ids or len(task_ids) > 200
                    or any(not isinstance(task_id, str) or not task_id.strip() for task_id in task_ids)
                    or len(task_ids) != len(set(task_ids))):
                raise SupervisorError("binding task_ids must be a non-empty unique string list")
            authority_ref = raw["authority_ref"]
            cwd = raw["cwd"]
            if not isinstance(authority_ref, str) or not authority_ref.strip():
                raise SupervisorError("binding authority_ref must be a non-empty path")
            if not isinstance(cwd, str) or not cwd.strip():
                raise SupervisorError("binding cwd must be a non-empty path")
            key = (actor, role, scope)
            overlap = seen.intersection((actor, role, scope, task_id) for task_id in task_ids)
            if overlap:
                raise SupervisorError("duplicate actor/role/scope/task binding")
            seen.update((actor, role, scope, task_id) for task_id in task_ids)
            bound = deepcopy(dict(raw))
            bound["task_ids"] = list(task_ids)
            normalized.append(bound)
        return normalized

    @staticmethod
    def _normalized_path(value: str) -> str:
        text = str(value).removeprefix("\\\\?\\")
        return os.path.normcase(os.path.abspath(text))

    @classmethod
    def _binding_mismatch(cls, handoff: Mapping[str, Any], binding: Mapping[str, Any]) -> str | None:
        task_id = handoff.get("task_id")
        kind = handoff.get("kind")
        if task_id not in binding["task_ids"]:
            return "task_outside_binding"
        if handoff.get("recipient") != binding["actor"]:
            return "recipient_mismatch"
        if kind not in cls._ROLE_KINDS[binding["role"]]:
            return "role_kind_mismatch"
        if handoff.get("scope_version") != binding["scope_version"]:
            return "scope_version_mismatch"
        payload = handoff.get("payload")
        if not isinstance(payload, Mapping):
            return "payload_invalid"
        ref = payload.get("package_ref")
        if not isinstance(ref, str) or not ref.strip():
            return "package_ref_missing"
        source = ref.split("#", 1)[0]
        try:
            authority = Path(binding["authority_ref"]).resolve(strict=True)
            source_path = Path(source).resolve(strict=True)
            workdir = Path(binding["cwd"]).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return "authority_or_cwd_missing"
        if not authority.is_file() or not workdir.is_dir():
            return "authority_or_cwd_type_mismatch"
        if cls._normalized_path(str(authority)) != cls._normalized_path(str(source_path)):
            return "package_authority_mismatch"
        return None

    @classmethod
    def _matches_binding(cls, handoff: Mapping[str, Any], binding: Mapping[str, Any]) -> bool:
        return cls._binding_mismatch(handoff, binding) is None

    @classmethod
    def _executor_binding(cls, binding: Mapping[str, Any], handoff: Mapping[str, Any]) -> dict[str, Any]:
        result = deepcopy(dict(binding))
        result["task_id"] = handoff["task_id"]
        result["generation"] = handoff["generation"]
        # The model/native adapter receives only exact binding data, never a
        # Workflow claim token or a caller-supplied transport credential.
        for key in tuple(result):
            lowered = key.casefold()
            if "claim_token" in lowered or lowered in {"token", "access_token", "refresh_token"}:
                result.pop(key, None)
        return result

    @classmethod
    def _public_receipt(cls, receipt: Mapping[str, Any]) -> dict[str, Any]:
        clean = {key: deepcopy(receipt[key]) for key in cls._RECEIPT_FIELDS if key in receipt}
        ids = clean.get("callback_event_ids", [])
        if not isinstance(ids, (list, tuple)) or any(not isinstance(value, str) or not value for value in ids):
            clean["callback_event_ids"] = []
            clean["callback_event_ids_invalid"] = True
        else:
            clean["callback_event_ids"] = list(dict.fromkeys(ids))
        return clean

    def _verified_events(self, handoff: Mapping[str, Any], binding: Mapping[str, Any],
                         receipt: Mapping[str, Any]) -> list[dict[str, Any]]:
        callback_ids = set(receipt.get("callback_event_ids", []))
        if not callback_ids:
            return []
        events = self.workflow.list_task_events(
            handoff["task_id"], after_event_id=handoff["event_id"], limit=500)
        return [event for event in events
                if event.get("event_id") in callback_ids
                and event.get("task_id") == handoff["task_id"]
                and event.get("generation") == handoff.get("generation")
                and event.get("actor") == binding["actor"]]

    def _invoke_one(self, handoff: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
        handoff_id = handoff["handoff_id"]
        reserved = self.workflow.reserve_handoff(handoff_id, self.dispatcher)
        if not reserved.get("reserved"):
            return {"handoff_id": handoff_id, "state": reserved.get("state"),
                    "executed": False, "reason": reserved.get("reason", "not_reserved")}
        actual = reserved.get("handoff")
        if not isinstance(actual, Mapping) or not self._matches_binding(actual, binding):
            saved = self.workflow.record_handoff(handoff_id, self.dispatcher, "failed", {
                "transport": "not_called", "transport_unstarted": True,
                "reason": "reserved_handoff_binding_changed",
                "execution_verified": False,
            })
            return {"handoff_id": handoff_id, "state": saved.get("state", "failed"),
                    "executed": False, "reason": "reserved_handoff_binding_changed"}
        try:
            raw_receipt = self.executor(dict(actual), self._executor_binding(binding, actual))
            if not isinstance(raw_receipt, Mapping):
                raise SupervisorError("executor must return a receipt object")
            receipt = self._public_receipt(raw_receipt)
            if receipt.get("callback_event_ids_invalid"):
                receipt["callback_event_ids"] = []
            verified = self._verified_events(actual, binding, receipt)
            event_ids = {event["event_id"] for event in verified}
            receipt["verified_callback_event_ids"] = sorted(event_ids)
            event_kinds = sorted({event["kind"] for event in verified})
            receipt["verified_event_kinds"] = event_kinds
            if actual["kind"] == "ready":
                action_kinds = {"progress", "result", "blocked"}
            elif actual["kind"] == "blocked":
                action_kinds = {"owner_analysis"}
            else:
                action_kinds = {"accepted", "result_rejected", "owner_analysis"}
            receipt["execution_confirmed"] = any(kind in event_kinds for kind in action_kinds)
            receipt["started_confirmed"] = "started" in event_kinds
            receipt["effective_progress"] = receipt["execution_confirmed"]
            turn_completed = receipt.get("turn_completed") is True
            status = receipt.get("status")
            if turn_completed and status == "completed" and receipt["execution_confirmed"]:
                outcome = "queued"
            elif turn_completed and status == "completed":
                # Delivery completion without a role action must not disappear
                # into queued: retain a reconcilable, visible owner-attention row.
                outcome = "unknown"
                receipt["attention_reason"] = "completed_without_verified_role_action"
                receipt["needs_owner"] = True
            elif receipt.get("transport_unstarted") is True and not verified and not receipt.get("first_callback"):
                outcome = "failed"
            else:
                outcome = "unknown"
        except Exception as exc:
            # Once reserved, an exception cannot prove that transport or a tool
            # callback had no side effect. Persist uncertainty and never retry.
            receipt = {"transport": "executor", "status": "exception",
                       "error_category": type(exc).__name__, "execution_confirmed": False,
                       "effective_progress": False, "callback_event_ids": [],
                       "verified_callback_event_ids": [], "verified_event_kinds": []}
            outcome = "unknown"
        receipt.update({"handoff_id": handoff_id, "handoff_kind": actual.get("kind"),
                        "task_id": actual.get("task_id"), "generation": actual.get("generation"),
                        "scope_version": actual.get("scope_version")})
        saved = self.workflow.record_handoff(handoff_id, self.dispatcher, outcome, receipt)
        return {"handoff_id": handoff_id, "task_id": actual.get("task_id"),
                "kind": actual.get("kind"), "state": saved.get("state", outcome),
                "execution_confirmed": bool(receipt.get("execution_confirmed")),
                "started_confirmed": bool(receipt.get("started_confirmed")),
                "effective_progress": bool(receipt.get("effective_progress")),
                "verified_event_kinds": receipt.get("verified_event_kinds", []),
                "turn_status": receipt.get("status"), "outcome": outcome,
                "needs_owner": bool(receipt.get("needs_owner", outcome == "unknown")),
                "attention_reason": receipt.get("attention_reason")}

    def tick(self) -> dict[str, Any]:
        """Consume at most one bounded snapshot of currently pending handoffs."""
        candidates: list[tuple[dict[str, Any], dict[str, Any]]] = []
        deferred: list[dict[str, str]] = []
        for binding in self.bindings:
            rows = self.workflow.list_handoffs(
                state="pending", recipient=binding["actor"],
                task_ids=binding["task_ids"], limit=self.batch_limit, current_only=True)
            for handoff in rows:
                mismatch = self._binding_mismatch(handoff, binding)
                if mismatch is None:
                    candidates.append((handoff, binding))
                else:
                    deferred.append({"handoff_id": handoff.get("handoff_id", ""),
                                     "task_id": handoff.get("task_id") or "",
                                     "reason": mismatch})
        candidates.sort(key=lambda pair: (pair[0].get("created_at", 0), pair[0].get("handoff_id", "")))
        candidates = candidates[:self.batch_limit]
        results = [self._invoke_one(handoff, binding) for handoff, binding in candidates]
        return {"idle": not results, "executor_calls": sum(1 for item in results if item.get("outcome") is not None),
                "processed": results, "deferred": deferred}

    def run_until_idle(self, *, max_calls: int = 100) -> dict[str, Any]:
        """Drain newly created in-scope handoffs with a hard executor-call cap.

        ``sending`` and ``unknown`` rows are never queried or replayed.  The cap
        bounds chains of newly produced result/blocked/dependency handoffs.
        """
        if type(max_calls) is not int or max_calls < 1:
            raise SupervisorError("max_calls must be a positive integer")
        calls = 0
        ticks: list[dict[str, Any]] = []
        while calls < max_calls:
            remaining = max_calls - calls
            prior_limit = self.batch_limit
            self.batch_limit = min(prior_limit, remaining)
            try:
                result = self.tick()
            finally:
                self.batch_limit = prior_limit
            ticks.append(result)
            calls += result["executor_calls"]
            if result["idle"]:
                return {"idle": True, "executor_calls": calls, "ticks": ticks}
        return {"idle": False, "executor_calls": calls, "limit_reached": True, "ticks": ticks}

