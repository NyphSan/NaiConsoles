"""Bounded diagnostics and explicit recovery for one existing local board task.

This tool never edits or registers a scheduled task. Pass its exact local task
name explicitly. `recover` starts it only after validating its action and
confirming that the configured loopback port is unbound.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


BOARD_ROOT = Path(__file__).resolve().parent
SERVE_SCRIPT = BOARD_ROOT / "serve.py"
RUNNER_SCRIPT = BOARD_ROOT / "board_runner.py"
PORT = 8768
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class RecoveryRefused(RuntimeError):
    """The observed state is unsafe or does not match the fixed board task."""


def _norm_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(value.replace("/", "\\")))


def _ps_literal(value: str) -> str:
    """Quote a literal for a PowerShell single-quoted string."""
    return "'" + value.replace("'", "''") + "'"


def validate_task_xml(
    raw_xml: str,
    *,
    board_root: Path = BOARD_ROOT,
    runner_script: Path = RUNNER_SCRIPT,
) -> dict[str, Any]:
    """Validate the task's action and single-instance/restart contract."""
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise RecoveryRefused(f"task XML is invalid: {exc}") from exc

    command = root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=NS) or ""
    arguments = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=NS) or ""
    working = root.findtext(".//t:Actions/t:Exec/t:WorkingDirectory", namespaces=NS) or ""
    expected_root = _norm_path(str(board_root))
    if Path(command).name.lower() not in {"python.exe", "python3.exe"}:
        raise RecoveryRefused("task action is not a Python executable")
    if _norm_path(working) != expected_root:
        raise RecoveryRefused("task working directory does not match the original web-board")
    if _norm_path(str(runner_script)) not in _norm_path(arguments):
        raise RecoveryRefused("task action does not invoke the adjacent board_runner.py wrapper")

    multiple = root.findtext(".//t:Settings/t:MultipleInstancesPolicy", namespaces=NS)
    if multiple != "IgnoreNew":
        raise RecoveryRefused("task is missing the original IgnoreNew single-instance policy")

    restart = root.find(".//t:Settings/t:RestartOnFailure", NS)
    restart_interval = restart.findtext("t:Interval", namespaces=NS) if restart is not None else None
    restart_count = restart.findtext("t:Count", namespaces=NS) if restart is not None else None
    if restart is not None:
        raise RecoveryRefused("Task Scheduler retries must be disabled; board_runner owns the bounded retry budget")
    return {
        "action_matches": True,
        "multiple_instances_policy": multiple,
        "restart_on_failure": {
            "configured": False,
            "interval": restart_interval,
            "count": int(restart_count) if restart_count and restart_count.isdigit() else None,
            "wrapper_owns_bounded_retries": True,
        },
    }


def classify_state(
    *,
    task_state: str,
    listeners: list[dict[str, Any]],
    expected_process: bool,
    http_ok: bool,
) -> str:
    """Return a conservative status/recovery decision from observed facts."""
    if listeners:
        if len(listeners) != 1:
            return "refuse_multiple_listeners"
        if not expected_process:
            return "refuse_foreign_listener"
        if not http_ok:
            return "refuse_unhealthy_expected_process"
        return "healthy_noop"
    if task_state.lower() == "running":
        return "refuse_task_running_without_listener"
    if task_state.lower() != "ready":
        return "refuse_task_not_ready"
    return "start_exact_task"


def _powershell(command: str, *, timeout: float = 10.0) -> str:
    if os.name != "nt":
        raise RecoveryRefused("this command requires Windows Task Scheduler")
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RecoveryRefused(f"PowerShell query failed: {detail[:500]}")
    return completed.stdout.strip()


def _task_snapshot(task_name: str) -> tuple[str, str]:
    task = _ps_literal(task_name)
    command = (
        f"$t=Get-ScheduledTask -TaskName {task} -ErrorAction Stop;"
        f"$i=Get-ScheduledTaskInfo -TaskName {task} -ErrorAction Stop;"
        "$x=$t|Export-ScheduledTask;"
        "$o=[ordered]@{State=[string]$t.State;LastTaskResult=[string]$i.LastTaskResult;Xml=$x};"
        "$o|ConvertTo-Json -Compress"
    )
    value = json.loads(_powershell(command))
    return value["State"], value["Xml"]


def _listeners(port: int = PORT) -> list[dict[str, Any]]:
    command = (
        f"$x=@(Get-NetTCPConnection -State Listen -LocalPort {int(port)} -ErrorAction SilentlyContinue "
        "| Select-Object LocalAddress,LocalPort,OwningProcess);"
        "$x|ConvertTo-Json -Compress"
    )
    raw = _powershell(command)
    if not raw or raw == "null":
        return []
    value = json.loads(raw)
    return value if isinstance(value, list) else [value]


def _process_details(pid: int) -> dict[str, Any] | None:
    command = (
        f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' "
        "-ErrorAction SilentlyContinue;"
        "if($null -eq $p){'null'}else{$p|Select-Object ProcessId,ExecutablePath,CommandLine|ConvertTo-Json -Compress}"
    )
    raw = _powershell(command)
    return None if not raw or raw == "null" else json.loads(raw)


def _is_expected_process(details: dict[str, Any] | None, *, port: int = PORT) -> bool:
    if not details:
        return False
    executable = str(details.get("ExecutablePath") or "")
    command_line = str(details.get("CommandLine") or "")
    return (
        Path(executable).name.lower() in {"python.exe", "python3.exe"}
        and _norm_path(str(SERVE_SCRIPT)) in _norm_path(command_line)
        and f"--port {int(port)}" in command_line
    )


def _http_health(port: int = PORT, timeout: float = 2.0) -> dict[str, Any]:
    result: dict[str, Any] = {"root_status": None, "api_status": None, "api_keys": []}
    base_url = f"http://127.0.0.1:{int(port)}"
    try:
        with urllib.request.urlopen(base_url + "/", timeout=timeout) as response:
            result["root_status"] = response.status
        with urllib.request.urlopen(base_url + "/api/board", timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
            result["api_status"] = response.status
            result["api_keys"] = sorted(payload.keys()) if isinstance(payload, dict) else []
    except (OSError, ValueError, urllib.error.URLError):
        pass
    return result


def inspect(*, task_name: str, port: int = PORT) -> dict[str, Any]:
    if not task_name.strip() or not 1 <= int(port) <= 65535:
        raise RecoveryRefused("a non-empty task name and valid port are required")
    task_state, task_xml = _task_snapshot(task_name)
    contract = validate_task_xml(task_xml)
    listeners = _listeners(port)
    process_rows = []
    expected = len(listeners) == 1
    for listener in listeners:
        details = _process_details(int(listener["OwningProcess"]))
        is_expected = _is_expected_process(details, port=port)
        expected = expected and is_expected
        process_rows.append({
            "local_address": listener.get("LocalAddress"),
            "pid": int(listener["OwningProcess"]),
            "matches_original_action": is_expected,
        })
    health = _http_health(port) if listeners else {"root_status": None, "api_status": None, "api_keys": []}
    decision = classify_state(
        task_state=task_state,
        listeners=listeners,
        expected_process=expected,
        http_ok=health["root_status"] == 200 and health["api_status"] == 200,
    )
    return {
        "task_name": task_name,
        "port": int(port),
        "task_state": task_state,
        "listeners": process_rows,
        "health": health,
        "recovery_policy": contract["restart_on_failure"],
        "decision": decision,
    }


def recover(*, task_name: str, port: int = PORT, timeout_seconds: float = 25.0) -> dict[str, Any]:
    if not task_name.strip() or not 1 <= int(port) <= 65535 or timeout_seconds <= 0:
        raise RecoveryRefused("a non-empty task name, valid port, and positive timeout are required")
    before = inspect(task_name=task_name, port=port)
    if before["decision"] == "healthy_noop":
        return {"action": "no_op", "before": before, "after": before}
    if before["decision"] != "start_exact_task":
        raise RecoveryRefused(f"refusing recovery: observed state is {before['decision']}")
    _powershell(f"Start-ScheduledTask -TaskName {_ps_literal(task_name)} -ErrorAction Stop")
    deadline = time.monotonic() + timeout_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        time.sleep(0.5)
        last = inspect(task_name=task_name, port=port)
        if last["decision"] == "healthy_noop":
            return {"action": "started_exact_task", "before": before, "after": last}
        if last["decision"] == "refuse_task_running_without_listener":
            # A just-started scheduled task may be Running before its child binds.
            # This exception applies only after this function requested the start.
            continue
        if last["decision"].startswith("refuse_"):
            raise RecoveryRefused(f"task started into unsafe state: {last['decision']}")
    raise RecoveryRefused(f"task did not become healthy within {timeout_seconds}s: {last}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "recover"))
    parser.add_argument("--task-name", required=True, help="exact name of the existing local scheduled task")
    args = parser.parse_args(argv)
    try:
        result = inspect(task_name=args.task_name) if args.action == "status" else recover(task_name=args.task_name)
    except (RecoveryRefused, subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
