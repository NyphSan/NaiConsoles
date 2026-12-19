"""Check the Windows workspace startup path using a disposable host and loopback port."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import subprocess
import sys
from threading import Thread
import time
import unittest

if __package__:
    from . import test_workspace_sidebar as sidebar
else:
    import test_workspace_sidebar as sidebar


LOOPBACK = "127.0.0.1"
# Each line requests a *new* MCP session. The host outlives every session and
# exits on EOF, so a broken background listener cannot attach to the test runner.
HOST = """
import json, subprocess, sys
for line in sys.stdin:
    result = subprocess.run(sys.argv[1:], input=json.loads(line), encoding="utf8",
                            capture_output=True, timeout=12)
    print(json.dumps([result.returncode, result.stdout, result.stderr]), flush=True)
"""


def request(port, path, *, method="GET", **headers):
    with closing(HTTPConnection(LOOPBACK, port, timeout=4)) as conn:
        conn.request(method, path, headers=headers)
        with conn.getresponse() as response:
            return response.status, response.read().decode("utf8")


@unittest.skipUnless(os.name == "nt", "Windows host lifetime")
class WorkspaceStartup(unittest.TestCase):
    # Share only the synthetic workspace, without running its test cases twice.
    setUp = sidebar.WorkspaceSidebar.setUp
    snapshot = sidebar.WorkspaceSidebar.snapshot

    @contextmanager
    def host(self, port):
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ}
        env.update(HOME=str(self.base), USERPROFILE=str(self.base), CODEX_HOME=str(self.base / "codex"),
                   TMP=str(self.base), TEMP=str(self.base), PYTHONDONTWRITEBYTECODE="1")
        python = [sys.executable, "-B", "-X", "utf8"]
        args = [*python, "-c", HOST, *python, str(sidebar.ENTRY), "--project-root", str(self.root),
                "--state", str(self.state), "--board", str(self.board), "--background-port", str(port)]
        with ThreadPoolExecutor(1) as reader, subprocess.Popen(
                args, cwd=self.base, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                encoding="utf8", creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            def session(*, query=True, occupied=False):
                calls = [("initialize", {"protocolVersion": "2025-06-18"}), ("tools/list", {})]
                if query:
                    calls += [("resources/list", {}), ("resources/read", {"uri": sidebar.URI}),
                              ("tools/call", {"name": sidebar.TOOL, "arguments": {"task_id": "WS-7"}})]
                payload = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params))
                                  + "\n" for i, (method, params) in enumerate(calls, 1))
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                line = reader.submit(proc.stdout.readline).result(timeout=16)
                self.assertTrue(line, "Host exited without a session result")
                code, out, err = json.loads(line)
                self.assertEqual(code, 0, err)
                if not occupied:
                    self.assertEqual(err.strip(), "")
                self.assertNotIn(self.base.name, err)
                messages = [json.loads(line) for line in out.splitlines()]
                self.assertEqual([m["id"] for m in messages], list(range(1, len(calls) + 1)))
                init, listing, *extra = [m["result"] for m in messages]
                self.assertEqual(init["protocolVersion"], "2025-06-18")
                tool, = listing["tools"]
                self.assertEqual(tool["name"], sidebar.TOOL)
                self.assertTrue(tool["annotations"]["readOnlyHint"])
                if query:
                    resources, page, data = extra
                    self.assertIn(sidebar.URI, [r["uri"] for r in resources["resources"]])
                    self.assertEqual(data["structuredContent"]["detail"]["task_id"], "WS-7")
                    content, = page["contents"]
                    self.assertEqual(content["uri"], sidebar.URI)
                    self.assertIn("美术审核", content["text"])
                    return content["text"]

            try:
                yield session
            finally:
                proc.stdin.close()
                try:
                    self.assertEqual(proc.wait(timeout=5), 0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    raise

    def wait_for_listener(self, port, *, listening):
        deadline = time.monotonic() + 10
        while True:
            try:
                with socket.create_connection((LOOPBACK, port), timeout=4):
                    ready = True
            except ConnectionRefusedError:
                ready = False
            if ready == listening:
                return
            if time.monotonic() >= deadline:
                self.fail(f"Expected listener on temporary port {port}: {listening}")
            time.sleep(0.1)

    def test_background_survives_reconnect_and_exits_with_host(self):
        before = self.snapshot()
        with socket.socket() as reservation:
            reservation.bind((LOOPBACK, 0))
            port = reservation.getsockname()[1]
        try:
            with self.host(port) as session:
                session(query=False)  # No tool call or resource read to trigger startup.
                self.wait_for_listener(port, listening=True)
                status, html = request(port, "/")
                self.assertEqual(status, 200)
                self.assertIn("协作库", html)
                self.assertEqual(session(), html)
                status, body = request(port, "/api/console")
                self.assertEqual(status, 200)
                snapshot = json.loads(body)
                self.assertEqual([t["task_id"] for t in snapshot["tasks"]], ["WS-7"])
                self.assertEqual(snapshot["reports"][0]["role"], "美术")
                for secret in (sidebar.SID, sidebar.THREAD, self.base.name, "private-"):
                    self.assertNotIn(secret, body)
                self.assertEqual(request(port, "/api/console", Origin="https://other.invalid")[0], 403)
                self.assertEqual(request(port, "/api/console", **{"Sec-Fetch-Site": "cross-site"})[0], 403)
                self.assertEqual(request(port, "/api/console", Host="other.invalid")[0], 403)
                self.assertEqual(request(port, "/api/console", method="POST")[0], 403)
        finally:
            self.wait_for_listener(port, listening=False)
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind((LOOPBACK, port))
        self.assertEqual(self.snapshot(), before)

    def test_occupied_port_keeps_original_service_and_sidebar(self):
        class OtherService(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        before = self.snapshot()
        with ThreadingHTTPServer((LOOPBACK, 0), OtherService) as other:
            thread = Thread(target=other.serve_forever, daemon=True)
            thread.start()
            try:
                with self.host(other.server_port) as session:
                    session(occupied=True)
                    self.assertEqual(request(other.server_port, "/"), (204, ""))
                self.assertEqual(request(other.server_port, "/api/console"), (204, ""))
            finally:
                other.shutdown()
                thread.join(timeout=5)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
