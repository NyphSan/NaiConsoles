"""Read a bounded delta from thread-sync projections; never wakes or writes state."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_ROLES = 20
MAX_SOURCES = 2000
MAX_COUNT = 1_000_000
MAX_OFFSET = (1 << 53) - 1
MAX_TEXT = 240
MAX_REASON_TEXT = 180
HEALTH_MAX_AGE_SECONDS = 90


class SnapshotError(ValueError):
    """A missing or malformed projection that cannot support a safe delta."""


def _text(value: Any, field: str, *, limit: int = MAX_TEXT, optional: bool = True) -> tuple[str | None, bool]:
    if value is None and optional:
        return None, False
    if not isinstance(value, str):
        raise SnapshotError(f"{field}_invalid_type")
    trimmed = value.strip()
    if not trimmed and not optional:
        raise SnapshotError(f"{field}_empty")
    return trimmed[:limit], len(trimmed) > limit


def _timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise SnapshotError(f"{field}_missing_or_invalid")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SnapshotError(f"{field}_invalid") from exc
    if parsed.tzinfo is None:
        raise SnapshotError(f"{field}_timezone_missing")
    return parsed.astimezone(timezone.utc)


def _count(value: Any, field: str) -> int:
    if type(value) is not int or value < 0 or value > MAX_COUNT:
        raise SnapshotError(f"{field}_invalid_count")
    return value


def _offset(value: Any) -> int:
    if type(value) is not int or value < 0 or value > MAX_OFFSET:
        raise SnapshotError("source_ref_offset_invalid")
    return value


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise SnapshotError(f"{label}_too_large")
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as exc:
        raise SnapshotError(f"{label}_missing") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"{label}_unreadable_or_invalid") from exc
    if not isinstance(value, dict):
        raise SnapshotError(f"{label}_not_object")
    return value


def _clipped(value: Any, field: str, *, limit: int = MAX_TEXT, optional: bool = True) -> tuple[str | None, bool]:
    return _text(value, field, limit=limit, optional=optional)


def _reason(code: str, detail: Any = None) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code}
    if detail is not None:
        item["detail"], item["detail_truncated"] = _clipped(str(detail), "reason", limit=MAX_REASON_TEXT)
    return item


def _issue_reasons(issues: list[Any]) -> list[dict[str, Any]]:
    reasons = [_reason("projection_issue", issue) for issue in issues[:20]]
    if len(issues) > 20:
        reasons.append(_reason("projection_issues_truncated", len(issues) - 20))
    return reasons


def _feedback_view(row: dict[str, Any]) -> dict[str, Any]:
    feedback = row.get("automatic_feedback")
    if not isinstance(feedback, dict):
        raise SnapshotError("automatic_feedback_invalid")
    needs_review = feedback.get("needs_owner_review")
    if type(needs_review) is not bool:
        raise SnapshotError("needs_owner_review_invalid")
    unread_count = _count(feedback.get("unnoted_event_count"), "unnoted_event_count")
    event_count = _count(feedback.get("event_count"), "event_count")

    business = row.get("business")
    if not isinstance(business, dict):
        raise SnapshotError("business_invalid")
    status, status_truncated = _clipped(business.get("status"), "business_status")
    progress, progress_truncated = _clipped(business.get("last_business_progress"), "last_business_progress")
    next_action, next_action_truncated = _clipped(business.get("next_action"), "next_action")
    latest_time, latest_time_truncated = _clipped(feedback.get("latest_source_at"), "latest_source_at")
    ingested_time, ingested_time_truncated = _clipped(feedback.get("latest_ingested_at"), "latest_ingested_at")
    if latest_time is not None:
        _timestamp(latest_time, "latest_source_at")
    if ingested_time is not None:
        _timestamp(ingested_time, "latest_ingested_at")
    if progress is not None:
        _timestamp(progress, "last_business_progress")
    summary, summary_truncated = _clipped(feedback.get("summary"), "summary")

    source_ref = feedback.get("source_ref")
    if source_ref is not None and not isinstance(source_ref, dict):
        raise SnapshotError("source_ref_invalid")
    latest_ref: dict[str, Any] | None = None
    ref_truncated = False
    if source_ref is not None:
        latest_ref = {}
        for key in ("path", "item_id", "turn_id"):
            value, was_truncated = _clipped(source_ref.get(key), f"source_ref_{key}", limit=320 if key == "path" else 120)
            if value is not None:
                latest_ref[key] = value
            ref_truncated = ref_truncated or was_truncated
        offset = source_ref.get("offset")
        if offset is not None:
            latest_ref["offset"] = _offset(offset)
    blockers = feedback.get("reported_blockers", [])
    if not isinstance(blockers, list):
        raise SnapshotError("reported_blockers_invalid")
    blocker_views: list[str] = []
    blockers_truncated = len(blockers) > 5
    for blocker in blockers[:5]:
        text, was_truncated = _clipped(blocker, "reported_blocker", limit=MAX_REASON_TEXT)
        if text is not None:
            blocker_views.append(text)
        blockers_truncated = blockers_truncated or was_truncated

    thread_id, thread_truncated = _clipped(row.get("thread_id"), "thread_id", optional=False, limit=120)
    role, role_truncated = _clipped(row.get("role"), "role", optional=False, limit=120)
    alerts: list[dict[str, Any]] = []
    if needs_review != (unread_count > 0):
        alerts.append(_reason("unread_count_review_flag_mismatch", f"needs_owner_review={needs_review}; unnoted_event_count={unread_count}"))

    return {
        "role": role,
        "role_truncated": role_truncated,
        "thread_id": thread_id,
        "thread_id_truncated": thread_truncated,
        "business": {
            "status": status,
            "status_truncated": status_truncated,
            "last_business_progress": progress,
            "last_business_progress_truncated": progress_truncated,
            "next_action": next_action,
            "next_action_truncated": next_action_truncated,
        },
        "feedback_count": event_count,
        "unnoted_event_count": unread_count,
        "needs_owner_review": needs_review,
        "latest_observation": {
            "source_ref": latest_ref,
            "source_ref_truncated": ref_truncated,
            "source_at": latest_time,
            "source_at_truncated": latest_time_truncated,
            "ingested_at": ingested_time,
            "ingested_at_truncated": ingested_time_truncated,
            "summary": summary,
            "summary_truncated": summary_truncated,
            "reported_blockers": blocker_views,
            "reported_blockers_truncated": blockers_truncated,
            "unread_relation": "unknown_latest_observation_may_not_be_unread",
        },
        "alerts": alerts,
    }


def build_delta(current: dict[str, Any], health: dict[str, Any], roles: list[str], *, now: datetime | None = None) -> dict[str, Any]:
    """Build a read-only coordinator delta from already-projected JSON objects."""
    if not isinstance(current, dict) or not isinstance(health, dict):
        raise SnapshotError("snapshot_not_object")
    if current.get("schema_version") != 2:
        raise SnapshotError("current_schema_version_invalid")
    _count(current.get("event_count"), "current_event_count")
    _count(current.get("deduplicated_events"), "current_deduplicated_events")
    _count(current.get("duplicate_event_ids"), "current_duplicate_event_ids")
    if not roles or len(roles) > MAX_ROLES or any(not isinstance(r, str) or not r.strip() or len(r) > 120 for r in roles):
        raise SnapshotError("role_arguments_invalid")
    if len(set(roles)) != len(roles):
        raise SnapshotError("duplicate_role_argument")
    generated = current.get("generated_at")
    _timestamp(generated, "current_generated_at")
    last_poll = health.get("last_poll")
    poll_time = _timestamp(last_poll, "health_last_poll")
    clock = now or datetime.now(timezone.utc)
    if clock.tzinfo is None:
        raise SnapshotError("clock_timezone_missing")
    now_utc = clock.astimezone(timezone.utc)

    rows = current.get("roles")
    retired_rows = current.get("retired_threads", [])
    issues = current.get("issues")
    if not isinstance(rows, list) or len(rows) > MAX_SOURCES:
        raise SnapshotError("current_roles_invalid_or_too_many")
    if not isinstance(retired_rows, list):
        raise SnapshotError("retired_threads_invalid")
    if not isinstance(issues, list):
        raise SnapshotError("projection_issues_invalid")
    selected: list[dict[str, Any]] = []
    for role in roles:
        matches = [r for r in rows if isinstance(r, dict) and r.get("role") == role]
        if len(matches) != 1:
            retired = any(isinstance(r, dict) and r.get("role") == role for r in retired_rows)
            raise SnapshotError("selected_role_retired" if retired else "selected_role_missing_or_ambiguous:" + role)
        row = matches[0]
        if row.get("retired") is True:
            raise SnapshotError("selected_role_retired:" + role)
        selected.append(row)

    reasons: list[dict[str, Any]] = []
    if issues:
        reasons.extend(_issue_reasons(issues))
    state = health.get("state")
    if not isinstance(state, str):
        raise SnapshotError("health_state_invalid")
    if state != "healthy":
        reasons.append(_reason("health_state_not_healthy", state))
    errors = health.get("errors")
    if not isinstance(errors, list):
        raise SnapshotError("health_errors_invalid")
    if errors:
        reasons.append(_reason("health_errors_present", len(errors)))
        for error in errors[:10]:
            if isinstance(error, dict):
                reasons.append(_reason(str(error.get("status", "health_error")), error.get("detail")))
            else:
                reasons.append(_reason("health_error", error))
        if len(errors) > 10:
            reasons.append(_reason("health_errors_truncated", len(errors) - 10))
    age = (now_utc - poll_time).total_seconds()
    if age < -30:
        reasons.append(_reason("health_timestamp_in_future"))
    elif age > HEALTH_MAX_AGE_SECONDS:
        reasons.append(_reason("health_stale_over_90_seconds", int(age)))

    sources = health.get("sources")
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES:
        raise SnapshotError("health_sources_invalid_or_too_many")
    for row in selected:
        role = row["role"]
        matches = [s for s in sources if isinstance(s, dict) and s.get("role") == role]
        if not matches:
            reasons.append(_reason("selected_health_source_missing", role))
            continue
        if len(matches) != 1:
            reasons.append(_reason("selected_health_source_ambiguous", role))
            continue
        source = matches[0]
        if not isinstance(source.get("status"), str) or source.get("status") != "ok":
            reasons.append(_reason("selected_health_source_not_ok", f"{role}:{source.get('status')}"))
        if not isinstance(source.get("thread_id"), str) or not source.get("thread_id"):
            reasons.append(_reason("selected_health_source_thread_id_missing", role))
        elif source.get("thread_id") != row.get("thread_id"):
            reasons.append(_reason("selected_health_source_thread_mismatch", role))

    try:
        views = [_feedback_view(row) for row in selected]
    except SnapshotError:
        raise
    alerts = [alert for view in views for alert in view["alerts"]]
    feedback_total = sum(view["feedback_count"] for view in views)
    unread_total = sum(view["unnoted_event_count"] for view in views)
    def any_truncated(value: Any) -> bool:
        if isinstance(value, dict):
            return any((key.endswith("_truncated") and item is True) or any_truncated(item)
                       for key, item in value.items())
        if isinstance(value, list):
            return any(any_truncated(item) for item in value)
        return False

    base: dict[str, Any] = {
        "generated_at": generated,
        "health_last_poll": last_poll,
        "selected_role_count": len(roles),
        "feedback_count": feedback_total,
        "unnoted_event_count": unread_total,
        "truncated": False,
    }
    if reasons:
        base["truncated"] = any_truncated(reasons)
        return {"status": "coordinator_review", "reasons": reasons, **base}
    if unread_total or alerts:
        owner_views = [view for view in views if view["unnoted_event_count"] or view["needs_owner_review"] or view["alerts"]]
        base["truncated"] = any_truncated(owner_views) or any_truncated(alerts)
        return {
            "status": "owner_review",
            "roles": owner_views,
            "alerts": alerts,
            "meaning": "owner review only; not an L0 wake, business-progress proof, or Product acceptance",
            **base,
        }
    return {
        "status": "quiet",
        **base,
    }


def read_delta(root: Path, roles: list[str], *, now: datetime | None = None) -> dict[str, Any]:
    try:
        current = _read_json(root / "CURRENT.json", "current")
        health = _read_json(root / "intake-health.json", "health")
        return build_delta(current, health, roles, now=now)
    except SnapshotError as exc:
        return {"status": "invalid_snapshot", "reasons": [_reason(str(exc))], "truncated": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="explicit local thread-sync projection directory")
    parser.add_argument("--role", action="append", required=True, help="exact current role; repeat to select several")
    args = parser.parse_args(argv)
    result = read_delta(args.root, args.role)
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 2 if result["status"] == "invalid_snapshot" else 0


if __name__ == "__main__":
    raise SystemExit(main())
