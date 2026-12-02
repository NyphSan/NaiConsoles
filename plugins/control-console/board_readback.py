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

    def read(self, workflow: Any, board_sync: Any, task_ids: Any = None) -> dict[str, Any]:
        if task_ids is not None:
            if (not isinstance(task_ids, list) or not task_ids or len(task_ids) > 100
                    or any(not isinstance(item, str) or not item.strip() or len(item) > 300 for item in task_ids)
                    or len(set(task_ids)) != len(task_ids)):
                return {"status": "invalid_request", "reason": "task_ids_invalid"}
            requested = [item.strip() for item in task_ids]
            if len(set(requested)) != len(requested):
                return {"status": "invalid_request", "reason": "task_ids_invalid"}
        else:
            requested = None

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

        try:
            status, headers, raw = self._http_get()
        except (OSError, socket.timeout, TimeoutError, http.client.HTTPException):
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
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return self._unavailable("board_response_invalid")
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return self._unavailable("board_response_invalid")
        cards = payload.get("progress_cards")
        if not isinstance(cards, list):
            return self._unavailable("board_response_invalid")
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
