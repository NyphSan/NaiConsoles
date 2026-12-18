from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


def _publish(staged: Path, path: Path) -> str:
    # Both operations fail if another initializer published first.
    try:
        if os.name == "nt":
            staged.rename(path)
        else:
            os.link(staged, path)
    except FileExistsError:
        return "preserved"
    return "created"


def _write_if_missing(path: Path, value: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return "preserved"
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".nai-init-") as folder:
        staged = Path(folder) / path.name
        with staged.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        return _publish(staged, path)


def desktop_config(root: Path, python: Path):
    return {
        "mcpServers": {"control_console": {
            "command": str(python),
            "args": ["-X", "utf8", "-B", str(root / "plugins/control-console/server.py"),
                     "--desktop-read-only", "--project-root", str(root), "--state", "var/workflow.sqlite3",
                     "--board-bindings", "var/config/board-bindings.json",
                     "--board-roles", "var/board/roles.json",
                     "--board-cli", "web-board/submit_progress.py",
                     "--dispatch-bindings", "var/config/dispatch-bindings.json"],
            "cwd": str(root)
        }}}


def initialize(root: Path, python: Path) -> dict[str, str]:
    root.mkdir(parents=True, exist_ok=True)
    for directory in ("var/config", "var/board", "var/evidence", "tools/workflow-runtime"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    configs = {
        "var/config/board-bindings.json": {"schema_version": 1, "bindings": []},
        "var/config/dispatch-bindings.json": [],
        "var/board/roles.json": [],
        "var/config/workflow-service.json": {
            "db_path": "../workflow.sqlite3", "bindings": [], "poll_seconds": 5,
            "max_executor_calls": 0, "health_path": "../health.json",
            "stop_path": "../stop.json", "lock_path": "../service.lock"
        },
        "var/config/controller-hook-policy.json": {"session_ids": [], "responsibility_bindings": {}},
    }
    result = {name: _write_if_missing(root / name, value) for name, value in configs.items()}
    mcp = desktop_config(root,python)
    result["var/config/control-console.mcp.json"] = _write_if_missing(
        root / "var/config/control-console.mcp.json", mcp)
    # Initialize only a new, user-selected local DB. Existing DB bytes remain untouched.
    database = root / "var/workflow.sqlite3"
    if database.exists():
        result["var/workflow.sqlite3"] = "preserved"
    else:
        sys.path.insert(0, str(root / "tools/workflow-runtime"))
        from workflow_runtime import Workflow
        with tempfile.TemporaryDirectory(dir=database.parent, prefix=".nai-init-") as folder:
            staged = Path(folder) / database.name
            Workflow(staged)
            for suffix in ("-wal", "-shm", "-journal"):
                if Path(str(staged) + suffix).exists():
                    raise RuntimeError("新数据库尚未完成写入")
                if not database.exists() and Path(str(database) + suffix).exists():
                    raise RuntimeError("发现原数据库的日志文件，请先检查并恢复原数据库")
            result["var/workflow.sqlite3"] = _publish(staged, database)
    return result


def check(root: Path) -> dict[str, object]:
    required = ["var/config/board-bindings.json", "var/config/dispatch-bindings.json",
                "var/config/workflow-service.json", "var/config/controller-hook-policy.json",
                "var/config/control-console.mcp.json", "var/board/roles.json", "var/workflow.sqlite3"]
    missing = [name for name in required if not (root / name).is_file()]
    valid: dict[str, bool] = {}
    for name in required[:-1]:
        try:
            json.loads((root / name).read_text(encoding="utf-8"))
            valid[name] = True
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            valid[name] = False
    return {"ok": not missing and all(valid.values()), "missing": missing, "json_valid": valid,
            "execution_authorization": "not_created_by_initializer",
            "note": "This check covers baseline local files only; it does not diagnose execution authorization or service activation."}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize a local, empty NaiConsoles configuration root.")
    parser.add_argument("--root", type=Path, required=True, help="user-selected NaiConsoles installation root")
    parser.add_argument("--python", type=Path, default=Path(sys.executable), help="local Python executable for the MCP entry")
    parser.add_argument("--check", action="store_true", help="validate local setup without writing")
    args = parser.parse_args(argv)
    root = args.root.expanduser().resolve()
    if args.check:
        result = check(root)
    else:
        result = {"files": initialize(root, args.python.expanduser().resolve()), "check": check(root)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if (result.get("ok", result.get("check", {}).get("ok", False))) else 2


if __name__ == "__main__":
    raise SystemExit(main())
