"""Read only the two local board projections used by the console summary."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime
from pathlib import Path

__all__ = ["read_board"]


def _check(ok):
    if not ok:
        raise ValueError("Invalid workspace board projection")


def _object(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _plain_file(path):
    # Reject links even when they point back inside the selected workspace.
    # Windows junctions are reparse points, not necessarily symlinks.
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        _check(not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
        if part == path:
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        else:
            _check(stat.S_ISDIR(info.st_mode))
    return info


def _load(path, encoding):
    before = _plain_file(path)
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        _check(os.path.samestat(before, opened) and os.path.samestat(opened, _plain_file(path)))
        try:
            return json.loads(stream.read().decode(encoding), object_pairs_hook=_object)
        except RecursionError:
            raise ValueError("Invalid workspace board nesting") from None


def _text(value):
    _check(isinstance(value, str) and value.strip() and value.isprintable())
    return value


def _identity(row):
    _check(isinstance(row, dict))
    return _text(row.get("role")), _text(row.get("thread_id"))


def read_board(root: Path):
    """Return internal role keys and minimal report cards for report_summary.

    Never invoke the source board's server, lock, import or repair routines.
    The writer publishes current.json by atomic replacement.
    """
    root = Path(root).absolute()
    _check(".." not in root.parts and not root.drive.startswith("\\\\"))
    roster = _load(root / "roles.json", "utf-8-sig")
    state = _load(root / "progress" / "current.json", "utf-8")
    _check(isinstance(roster, list) and isinstance(state, dict))
    _check(type(state.get("schema_version")) is int and state["schema_version"] == 1)
    latest, reports, tasks = (state.get(k) for k in ("role_latest", "reports", "tasks"))
    _check(all(isinstance(x, dict) for x in (latest, reports, tasks)))

    roles, grouped = [], {}
    for row in roster:
        role, thread = key = _identity(row)
        _check(key not in grouped)
        roles.append({"role": role, "thread_id": thread})
        grouped[key] = []

    history = []
    for task in tasks.values():
        key = _identity(task)
        if key not in grouped:
            # The console needs only the number of historical records.
            history.append({})
            continue
        item = {"id": _text(task.get("id"))}
        _check(type(task.get("stale_in_latest_report", False)) is bool)
        item["stale_in_latest_report"] = task.get("stale_in_latest_report", False)
        if "scope_version" in task:
            item["scope_version"] = _text(task["scope_version"])
        if "package_generation" in task:
            _check(type(task["package_generation"]) is int)
            item["package_generation"] = task["package_generation"]
        grouped[key].append(item)

    cards = []
    for (role, thread), items in grouped.items():
        pointer = thread + ":" + role
        if pointer not in latest:
            continue
        report = reports.get(_text(latest[pointer]))
        _check(_identity(report) == (role, thread))
        stamp = _text(report.get("reported_at"))
        _check(datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo is not None)
        cards.append({"role": role, "thread_id": thread, "reported_at": stamp,
                      "tasks": sorted(items, key=lambda item: item["id"])})
    return roles, {"progress_cards": cards, "historical_records": history}
