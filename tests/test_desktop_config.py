"""Check desktop configuration without accessing the user's installation."""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("desktop", Path(__file__).resolve().parents[1] /
                                              "plugins/nai-sidebar-preview/desktop.py")
desktop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desktop)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "主控 台"
        (self.root/"web-board").mkdir(parents=True)
        (self.root/"web-board/console_host.py").touch()
        env = patch.dict(os.environ, CODEX_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def config(self, state="var/workflow.sqlite3", url="http://127.0.0.1:18768/api/progress"):
        root = self.root.as_posix()
        (self.root/"config.toml").write_text(f"""[mcp_servers.control_console]
args=["--project-root","{root}","--state","{root}/{state}"]
[mcp_servers.control_console.env]
NAICONSOLES_BOARD_URL="{url}"
""", encoding="utf-8")

    def test_movable(self):
        self.config()
        self.assertEqual(desktop.settings(), (self.root, 18768))

    def test_old_installation(self):
        self.config()
        manifest=self.root/"nai-release.json"
        manifest.write_text('{"product":"NaiConsoles","version":"0.4.2"}')
        with patch.object(desktop.subprocess,"Popen") as launch,patch.object(desktop,"HTTPConnection") as request:
            desktop.run()
            self.assertIn("侧栏缓存",desktop.read({"task_id":"private"})["error"])
            launch.assert_not_called()
            request.assert_not_called()
        manifest.write_text(desktop.json.dumps(dict(product="NaiConsoles",version=desktop.PLUGIN_VERSION)))
        self.assertEqual(desktop.settings(),(self.root,18768))

    def test_wrong_db(self):
        self.config(state="../other.sqlite3")
        with self.assertRaises(ValueError):
            desktop.settings()

    def test_invalid_service(self):
        for url in ("http://localhost:80/api/progress","http://127.0.0.1:1234/other",
                    "http://127.0.0.1:1234/api/progress?q=1"):
            self.config(url=url)
            with self.assertRaises(ValueError):
                desktop.settings()

    def test_ambiguous_flags(self):
        self.config()
        path=self.root/"config.toml"
        source=path.read_text()
        for suffix in ("--state=other","--project-root=other","--state"):
            path.write_text(source.replace('sqlite3"]','sqlite3","'+suffix+'"]'))
            with self.assertRaises(ValueError):
                desktop.settings()

    def test_move_and_linked_database(self):
        self.config()
        target=self.root.parent/"迁移 后"
        self.root.rename(target)
        self.root=target
        with patch.dict(os.environ,CODEX_HOME=str(target)):
            with self.assertRaises(OSError):
                desktop.settings()
            self.config()
            self.assertEqual(desktop.settings(),(target,18768))
            (target/"var").mkdir()
            external=target.parent/"external.db"
            external.write_bytes(b"outside")
            os.link(external,target/"var/workflow.sqlite3")
            with self.assertRaises(ValueError):
                desktop.settings()
            self.assertEqual(external.read_bytes(),b"outside")

    def test_conflicting_listener_and_revision_change(self):
        import hashlib
        from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
        import json
        import threading
        calls=[]
        expected=dict(product="NaiConsoles",schema_version=1,host_version=desktop.PLUGIN_VERSION,instance="a"*32,
                      installation=hashlib.sha256(os.path.normcase(str(self.root)).encode()).hexdigest())
        class Listener(BaseHTTPRequestHandler):
            protocol_version="HTTP/1.1"
            def log_message(self,*args):pass
            def do_GET(self):
                calls.append((self.path,self.client_address))
                data=dict(expected,**self.server.override) if self.path=="/api/identity" else dict(expected,instance="b"*32)
                body=json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length",str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        with ThreadingHTTPServer(("127.0.0.1",0),Listener) as server:
            self.config(url=f"http://127.0.0.1:{server.server_port}/api/progress")
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                for override in (dict(product="unrelated"),dict(host_version="0.3.2"),dict(schema_version=True),
                                 dict(instance="broken"),dict(installation="wrong-root")):
                    calls.clear()
                    server.override=override
                    self.assertIn("error",desktop.read({"task_id":"not-for-this-listener"}))
                    self.assertEqual([p for p,_ in calls],["/api/identity"])
                server.override={}
                calls.clear()
                self.assertIn("error",desktop.read({"task_id":"A"}))
                self.assertEqual([p for p,_ in calls],["/api/identity","/api/console?task_id=A"])
                self.assertEqual(calls[0][1],calls[1][1])
            finally:
                server.shutdown()
