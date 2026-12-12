"""Disposable loopback fixture for Task Scheduler restart-on-failure testing."""
from __future__ import annotations

import argparse
import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


def append_event(path: Path, **fields: object) -> None:
    row = {"at": datetime.now(timezone.utc).isoformat(), **fields}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, separators=(",", ":")) + "\n")


class FixtureServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--exit-code-on-start", type=int)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("--port must be in 1025..65535")
    state_dir = args.state_dir.resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    marker = state_dir / "fault-injected.marker"
    events = state_dir / "events.jsonl"
    fault_once = not marker.exists()
    pid = os.getpid()
    append_event(events, event="start", pid=pid, fault_once=fault_once, port=args.port)
    if args.exit_code_on_start is not None:
        append_event(events, event="exit", pid=pid, exit_code=args.exit_code_on_start)
        return args.exit_code_on_start
    exit_state = {"code": None}
    server: FixtureServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *args: object) -> None:
            return

        def _reply(self, status: int, value: dict[str, object]) -> None:
            body = json.dumps(value, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            route = urlsplit(self.path).path
            if route == "/health":
                self._reply(200, {"ok": True, "pid": pid, "fault_once": fault_once})
                return
            if route not in {"/crash", "/exit0"}:
                self._reply(404, {"error": "not found"})
                return
            if route == "/crash":
                if not fault_once:
                    self._reply(409, {"error": "fault was already consumed"})
                    return
                marker.write_text("fault injected once\n", encoding="utf-8")
                exit_code = 23
            else:
                exit_code = 0
            exit_state["code"] = exit_code
            append_event(events, event="exit_requested", pid=pid, exit_code=exit_code)
            self._reply(202, {"accepted": True, "exit_code": exit_code})
            threading.Thread(target=server.shutdown, daemon=True).start()

    server = FixtureServer(("127.0.0.1", args.port), Handler)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
        code = int(exit_state["code"] if exit_state["code"] is not None else 0)
        append_event(events, event="exit", pid=pid, exit_code=code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
