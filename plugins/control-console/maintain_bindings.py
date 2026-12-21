"""Explicit maintenance entry for the control-console board allowlist.

The command never discovers or auto-binds tasks. An operator must provide the
exact existing role/thread binding and the exact task identities to append.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from board_sync import append_binding_tasks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bindings", required=True, type=Path)
    parser.add_argument("--role", required=True)
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--tasks", required=True, type=Path,
                        help="UTF-8 JSON array of {task_id,worker,acceptor}")
    parser.add_argument("--expected-worker", required=True)
    parser.add_argument("--expected-acceptor", required=True)
    args = parser.parse_args(argv)

    payload = json.loads(args.tasks.read_text(encoding="utf-8"))
    updated = append_binding_tasks(
        args.bindings,
        args.role,
        args.thread_id,
        payload,
        expected_worker=args.expected_worker,
        expected_acceptor=args.expected_acceptor,
    )
    raw = args.bindings.read_bytes()
    print(json.dumps({
        "status": "updated",
        "role": args.role,
        "thread_id": args.thread_id,
        "binding_count": len(updated),
        "file_sha256": hashlib.sha256(raw).hexdigest(),
    }, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
