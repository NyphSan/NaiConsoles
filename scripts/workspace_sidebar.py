"""Serve a workspace's existing database through one local console plugin."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection, HTTPException
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

HOME = Path(__file__).resolve().parents[1]
SIDE = HOME / "plugins/nai-sidebar-preview"
sys.path[:0] = [str(HOME / "web-board"), str(SIDE)]
import console_host as view
from workspace_roles import read_board


def path_in(root, value, *, directory=False):
    if not value.is_absolute() or ".." in value.parts or not value.is_relative_to(root):
        raise ValueError("Expected an absolute path inside the workspace")
    if value.resolve(strict=True) != value or value.is_symlink():
        raise ValueError("Invalid workspace path")
    if directory:
        if not value.is_dir():
            raise ValueError("Expected directory")
    elif not value.is_file() or value.stat().st_nlink != 1:
        raise ValueError("Expected regular file")
    return value


def page():
    text = (SIDE / "ui/index.html").read_text("utf8")
    # The standalone Windows edition has its own management dialogs. An existing
    # workspace uses its original owner, controls and evidence instead.
    start = text.index("<h2>本机管理</h2>")
    end = text.index("</p>", start)
    text = (text[:start] + '<h2>协作库</h2><p id="guide">侧栏和本机网页共用原任务库与岗位报告。'
            '请在原任务对话中提交、核对交付或处理暂停。美术审核从「插件」页进入。' + text[end:])
    for old, new in (
        ("本机管理 ↗", "协作说明"),
        ("请原验收人在本机打开 ReviewTask.cmd，", "请原验收人回到原任务，"),
        ("打开本机管理 → 插件，勾选「启用本机美术审核插件」并保存，然后刷新。", "请在当前主控台启用美术审核插件，再刷新。"),
        ("本机管理中", "原任务中"), ("本机管理窗口", "原任务对话"),
        ("el('board').hidden=false;refresh()", "refresh()"),
    ):
        text = text.replace(old, new)
    return text


class Workspace:
    def __init__(self, root, state, board):
        self.root = path_in(root, root, directory=True)
        self.state = path_in(root, state)
        self.board = path_in(root, board, directory=True)

    def read(self, filters):
        if filters == {"plugin": "art-review"}:
            return view.plugin_snapshot()
        issues = {}
        result = dict(view.identity(), observed_at=datetime.now(timezone.utc).isoformat(),
                      issues=issues, role_count=None, reports=[])
        try:
            roles, progress = read_board(path_in(self.root, self.board, directory=True))
        except (ValueError, OSError, KeyError, TypeError):
            issues["board"] = "岗位报告不可读，请检查原看板配置。"
        try:
            uri = path_in(self.root, self.state).as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                result.update(view.public_snapshot(_connection=db, **filters))
                if result["project_issue"]:
                    issues["projects"] = result["project_issue"]
                if "board" not in issues:
                    result.update(role_count=len(roles), reports=view.report_summary(roles, progress, db),
                                  historical_report_tasks=len(progress["historical_records"]))
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            issues["workflow"] = "协作库读取失败，请核对本机绑定。"
            result.update(total=None, tasks=[], status_counts={})
        result["health"] = "degraded" if issues else "ok"
        return result


def protocol(workspace):
    spec = importlib.util.spec_from_file_location("workspace_ui", SIDE / "server.py")
    rpc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rpc)
    # Reuse the sidebar's exact validation, metadata and read-only MCP surface.
    # This process never starts the standalone database listener.
    rpc.desktop = workspace
    return rpc


def stdio(rpc, html):
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            response = rpc.handle(msg)
            if response and "result" in response and msg["method"] == "resources/read":
                response["result"]["contents"][0]["text"] = html
        except (UnicodeError, ValueError, RecursionError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}}
        if response is not None:
            print(json.dumps(response, ensure_ascii=True), flush=True)


def identity(workspace):
    # Never return workspace names, database locations or user paths to a probe.
    parts = (HOME, workspace.root, workspace.state, workspace.board)
    key = "\0".join(os.path.normcase(str(p)) for p in parts)
    return {"product": "NaiConsoles", "version": view.HOST_VERSION,
            "workspace": hashlib.sha256(key.encode("utf8")).hexdigest()}


def listener_status(port, expected):
    # On Windows even a refused loopback connection can take several seconds.
    # A free bind finishes immediately. The worker must still bind exclusively.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            pass
        else:
            return "free"
    with closing(HTTPConnection("127.0.0.1", port, timeout=0.6)) as connection:
        try:
            connection.request("GET", "/api/identity", headers={"Connection": "close"})
            response = connection.getresponse()
            if (response.status == 200 and response.length is not None and response.length <= 1024
                    and json.loads(response.read(1025)) == expected):
                return "same"
        except (OSError, HTTPException, ValueError):
            pass
        return "occupied"


def host_waiter(pid):
    """Open an OS handle once. A recycled PID cannot prolong a running server."""
    if pid <= 0:
        raise ValueError("Invalid host")
    if os.name == "nt":
        import ctypes as ct
        from ctypes import wintypes as wt
        api = ct.WinDLL("kernel32", use_last_error=True)
        api.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        api.OpenProcess.restype = wt.HANDLE
        api.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        api.WaitForSingleObject.restype = wt.DWORD
        api.CloseHandle.argtypes = [wt.HANDLE]
        handle = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
        if not handle:
            raise ct.WinError(ct.get_last_error())

        def wait():
            try:
                api.WaitForSingleObject(handle, 0xffffffff)
            finally:
                api.CloseHandle(handle)
        return wait
    if hasattr(os, "pidfd_open"):
        import select
        fd = os.pidfd_open(pid)

        def wait():
            try:
                select.select([fd], [], [])
            finally:
                os.close(fd)
        return wait
    raise OSError("No process lifetime handle on this platform")


def listener_args(workspace, port, owner):
    return ["-X", "utf8", "-B", str(Path(__file__).resolve()),
            "--project-root", str(workspace.root), "--state", str(workspace.state),
            "--board", str(workspace.board), "--background-port", str(port),
            "--serve-only", "--host-pid", owner]


def windows_task(workspace, port, action):
    # A desktop discovery probe can tear down its entire tree before serving
    # the first request. An opt-in, triggerless user task follows the actual
    # app-server handle instead. No user-supplied shell code or task names.
    from workspace_windows import task
    task(action, identity(workspace)["workspace"], port, workspace.root,
         listener_args(workspace, port, "$(Arg0)"), os.getppid())


def start_for_host(workspace, port, use_task=False):
    # Multiple short-lived stdio sessions can share the same desktop host.
    # The exclusive bind, not this preflight, decides simultaneous launches.
    status = listener_status(port, identity(workspace))
    if status == "same":
        return
    if status == "occupied":
        raise OSError("Port in use")
    if use_task:
        windows_task(workspace, port, "run")
        return
    args = [sys.executable, *listener_args(workspace, port, str(os.getppid()))]
    # No inherited protocol streams, terminal or browser launch.
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, close_fds=True,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    threading.Thread(target=proc.wait, daemon=True).start()


def browser(rpc, html, browse, port=0, host_pid=None):
    expected = identity(rpc.desktop)
    if port and host_pid is None:
        status = listener_status(port, expected)
        if status == "same":
            url = f"http://127.0.0.1:{port}/"
            print(url, flush=True)
            if browse:
                import webbrowser
                webbrowser.open(url)
            return
        if status == "occupied":
            raise SystemExit("指定端口正被其他服务使用，未打开网页。")

    class Local(view.LocalServer):
        def server_bind(self):
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    class Board(view.Console):
        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_GET(self):
            local = "127.0.0.1:" + str(self.server.server_port)
            if (self.headers.get_all("Host") != [local] or self._local_request_error()
                    or (self.path != "/" and self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"))):
                return self.send_error(403)
            if self.path == "/api/identity":
                return self._json(200, expected)
            if self.path == "/":
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return self.wfile.write(body)
            try:
                parsed = urlsplit(self.path)
                if parsed.path != "/api/console" or parsed.netloc or parsed.scheme:
                    return self.send_error(404)
                args = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
                if any(len(v) != 1 for v in args.values()):
                    raise ValueError
                filters = {k: int(v[0]) if k in ("limit", "offset", "before") else v[0]
                           for k, v in args.items()}
                data = rpc.process("tools/call", {"name": rpc.TOOL_NAME, "arguments": filters})
                return self._json(200, data["structuredContent"])
            except ValueError:
                return self.send_error(400)

    with Local(("127.0.0.1", port), Board) as listener:
        if host_pid is not None:
            wait = host_waiter(host_pid)

            def close_with_host():
                try:
                    wait()
                finally:
                    listener.shutdown()
            threading.Thread(target=close_with_host, daemon=True).start()
        url = f"http://127.0.0.1:{listener.server_port}/"
        if sys.stdout is not None:
            print(url, flush=True)
        if browse:
            import webbrowser
            webbrowser.open(url)
        try:
            listener.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("project-root", "state", "board"):
        parser.add_argument("--" + name, type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--browser", action="store_true")
    mode.add_argument("--serve-only", action="store_true")
    mode.add_argument("--register-listener", action="store_true")
    mode.add_argument("--unregister-listener", action="store_true")
    parser.add_argument("--windows-task", action="store_true",
                        help="Start the previously registered, on-demand user listener")
    parser.add_argument("--background-port", type=int,
                        help="Share this loopback port for the lifetime of the MCP host")
    parser.add_argument("--host-pid", type=int, help=argparse.SUPPRESS)
    opts = parser.parse_args()
    if opts.background_port is not None and not 1 <= opts.background_port <= 65535:
        parser.error("Invalid background port")
    if (opts.register_listener or opts.unregister_listener or opts.windows_task) and not opts.background_port:
        parser.error("A background port is required")
    if opts.host_pid is not None and not (opts.serve_only and opts.background_port):
        parser.error("Invalid listener mode")
    try:
        rpc = protocol(Workspace(opts.project_root, opts.state, opts.board))
    except (ValueError, OSError):
        parser.error("Invalid workspace paths")
    if opts.register_listener or opts.unregister_listener:
        windows_task(rpc.desktop, opts.background_port, "register" if opts.register_listener else "remove")
    elif opts.browser or opts.serve_only:
        browser(rpc, page(), opts.browser, opts.background_port or 0, opts.host_pid)
    else:
        if opts.background_port:
            try:
                start_for_host(rpc.desktop, opts.background_port, opts.windows_task)
            except (ImportError, OSError, ValueError, subprocess.SubprocessError):
                print("主控台后台未启动，请检查固定端口和按需任务。侧栏仍可单独读取。", file=sys.stderr)
        stdio(rpc, page())
