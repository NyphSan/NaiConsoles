"""Read the fixed local shared-board API and expose only configured task cards."""
from __future__ import annotations

import http.client
import json
import os
import socket
from typing import Any, Callable
from urllib.parse import urlparse


BOARD_DEFAULT_URL = "http://127.0.0.1:8768/api/progress"
BOARD_PATH = "/api/board"
BOARD_TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class BoardReadback:
    def __init__(self, http_get: Callable[[], tuple[int, dict[str, str], bytes]] | None = None):
        # The injectable transport is an in-process test seam; callers cannot
        # supply a URL, host, port, or path through the MCP surface.
        self._http_get = http_get or self._fixed_http_get

    @staticmethod
    def _fixed_http_get() -> tuple[int, dict[str, str], bytes]:
        parsed = urlparse(os.environ.get("NAICONSOLES_BOARD_URL", BOARD_DEFAULT_URL))
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("board_url_must_be_loopback_http")
        connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=BOARD_TIMEOUT_SECONDS)
        try:
            connection.request("GET", BOARD_PATH, headers={"Accept": "application/json"})
            response = connection.getresponse()
            headers = {key.lower(): value for key, value in response.getheaders()}
            length = headers.get("content-length")
            if length is not None:
                try:
                    if int(length) < 0 or int(length) > MAX_RESPONSE_BYTES:
                        return response.status, headers, b""
                except ValueError:
                    return response.status, headers, b""
            body = response.read(MAX_RESPONSE_BYTES + 1)
            return response.status, headers, body
        finally:
            connection.close()

    @staticmethod
    def _unavailable(reason: str) -> dict[str, Any]:
        return {"status": "readback_unavailable", "reason": reason}

    @staticmethod
    def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    def _snapshot(self) -> dict[str, Any]:
        try:
            status, headers, raw = self._http_get()
        except (OSError, socket.timeout, TimeoutError, http.client.HTTPException, ValueError):
            return self._unavailable("board_service_unavailable")
        if status != 200:
            return self._unavailable("board_http_unavailable")
        if not isinstance(raw, bytes) or len(raw) > MAX_RESPONSE_BYTES:
            return self._unavailable("board_response_too_large")
        try:
            declared_length = headers.get("content-length")
            if declared_length is not None:
                declared = int(declared_length)
                if declared < 0:
                    return self._unavailable("board_response_invalid")
                if declared > MAX_RESPONSE_BYTES:
                    return self._unavailable("board_response_too_large")
        except (TypeError, ValueError):
            return self._unavailable("board_response_invalid")
        content_type = headers.get("content-type", "").lower()
        if content_type and "application/json" not in content_type:
            return self._unavailable("board_response_invalid")
        try:
            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=self._unique_object)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
            return self._unavailable("board_response_invalid")
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return self._unavailable("board_response_invalid")
        cards = payload.get("progress_cards")
        if not isinstance(cards, list):
            return self._unavailable("board_response_invalid")
        return {"cards": cards}

    @staticmethod
    def _requested_ids(task_ids: Any) -> list[str] | None:
        if (not isinstance(task_ids, list) or not 1 <= len(task_ids) <= 100
                or any(not isinstance(x, str) or not x.strip() or len(x) > 300 for x in task_ids)):
            return None
        ids = [x.strip() for x in task_ids]
        return ids if len(set(ids)) == len(ids) else None

    @staticmethod
    def _compare(cards: list, key: tuple, current: dict) -> dict[str, Any]:
        reports = [c for c in cards if isinstance(c, dict)
                   and (c.get("role"), c.get("thread_id")) == key]
        if len(reports) != 1:
            return {"state": "ambiguous" if reports else "missing"}
        report = reports[0]
        if not isinstance(report.get("tasks"), list) or not isinstance(report.get("report_id"), str):
            return {"state": "unavailable"}
        rows = [t for t in report["tasks"] if isinstance(t, dict) and t.get("id") == current["task_id"]]
        if len(rows) != 1:
            return {"state": "ambiguous" if rows else "missing"}
        row = rows[0]
        # A narrow report may omit a task whose last published fields still agree.
        # Expose only known reason codes, never values supplied by the board.
        omitted = row.get("stale_in_latest_report", False)
        invalid = type(omitted) is not bool
        differences = []
        if invalid:
            differences.append("invalid_coverage")
        elif omitted:
            differences.append("not_in_latest_report")
        for field, expected, kind in (
            ("workflow_status", current["status"], str),
            ("scope_version", current["scope_version"], str),
            ("package_generation", current["package_generation"], int),
        ):
            shown = row.get(field)
            if type(shown) is not kind or (kind is str and not shown.strip()):
                invalid = True
                differences.append("invalid_" + field)
            elif shown != expected:
                differences.append(field)
        if not differences:
            return {"state": "matched"}
        state = "unverified" if invalid and omitted is not True else "stale"
        return {"state": state, "differences": differences}

    def overview(self, workflow: Any, board_sync: Any, task_ids: Any) -> dict[str, Any]:
        """Compare exact tasks using one snapshot. No role-wide report or write authority."""
        ids = self._requested_ids(task_ids)
        if ids is None:
            return {"status": "invalid_request", "reason": "task_ids_invalid"}
        matches = {tid: [] for tid in ids}
        try:
            for binding in board_sync.configured_bindings():
                for task in binding["tasks"]:
                    if task["task_id"] in matches:
                        matches[task["task_id"]].append(binding)
            roles = board_sync._roles() if any(matches.values()) else {}
        except Exception:
            return self._unavailable("binding_unavailable")

        items, checked, snapshot = [], {}, None
        for tid, candidates in matches.items():
            item = {"task_id": tid, "state": "unbound"}
            items.append(item)
            if len(candidates) != 1:
                if candidates:
                    item["state"] = "ambiguous"
                continue
            binding = candidates[0]
            key = (binding["role"], binding["thread_id"])
            if key not in roles:
                continue
            if key not in checked:
                try:
                    _, invalid, actual = board_sync._verified_tasks(workflow, binding)
                    checked[key] = {} if invalid else actual
                except Exception:
                    checked[key] = None
            group = checked[key]
            if group is None:
                item["state"] = "unavailable"
                continue
            if tid not in group:
                continue
            current = group[tid]
            # A group can be verified for reading without granting a joint publisher.
            item.update(workflow_status=current["status"], scope_version=current["scope_version"],
                        package_generation=current["package_generation"],
                        mixed_acceptors=len({t["acceptor"] for t in binding["tasks"]}) > 1)
            if snapshot is None:
                snapshot = self._snapshot()
            if "cards" not in snapshot:
                item.update(state="unavailable", reason=snapshot["reason"])
            else:
                item.update(self._compare(snapshot["cards"], key, current))
        complete = all(x["state"] == "matched" for x in items)
        return {"status": "ok" if complete else "partial", "items": items}

    def read(self, workflow: Any, board_sync: Any, task_ids: Any = None) -> dict[str, Any]:
        requested = self._requested_ids(task_ids)
        if task_ids is not None and requested is None:
            return {"status": "invalid_request", "reason": "task_ids_invalid"}

        try:
            configured = board_sync.configured_bindings()
            if not configured:
                return {"status": "unconfigured", "reason": "board_allowlist_empty"}
            valid_bindings, _ = board_sync._matching_bindings(workflow)
        except Exception:
            return self._unavailable("binding_unavailable")
        candidates = []
        for binding in valid_bindings:
            full = next((item for item in configured if item["role"] == binding["role"]
                         and item["thread_id"] == binding["thread_id"]), None)
            if full is None:
                continue
            allowed_ids = [item["task_id"] for item in full["tasks"]]
            valid_ids = [item["task_id"] for item in binding["tasks"]]
            if set(valid_ids) != set(allowed_ids):
                continue
            if requested is None or set(requested).issubset(allowed_ids):
                candidates.append((binding, allowed_ids))
        if len(candidates) != 1:
            return {"status": "scope_unavailable", "reason": "binding_ambiguous_or_task_unbound"}
        binding, allowed_ids = candidates[0]
        selected_ids = requested if requested is not None else allowed_ids

        snapshot = self._snapshot()
        if "cards" not in snapshot:
            return snapshot
        cards = snapshot["cards"]
        matching = [card for card in cards if isinstance(card, dict)
                    and card.get("role") == binding["role"]
                    and card.get("thread_id") == binding["thread_id"]]
        if not matching:
            return {"status": "readback_not_published", "role": binding["role"],
                    "thread_id": binding["thread_id"], "task_ids": selected_ids}
        if len(matching) != 1:
            return self._unavailable("board_response_ambiguous")

        card = matching[0]
        tasks = card.get("tasks")
        if not isinstance(tasks, list) or not isinstance(card.get("report_id"), str):
            return self._unavailable("board_response_invalid")
        selected = [row for row in tasks if isinstance(row, dict) and row.get("id") in selected_ids]
        # A response that omits a requested task is still a genuine, scoped
        # readback; preserve that distinction instead of borrowing another role.
        returned_ids = {row["id"] for row in selected}
        result_card = {key: card.get(key) for key in
                       ("role", "thread_id", "report_id", "reported_at", "received_at", "coverage_note", "source_class")}
        result_card["tasks"] = selected
        return {"status": "readback_ok", "card": result_card,
                "requested_task_ids": selected_ids,
                "missing_task_ids": [item for item in selected_ids if item not in returned_ids]}
