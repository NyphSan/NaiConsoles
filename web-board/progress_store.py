"""Validated, append-only role progress reports for the local shared board."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
VAR_ROOT = ROOT.parent / "var" / "board"
CONFIG_PATH = VAR_ROOT / "roles.json"
PROGRESS_ROOT = VAR_ROOT / "progress"
REPORTS_ROOT = PROGRESS_ROOT / "reports"
STATE_PATH = PROGRESS_ROOT / "current.json"
LOCK_PATH = PROGRESS_ROOT / ".store.lock"

TASK_STATES = {"待开始", "进行中", "已完成", "等待条件", "已暂停", "有问题", "未知"}
ACCEPTANCE_STATES = {"未验收", "部分验收", "已验收", "不适用", "未知"}
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
MAX_TASKS = 500
MAX_STRING = 20_000
_thread_lock = threading.RLock()


class ValidationError(ValueError):
    pass


class IdentityError(PermissionError):
    pass


class ConflictError(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _string(value: Any, name: str, *, required: bool = False, limit: int = MAX_STRING) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} must be a string")
    value = value.strip()
    if required and not value:
        raise ValidationError(f"{name} must not be empty")
    if len(value) > limit:
        raise ValidationError(f"{name} exceeds {limit} characters")
    return value


def _json_value(value: Any, name: str, depth: int = 0) -> Any:
    if depth > 12:
        raise ValidationError(f"{name} is nested too deeply")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _string(value, name)
    if isinstance(value, list):
        if len(value) > 2000:
            raise ValidationError(f"{name} has too many items")
        return [_json_value(item, name, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 200:
            raise ValidationError(f"{name} has too many fields")
        out = {}
        for key, item in value.items():
            out[_string(key, f"{name} key", required=True, limit=200)] = _json_value(item, name, depth + 1)
        return out
    raise ValidationError(f"{name} contains a non-JSON value")


def _evidence_list(value: Any, name: str) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [_string(value, name)]
    if not isinstance(value, list):
        raise ValidationError(f"{name} must be a list")
    out = []
    for i, item in enumerate(value):
        if isinstance(item, str):
            out.append(_string(item, f"{name}[{i}]"))
        elif isinstance(item, dict):
            out.append(_json_value(item, f"{name}[{i}]"))
        else:
            raise ValidationError(f"{name}[{i}] must be a string or object")
    return out


def _normalize_acceptance(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        note = _string(value, "acceptance")
        return {"state": "未验收", "scope": note, "acceptor": "未知", "evidence": []}
    if not isinstance(value, dict):
        raise ValidationError("acceptance must be a string or object")
    state = _string(value.get("state", "未知"), "acceptance.state", required=True, limit=40)
    if state not in ACCEPTANCE_STATES:
        raise ValidationError("acceptance.state is invalid")
    scope = _string(value.get("scope", ""), "acceptance.scope")
    acceptor = _string(value.get("acceptor", "未知"), "acceptance.acceptor", limit=500)
    evidence = _evidence_list(value.get("evidence", []), "acceptance.evidence")
    result = {"state": state, "scope": scope, "acceptor": acceptor, "evidence": evidence}
    for key, item in value.items():
        if key not in result:
            result[_string(key, "acceptance extra key", required=True, limit=200)] = _json_value(item, f"acceptance.{key}")
    return result


def normalize_report(payload: Any, raw_size: int | None = None) -> dict[str, Any]:
    if raw_size is not None and raw_size > MAX_PAYLOAD_BYTES:
        raise ValidationError("payload exceeds 2 MiB")
    if not isinstance(payload, dict):
        raise ValidationError("report must be a JSON object")
    if payload.get("schema_version") != 1:
        raise ValidationError("schema_version must be 1")
    source_class = payload.get("source_class")
    if source_class not in (None, "role_self_report", "board_review"):
        raise ValidationError("unknown report source_class")
    role = _string(payload.get("role"), "role", required=True, limit=300)
    thread_id = _string(payload.get("thread_id"), "thread_id", required=True, limit=200)
    report_id = _string(payload.get("report_id"), "report_id", required=True, limit=300)
    reported_at = _string(payload.get("reported_at"), "reported_at", required=True, limit=100)
    try:
        parsed_reported_at = datetime.fromisoformat(reported_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("reported_at must be an ISO-8601 timestamp") from exc
    if parsed_reported_at.tzinfo is None or parsed_reported_at.utcoffset() is None:
        raise ValidationError("reported_at must include a timezone")
    tasks = payload.get("tasks")
    if not isinstance(tasks, list):
        raise ValidationError("tasks must be a list")
    if len(tasks) > MAX_TASKS:
        raise ValidationError("tasks must contain at most 500 items")
    coverage_note = _string(payload.get("coverage_note", ""), "coverage_note")
    if not tasks and not coverage_note:
        raise ValidationError("coverage_note is required when tasks is empty")

    normalized_tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    known = {"id", "title", "state", "acceptance", "goal", "progress", "dependencies", "blocker", "next", "evidence"}
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValidationError(f"tasks[{index}] must be an object")
        task_id = _string(task.get("id"), f"tasks[{index}].id", required=True, limit=300)
        if task_id in seen:
            raise ValidationError(f"duplicate task id: {task_id}")
        seen.add(task_id)
        state = _string(task.get("state", "未知"), f"tasks[{index}].state", required=True, limit=40)
        if state not in TASK_STATES:
            raise ValidationError(f"tasks[{index}].state is invalid")
        dependencies = task.get("dependencies", [])
        if isinstance(dependencies, str):
            dependencies = [dependencies]
        if not isinstance(dependencies, list):
            raise ValidationError(f"tasks[{index}].dependencies must be a list or string")
        dependencies = [_string(v, f"tasks[{index}].dependencies", limit=1000) for v in dependencies]
        evidence = task.get("evidence", [])
        if not isinstance(evidence, list):
            raise ValidationError(f"tasks[{index}].evidence must be a list")
        normalized_evidence = []
        for ei, item in enumerate(evidence):
            if not isinstance(item, dict):
                raise ValidationError(f"tasks[{index}].evidence[{ei}] must be an object")
            label = _string(item.get("label", ""), f"tasks[{index}].evidence[{ei}].label", limit=1000)
            path = _string(item.get("path", ""), f"tasks[{index}].evidence[{ei}].path", limit=4000)
            entry = {"label": label, "path": path}
            for key, val in item.items():
                if key not in entry:
                    entry[_string(key, "evidence extra key", required=True, limit=200)] = _json_value(val, f"evidence.{key}")
            normalized_evidence.append(entry)

        item = {
            "id": task_id,
            "title": _string(task.get("title", task_id), f"tasks[{index}].title", limit=2000),
            "state": state,
            "acceptance": _normalize_acceptance(task.get("acceptance", "")),
            "goal": _string(task.get("goal", ""), f"tasks[{index}].goal"),
            "progress": _string(task.get("progress", ""), f"tasks[{index}].progress"),
            "dependencies": dependencies,
            "blocker": _string(task.get("blocker", ""), f"tasks[{index}].blocker"),
            "next": _string(task.get("next", ""), f"tasks[{index}].next"),
            "evidence": normalized_evidence,
        }
        for key, val in task.items():
            if key not in known:
                item[_string(key, f"tasks[{index}] extra key", required=True, limit=200)] = _json_value(val, f"tasks[{index}].{key}")
        normalized_tasks.append(item)

    normalized = {
        "schema_version": 1,
        "role": role,
        "thread_id": thread_id,
        "report_id": report_id,
        "reported_at": reported_at,
        "coverage_note": coverage_note,
        "tasks": normalized_tasks,
    }
    if source_class == "board_review":
        if not normalized_tasks:
            raise ValidationError("board_review requires at least one reviewed task")
        for index, task in enumerate(normalized_tasks):
            reviewed_report_id = _string(task.get("reviewed_report_id"), f"tasks[{index}].reviewed_report_id", required=True, limit=300)
            task["reviewed_report_id"] = reviewed_report_id
        normalized["source_class"] = source_class
    return normalized


def load_roles(path: Path | None = None, *, include_retired=False, reject_desktop_thread=None) -> list[dict[str, Any]]:
    source = path or CONFIG_PATH
    if not source.exists():
        return []
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError("var/board/roles.json is unavailable or invalid") from exc
    if not isinstance(data, list):
        raise ValidationError("var/board/roles.json must be a list")
    roles = []
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get("role"), str) or not isinstance(row.get("thread_id"), str):
            raise ValidationError("roles.json entries require role and thread_id strings")
        if reject_desktop_thread==row["thread_id"] and "desktop_tasks" in row:
            raise IdentityError("Desktop role requires confirmed local import")
        identity = {"role": row["role"], "thread_id": row["thread_id"]}
        if include_retired:
            retired = row.get("desktop_retired", [])
            if not isinstance(retired,list) or not all(isinstance(key,str) for key in retired):
                raise ValidationError("Invalid retired task list")
            identity["desktop_retired"] = set(retired)
        roles.append(identity)
    return roles


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class _FileLock:
    def __enter__(self):
        PROGRESS_ROOT.mkdir(parents=True, exist_ok=True)
        _thread_lock.acquire()
        self.file = open(LOCK_PATH, "a+b")
        self.file.seek(0, os.SEEK_END)
        if self.file.tell() == 0:
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        try:
            self.file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            _thread_lock.release()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _read_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {"schema_version": 1, "reports": {}, "role_latest": {}, "tasks": {}}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("progress state is unreadable") from exc
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise RuntimeError("progress state has an unsupported format")
    return data


def _report_path(report_id: str) -> Path:
    return REPORTS_ROOT / (hashlib.sha256(report_id.encode("utf-8")).hexdigest() + ".json")


def submit_report(payload: Any, raw_size: int | None = None, *, desktop_audit=None) -> dict[str, Any]:
    report = normalize_report(payload, raw_size)
    roles = load_roles(reject_desktop_thread=report["thread_id"] if desktop_audit is None else None)
    if not any(item["role"] == report["role"] and item["thread_id"] == report["thread_id"] for item in roles):
        raise IdentityError("role and thread_id do not match var/board/roles.json")
    body = _canonical(report)
    path = _report_path(report["report_id"])
    with _FileLock():
        recovered_received_at = None
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError("stored report is unreadable") from exc
            comparable = dict(existing)
            comparable.pop("received_at", None)
            if _canonical(comparable) != body:
                raise ConflictError("report_id already exists with a different payload")
            state = _read_state()
            latest = state.get("reports", {}).get(report["report_id"], {})
            if latest:
                return {"ok": True, "idempotent": True, "report_id": report["report_id"], "role": report["role"], "thread_id": report["thread_id"], "received_at": latest.get("received_at", existing.get("received_at", "")), "task_count": len(report["tasks"])}
            recovered_received_at = existing.get("received_at")
        else:
            state = _read_state()
        identity_key = report["thread_id"] + ":" + report["role"]
        if report.get("source_class") == "board_review":
            tasks_map = state.setdefault("tasks", {})
            report_records = state.get("reports", {})
            updates = []
            for reviewed in report["tasks"]:
                key = report["thread_id"] + ":" + reviewed["id"]
                current = tasks_map.get(key)
                expected_report_id = reviewed["reviewed_report_id"]
                source_report = report_records.get(expected_report_id, {})
                if (not current or current.get("role") != report["role"] or current.get("thread_id") != report["thread_id"]
                        or current.get("report_id") != expected_report_id
                        or source_report.get("role") != report["role"] or source_report.get("thread_id") != report["thread_id"]):
                    raise ConflictError(f"task {reviewed['id']} no longer matches reviewed_report_id")
                updates.append((key, current, reviewed))
            received_at = recovered_received_at or _utc_now()
            if not path.exists():
                _atomic_json(path, dict(report, received_at=received_at))
            state.setdefault("reports", {})[report["report_id"]] = {"role": report["role"], "thread_id": report["thread_id"], "reported_at": report["reported_at"], "received_at": received_at, "coverage_note": report["coverage_note"], "task_count": len(report["tasks"]), "source_class": "board_review"}
            for key, current, reviewed in updates:
                tasks_map[key] = dict(reviewed, role=report["role"], thread_id=report["thread_id"], report_id=report["report_id"], reviewed_report_id=reviewed["reviewed_report_id"], reported_at=report["reported_at"], source_class="board_review", received_at=received_at, coverage_note=report["coverage_note"], stale_in_latest_report=current.get("stale_in_latest_report", False))
            _atomic_json(STATE_PATH, state)
            return {"ok": True, "idempotent": False, "report_id": report["report_id"], "role": report["role"], "thread_id": report["thread_id"], "received_at": received_at, "task_count": len(report["tasks"])}
        previous_id = state.get("role_latest", {}).get(identity_key)
        previous = state.get("reports", {}).get(previous_id, {}) if previous_id else {}
        current_at = datetime.fromisoformat(report["reported_at"].replace("Z", "+00:00"))
        for incoming in report["tasks"]:
            prior_task = state.get("tasks", {}).get(report["thread_id"] + ":" + incoming["id"], {})
            if prior_task.get("source_class") == "board_review" and current_at < datetime.fromisoformat(prior_task["reported_at"].replace("Z", "+00:00")):
                raise ConflictError("report predates the latest review of this task")
        if previous.get("reported_at"):
            previous_at = datetime.fromisoformat(previous["reported_at"].replace("Z", "+00:00"))
            if current_at < previous_at:
                raise ConflictError("reported_at is older than the latest report for this role")
        if desktop_audit is not None:
            ids = {t["id"] for t in report["tasks"]}
            retired = set(desktop_audit.get("retired",[]))
            for task in state.get("tasks",{}).values():
                if task.get("id") in retired and task.get("role")==report["role"]:
                    prior = state.get("reports",{}).get(task.get("report_id"),{}).get("local_import",{})
                    if prior.get("actor")==desktop_audit["actor"]:
                        continue
                if task.get("thread_id")==report["thread_id"] and (
                    task.get("role")!=report["role"] or task.get("id") not in ids):
                    raise ConflictError("岗位已有其他任务，整份导入会影响未授权记录")
        received_at = recovered_received_at or _utc_now()
        if not path.exists():
            # The report file is immutable; the projection is replaced atomically.
            _atomic_json(path, dict(report, received_at=received_at))
        state.setdefault("reports", {})[report["report_id"]] = {"role": report["role"], "thread_id": report["thread_id"], "reported_at": report["reported_at"], "received_at": received_at, "coverage_note": report["coverage_note"], "task_count": len(report["tasks"]), "source_class": "role_self_report"}
        if desktop_audit is not None:
            state["reports"][report["report_id"]]["local_import"] = desktop_audit
        state.setdefault("role_latest", {})[identity_key] = report["report_id"]
        tasks_map = state.setdefault("tasks", {})
        present = {task["id"] for task in report["tasks"]}
        for key, task in list(tasks_map.items()):
            if task.get("thread_id") == report["thread_id"] and task.get("role") == report["role"]:
                task["stale_in_latest_report"] = task.get("id") not in present
        for task in report["tasks"]:
            key = report["thread_id"] + ":" + task["id"]
            tasks_map[key] = dict(task, role=report["role"], thread_id=report["thread_id"], report_id=report["report_id"], reported_at=report["reported_at"], source_class="role_self_report", received_at=received_at, stale_in_latest_report=False)
        _atomic_json(STATE_PATH, state)
    return {"ok": True, "idempotent": False, "report_id": report["report_id"], "role": report["role"], "thread_id": report["thread_id"], "received_at": received_at, "task_count": len(report["tasks"])}


def import_inbox_reports(roles: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Import fixed role-named inbox files once, only when explicitly called."""
    roles = roles if roles is not None else load_roles()
    root = VAR_ROOT.resolve()
    inbox_root = (VAR_ROOT / "inbox").resolve(strict=False)
    if not inbox_root.is_relative_to(root):
        raise ValidationError("inbox directory resolves outside the board root")
    results = []
    for identity in roles:
        role, thread_id = identity["role"], identity["thread_id"]
        result: dict[str, Any] = {"role": role}
        try:
            candidate = (inbox_root / f"{role}.json").resolve(strict=False)
            if not candidate.is_relative_to(inbox_root):
                raise ValidationError("fixed inbox file resolves outside inbox")
            if not candidate.exists():
                result["state"] = "missing"
                results.append(result)
                continue
            candidate = candidate.resolve(strict=True)
            if not candidate.is_relative_to(inbox_root) or not candidate.is_file():
                raise ValidationError("fixed inbox file is not a regular file inside inbox")
            raw = candidate.read_bytes()
            if len(raw) > MAX_PAYLOAD_BYTES:
                raise ValidationError("inbox report exceeds 2 MiB")
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError(f"inbox report is not valid UTF-8 JSON: {exc}") from exc
            if not isinstance(payload, dict) or payload.get("role") != role or payload.get("thread_id") != thread_id:
                raise IdentityError("report role/thread_id does not match this inbox manifest entry")
            report_id = payload.get("report_id")
            if isinstance(report_id, str):
                result["report_id"] = report_id
            submitted = submit_report(payload, raw_size=len(raw))
            result["state"] = "idempotent" if submitted["idempotent"] else "imported"
            result["report_id"] = submitted["report_id"]
            result["task_count"] = submitted["task_count"]
        except ConflictError as exc:
            result["state"] = "error"
            result["error"] = f"HTTP 409 Conflict: {exc}"
        except IdentityError as exc:
            result["state"] = "error"
            result["error"] = f"HTTP 403 Identity: {exc}"
        except ValidationError as exc:
            result["state"] = "error"
            result["error"] = f"HTTP 400 Invalid report: {exc}"
        except OSError as exc:
            result["state"] = "error"
            result["error"] = f"I/O error: {exc}"
        except Exception as exc:
            result["state"] = "error"
            result["error"] = f"Import error: {type(exc).__name__}: {exc}"
        results.append(result)
    counts = {state: sum(row.get("state") == state for row in results) for state in ("imported", "idempotent", "missing", "error")}
    return {"ok": True, "counts": counts, "results": results}


def board_progress(roles: list[dict[str, str]] | None = None) -> dict[str, Any]:
    roles = roles if roles is not None else load_roles()
    with _FileLock():
        state = _read_state()
    reports = state.get("reports", {})
    latest_by_identity = state.get("role_latest", {})
    task_map = state.get("tasks", {})
    active_identities = {(row["role"], row["thread_id"]) for row in roles}
    coverage = []
    progress_cards = []
    for identity in roles:
        role, thread_id = identity["role"], identity["thread_id"]
        key = thread_id + ":" + role
        report_id = latest_by_identity.get(key)
        report_meta = reports.get(report_id, {}) if report_id else {}
        tasks = [task for task in task_map.values() if task.get("role") == role and task.get("thread_id") == thread_id]
        tasks.sort(key=lambda row: row.get("id", ""))
        state_name = "reported" if report_id else "not_reported"
        source_class = report_meta.get("source_class", "role_self_report")
        row = {"role": role, "thread_id": thread_id, "state": state_name, "task_count": len(tasks), "report_id": report_id, "reported_at": report_meta.get("reported_at"), "received_at": report_meta.get("received_at"), "coverage_note": report_meta.get("coverage_note", ""), "source_class": source_class}
        coverage.append(row)
        if report_id:
            progress_cards.append({"role": role, "thread_id": thread_id, "report_id": report_id, "reported_at": report_meta.get("reported_at"), "received_at": report_meta.get("received_at"), "coverage_note": report_meta.get("coverage_note", ""), "source_class": source_class, "tasks": tasks})
    historical_records = []
    historical_keys: set[tuple[str, str]] = set()
    bound_keys = {(task.get("role", ""), task.get("id", "")) for card in progress_cards for task in card["tasks"]}
    for task in task_map.values():
        task.pop("acceptance_review", None)
        if task.get("source_class") != "board_review":
            task.pop("handoff", None)
        identity = (task.get("role", ""), task.get("thread_id", ""))
        if identity in active_identities:
            continue
        historical_records.append(dict(task, history_kind="legacy_identity_record", history_read_only=True))
        historical_keys.add((task.get("role", ""), task.get("id", "")))
    historical_records.sort(key=lambda row: (row.get("role", ""), row.get("id", ""), row.get("thread_id", "")))
    acceptance_reviews = _validated_acceptance_reviews(task_map, reports)
    for report in progress_cards:
        for task in report["tasks"]:
            if task.get("source_class") != "board_review":
                task.pop("handoff", None)
            review = acceptance_reviews.get((task.get("role", ""), task.get("thread_id", ""), task.get("id", "")))
            if review and _acceptance_signature(task.get("acceptance", {})) == review["acceptance_signature"]:
                task["acceptance_review"] = {key: review[key] for key in ("state", "report_id", "reported_at", "received_at", "acceptor", "scope", "evidence")}
                if review.get("handoff"):
                    task["acceptance_review"]["handoff"] = review["handoff"]
    duplicate_bound_records = sum((row.get("role", ""), row.get("id", "")) in bound_keys for row in historical_records)
    historical_unique_keys = historical_keys - bound_keys
    inventory = {"bound_task_count": len(bound_keys), "historical_unique_task_count": len(historical_unique_keys),
                 "historical_record_count": len(historical_records), "duplicate_bound_record_count": duplicate_bound_records,
                 "total_known_task_count": len(bound_keys | historical_unique_keys)}
    return {"role_coverage": coverage, "progress_cards": progress_cards,
            "inventory": inventory, "historical_records": historical_records}


def _acceptance_signature(value: Any) -> bytes:
    acceptance = value if isinstance(value, dict) else {}
    normalized = {key: acceptance.get(key, default) for key, default in (
        ("state", "未知"), ("scope", ""), ("acceptor", "未知"), ("evidence", []))}
    return _canonical(normalized)


def _validated_acceptance_reviews(task_map: dict[str, Any], reports: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    candidates: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for review_id, meta in reports.items():
        if meta.get("source_class") != "board_review":
            continue
        try:
            review_report = json.loads(_report_path(review_id).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(review_report, dict):
            continue
        if (review_report.get("report_id") != review_id or review_report.get("role") != meta.get("role")
                or review_report.get("thread_id") != meta.get("thread_id") or review_report.get("source_class") != "board_review"):
            continue
        review_tasks = review_report.get("tasks", [])
        if not isinstance(review_tasks, list):
            continue
        for reviewed in review_tasks:
            if not isinstance(reviewed, dict):
                continue
            task_id, source_id = reviewed.get("id"), reviewed.get("reviewed_report_id")
            source_meta = reports.get(source_id, {})
            identity = (meta.get("role", ""), meta.get("thread_id", ""), task_id or "")
            current = task_map.get(identity[1] + ":" + identity[2], {})
            current_meta = reports.get(current.get("report_id"), {})
            if (not task_id or source_meta.get("role") != identity[0]
                    or source_meta.get("thread_id") != identity[1] or current.get("role") != identity[0]
                    or current.get("thread_id") != identity[1] or current_meta.get("source_class") == "board_review"
                    or current_meta.get("role") != identity[0] or current_meta.get("thread_id") != identity[1]):
                continue
            try:
                source_report = json.loads(_report_path(source_id).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(source_report, dict):
                continue
            if (source_report.get("report_id") != source_id or source_report.get("role") != identity[0]
                    or source_report.get("thread_id") != identity[1]):
                continue
            try:
                current_report = json.loads(_report_path(current.get("report_id", "")).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(current_report, dict):
                continue
            if (current_report.get("report_id") != current.get("report_id") or current_report.get("role") != identity[0]
                    or current_report.get("thread_id") != identity[1] or current_report.get("source_class") == "board_review"):
                continue
            source_tasks, latest_tasks = source_report.get("tasks", []), current_report.get("tasks", [])
            if not isinstance(source_tasks, list) or not isinstance(latest_tasks, list):
                continue
            original = next((row for row in source_tasks if isinstance(row, dict) and row.get("id") == task_id), None)
            latest = next((row for row in latest_tasks if isinstance(row, dict) and row.get("id") == task_id), None)
            if original is None or latest is None or _acceptance_signature(latest.get("acceptance", {})) != _acceptance_signature(current.get("acceptance", {})):
                continue
            signature = _acceptance_signature(reviewed.get("acceptance", {}))
            latest_signature = _acceptance_signature(latest.get("acceptance", {}))
            if signature != latest_signature or signature != _acceptance_signature(current.get("acceptance", {})):
                continue
            candidate = {"report_id": review_id, "reported_at": review_report.get("reported_at"),
                "received_at": meta.get("received_at"), "state": reviewed.get("acceptance", {}).get("state", "未知"),
                "acceptor": reviewed.get("acceptance", {}).get("acceptor", "未知"),
                "scope": reviewed.get("acceptance", {}).get("scope", ""),
                "evidence": reviewed.get("acceptance", {}).get("evidence", []), "acceptance_signature": signature}
            handoff = _normalize_handoff(reviewed.get("handoff"))
            if handoff:
                candidate["handoff"] = handoff
            candidates.setdefault(identity, []).append(candidate)
    reviews = {}
    for identity, rows in candidates.items():
        rows.sort(key=lambda row: _timestamp_or_min(row.get("reported_at")), reverse=True)
        reviews[identity] = rows[0]
    return reviews


def _timestamp_or_min(value: Any) -> float:
    if not isinstance(value, str):
        return float("-inf")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    return parsed.timestamp() if parsed.tzinfo else float("-inf")


def _normalize_handoff(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    summary = value.get("summary")
    task_ids = value.get("task_ids")
    if not isinstance(summary, str) or not summary.strip() or not isinstance(task_ids, list):
        return None
    normalized_ids = []
    for task_id in task_ids:
        if not isinstance(task_id, str) or not task_id.strip():
            return None
        normalized_ids.append(task_id.strip())
    return {"summary": summary.strip(), "task_ids": normalized_ids}
