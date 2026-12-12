"""Bounded child-process recovery for the adjacent local board server.

The caller owns this wrapper's lifecycle. The wrapper launches only the adjacent
serve.py on loopback port 8768; it is not a service, daemon, HTTP monitor, or a
general-purpose command runner.
"""
from __future__ import annotations

import json
import errno
import os
import socket
import subprocess
import sys
import time
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


BOARD_ROOT = Path(__file__).resolve().parent
SERVE_SCRIPT = BOARD_ROOT / "serve.py"
PORT = 8768
MAX_RESTARTS = 3
RESTART_DELAY_SECONDS = 60
EXIT_RETRY_EXHAUSTED = 1
EXIT_PORT_UNCERTAIN = 72
EXIT_PORT_OCCUPIED_AFTER_FAILURE = 73
EXIT_LOG_FAILURE = 74


def _runtime_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "LocalBoard" / "runner"
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home:
        return Path(state_home) / "local-board" / "runner"
    return Path.home() / ".local" / "state" / "local-board" / "runner"


def _append_event(log_path: Path, event: str, **fields: Any) -> None:
    row = {"at_utc": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()


class _InstanceLock(AbstractContextManager[bool]):
    def __init__(self, path: Path):
        self.path = path
        self.stream = None
        self.acquired = False

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        self.stream.seek(0, os.SEEK_END)
        if self.stream.tell() == 0:
            self.stream.write(b"0")
            self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.acquired = True
        except OSError:
            self.stream.close()
            self.stream = None
        return self.acquired

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.stream is None:
            return
        try:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.stream = None


def _probe_port(port: int) -> str:
    """Try an exclusive loopback bind; uncertainty is never treated as free."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", port))
        return "free"
    except OSError as exc:
        occupied = {errno.EADDRINUSE, getattr(socket, "WSAEADDRINUSE", 10048)}
        if exc.errno in occupied or getattr(exc, "winerror", None) in occupied:
            return "occupied"
        return "unknown"
    finally:
        sock.close()


def _child_process_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _run_supervisor(
    *,
    child_command: Sequence[str],
    working_directory: Path,
    port: int,
    log_path: Path,
    lock_path: Path,
    max_restarts: int = MAX_RESTARTS,
    restart_delay_seconds: float = RESTART_DELAY_SECONDS,
    popen_factory=subprocess.Popen,
    sleep=time.sleep,
) -> int:
    """Internal injectable engine; the public CLI always supplies fixed serve.py."""
    if not 1 <= port <= 65535 or max_restarts < 0 or restart_delay_seconds < 0:
        raise ValueError("invalid bounded runner parameters")

    with _InstanceLock(lock_path) as acquired:
        if not acquired:
            print("Local board runner already owns the lifecycle; skipped duplicate start.", file=sys.stderr)
            return 0
        try:
            _append_event(
                log_path,
                "runner_started",
                port=port,
                max_restarts=max_restarts,
                restart_delay_seconds=restart_delay_seconds,
            )
        except OSError as exc:
            print(f"Cannot write runner diagnostics; child not started: {exc}", file=sys.stderr)
            return EXIT_LOG_FAILURE

        retries_used = 0
        attempt = 0
        while True:
            port_state = _probe_port(port)
            if port_state != "free":
                event = "port_occupied_noop" if port_state == "occupied" and attempt == 0 else "port_refused"
                try:
                    _append_event(log_path, event, port=port, attempt=attempt + 1, state=port_state, retries_used=retries_used)
                except OSError as exc:
                    print(f"Port check failed and diagnostics could not be written: {exc}", file=sys.stderr)
                    return EXIT_LOG_FAILURE
                if port_state == "occupied" and attempt == 0:
                    print(f"Loopback port {port} is already occupied; left existing listener untouched.", file=sys.stderr)
                    return 0
                print(f"Loopback port {port} is {port_state}; refusing to start another child.", file=sys.stderr)
                return EXIT_PORT_UNCERTAIN if port_state == "unknown" else EXIT_PORT_OCCUPIED_AFTER_FAILURE

            attempt += 1
            child = None
            try:
                child = popen_factory(
                    list(child_command),
                    cwd=str(working_directory),
                    **_child_process_kwargs(),
                )
                _append_event(log_path, "child_started", attempt=attempt, pid=int(child.pid), retries_used=retries_used)
                exit_code = int(child.wait())
            except KeyboardInterrupt:
                if child is not None and child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                _append_event(log_path, "runner_interrupted", attempt=attempt, retries_used=retries_used)
                return 130
            except OSError as exc:
                exit_code = 127
                _append_event(
                    log_path,
                    "child_start_failed",
                    attempt=attempt,
                    error_type=type(exc).__name__,
                    retries_used=retries_used,
                )
            else:
                _append_event(
                    log_path,
                    "child_exited",
                    attempt=attempt,
                    pid=int(child.pid),
                    exit_code=exit_code,
                    retries_used=retries_used,
                )

            if exit_code == 0:
                _append_event(log_path, "runner_normal_exit", attempt=attempt, retries_used=retries_used)
                return 0
            if retries_used >= max_restarts:
                _append_event(
                    log_path,
                    "restart_budget_exhausted",
                    attempts=attempt,
                    max_restarts=max_restarts,
                    last_exit_code=exit_code,
                    retries_used=retries_used,
                )
                print(
                    f"Board child failed with exit {exit_code}; restart budget exhausted "
                    f"after {retries_used} retries. See runner diagnostics: {log_path}",
                    file=sys.stderr,
                )
                return EXIT_RETRY_EXHAUSTED

            retries_used += 1
            _append_event(
                log_path,
                "restart_scheduled",
                failed_attempt=attempt,
                exit_code=exit_code,
                retries_used=retries_used,
                max_restarts=max_restarts,
                delay_seconds=restart_delay_seconds,
            )
            sleep(restart_delay_seconds)


def main(argv: list[str] | None = None) -> int:
    # No target, URL, command, port, or configuration is accepted from callers.
    if argv is None:
        argv = sys.argv[1:]
    if argv:
        print("board_runner takes no arguments; target and policy are fixed to the original local board.", file=sys.stderr)
        return 64
    if not SERVE_SCRIPT.is_file():
        print("Original serve.py is missing; runner will not start a substitute.", file=sys.stderr)
        return EXIT_LOG_FAILURE
    runtime = _runtime_dir()
    command = [sys.executable, "-X", "utf8", "-B", str(SERVE_SCRIPT), "--port", str(PORT)]
    return _run_supervisor(
        child_command=command,
        working_directory=BOARD_ROOT,
        port=PORT,
        log_path=runtime / "events.jsonl",
        lock_path=runtime / "8768.lock",
    )


if __name__ == "__main__":
    raise SystemExit(main())
