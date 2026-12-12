from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOARD_ROOT = HERE.parent
sys.path.insert(0, str(BOARD_ROOT))

import board_runner  # noqa: E402

WORKER = HERE / "fixtures" / "board_runner_child.py"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def get_json(port: int, route: str, timeout: float = 1.0) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/{route}", timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_health(port: int, *, timeout: float = 10.0, fault_once: bool | None = None) -> dict:
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            value = get_json(port, "health", timeout=0.3)
            if fault_once is None or value["fault_once"] is fault_once:
                return value
            last_error = f"fault_once={value['fault_once']}"
        except OSError as exc:
            last_error = str(exc)
        time.sleep(0.05)
    raise AssertionError(f"fixture was not healthy within {timeout}s: {last_error}")


def child_command(port: int, state_dir: Path, *extra: str) -> list[str]:
    return [sys.executable, "-X", "utf8", "-B", str(WORKER), "--port", str(port), "--state-dir", str(state_dir), *extra]


class BoardRunnerProcessTests(unittest.TestCase):
    def _engine(self, root: Path, port: int, command: list[str], **overrides) -> int:
        values = {
            "child_command": command,
            "working_directory": BOARD_ROOT,
            "port": port,
            "log_path": root / "runner.jsonl",
            "lock_path": root / "runner.lock",
            "max_restarts": 3,
            "restart_delay_seconds": 0.15,
        }
        values.update(overrides)
        return board_runner._run_supervisor(**values)

    def test_nonzero_child_restarts_to_new_healthy_pid_then_normal_zero_stops(self):
        with tempfile.TemporaryDirectory(prefix="board-runner-life-") as temp:
            root = Path(temp)
            port = free_port()
            result: dict[str, int] = {}
            errors: list[BaseException] = []

            def execute():
                try:
                    result["code"] = self._engine(root, port, child_command(port, root / "worker"))
                except BaseException as exc:  # surfaced in the test thread below
                    errors.append(exc)

            runner_thread = threading.Thread(target=execute, daemon=True)
            runner_thread.start()
            first = wait_health(port, fault_once=True)
            crash = get_json(port, "crash")
            self.assertEqual({"accepted": True, "exit_code": 23}, crash)
            second = wait_health(port, fault_once=False)
            self.assertNotEqual(first["pid"], second["pid"])

            # A second wrapper with the same lock cannot launch or claim the existing child.
            duplicate_code = self._engine(root, port, child_command(port, root / "duplicate-worker"))
            self.assertEqual(0, duplicate_code)
            after_duplicate = get_json(port, "health")
            self.assertEqual(second["pid"], after_duplicate["pid"])

            self.assertEqual({"accepted": True, "exit_code": 0}, get_json(port, "exit0"))
            runner_thread.join(timeout=5)
            self.assertFalse(runner_thread.is_alive(), "runner did not exit after normal child completion")
            self.assertFalse(errors, errors)
            self.assertEqual(0, result["code"])
            time.sleep(0.3)

            worker_events = [json.loads(line) for line in (root / "worker" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            starts = [event for event in worker_events if event["event"] == "start"]
            exits = [event for event in worker_events if event["event"] == "exit"]
            self.assertEqual(2, len(starts))
            self.assertEqual([23, 0], [event["exit_code"] for event in exits])
            runner_events = [json.loads(line) for line in (root / "runner.jsonl").read_text(encoding="utf-8").splitlines()]
            child_exits = [event for event in runner_events if event["event"] == "child_exited"]
            self.assertEqual([23, 0], [event["exit_code"] for event in child_exits])
            self.assertEqual(1, len([event for event in runner_events if event["event"] == "restart_scheduled"]))

    def test_restart_cap_ends_nonzero_after_initial_plus_three_attempts(self):
        with tempfile.TemporaryDirectory(prefix="board-runner-cap-") as temp:
            root = Path(temp)
            port = free_port()
            command = child_command(port, root / "worker", "--exit-code-on-start", "23")
            result = self._engine(root, port, command, max_restarts=3, restart_delay_seconds=0.02)
            self.assertEqual(board_runner.EXIT_RETRY_EXHAUSTED, result)
            worker_events = [json.loads(line) for line in (root / "worker" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(4, len([event for event in worker_events if event["event"] == "start"]))
            self.assertEqual([23, 23, 23, 23], [event["exit_code"] for event in worker_events if event["event"] == "exit"])
            runner_events = [json.loads(line) for line in (root / "runner.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(3, len([event for event in runner_events if event["event"] == "restart_scheduled"]))
            self.assertEqual(1, len([event for event in runner_events if event["event"] == "restart_budget_exhausted"]))

    def test_already_occupied_loopback_port_is_never_claimed_or_killed(self):
        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *args):
                return

        with tempfile.TemporaryDirectory(prefix="board-runner-port-") as temp:
            root = Path(temp)
            server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = int(server.server_address[1])
                spawned = []
                result = self._engine(
                    root,
                    port,
                    child_command(port, root / "should-not-exist"),
                    popen_factory=lambda *args, **kwargs: spawned.append((args, kwargs)),
                )
                self.assertEqual(0, result)
                self.assertEqual([], spawned)
                self.assertEqual({"ok": True}, get_json(port, "health"))
                events = [json.loads(line) for line in (root / "runner.jsonl").read_text(encoding="utf-8").splitlines()]
                self.assertEqual(1, len([event for event in events if event["event"] == "port_occupied_noop"]))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_public_cli_rejects_target_overrides(self):
        self.assertEqual(64, board_runner.main(["--port", "12345"]))


if __name__ == "__main__":
    unittest.main()
