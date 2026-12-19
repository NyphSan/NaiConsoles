"""Exercise the workspace MCP entry point against disposable, non-default paths."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ENTRY = Path(__file__).resolve().parents[1] / "scripts/workspace_sidebar.py"
TOOL = "open_nai_console_preview"
URI = "ui://nai-sidebar-preview/home"
THREAD = "11111111-1111-4111-8111-111111111111"
SID = "win:S-1-5-21-111-222-333-1001"


class WorkspaceSidebar(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "项目 空间"
        self.state = self.root / "原有数据" / "tasks.sqlite3"
        self.board = self.root / "岗位 看板"
        self.state.parent.mkdir(parents=True)
        (self.board / "progress").mkdir(parents=True)
        with closing(sqlite3.connect(self.state)) as db:
            db.executescript("""
                CREATE TABLE tasks(task_id TEXT PRIMARY KEY,worker,acceptor,status,scope_version,
                  package_generation,dependencies,accepted_by,accepted_at,created_at,updated_at,
                  payload,claim_token,package_ref);
                CREATE TABLE workflow_events(event_seq INTEGER PRIMARY KEY,task_id,kind,actor,
                  created_at,package_generation,payload);
            """)
            db.execute("""INSERT INTO tasks VALUES ('WS-7','artist',?,'result','v2',2,'[]',
                       NULL,NULL,1,2,?,?,?)""", (SID, '{"raw":"private-task"}',
                       "private-claim", str(self.root / "private-ref")))
            db.execute("INSERT INTO workflow_events VALUES (1,'WS-7','result',?,2,2,?)",
                       (SID, '{"raw":"private-event"}'))
            db.commit()
        role = dict(role="美术", thread_id=THREAD)
        key = THREAD + ":美术"
        report = dict(**role, reported_at="2026-12-19T00:00:00Z", coverage_note="private-report")
        task = dict(**role, id="WS-7", scope_version="v2", package_generation=2,
                    report_id="r1", evidence=["private-evidence"])
        current = dict(schema_version=1, reports={"r1": report}, role_latest={key: "r1"},
                       tasks={key + ":WS-7": task})
        (self.board / "roles.json").write_text(json.dumps([role]), encoding="utf8")
        (self.board / "progress/current.json").write_text(json.dumps(current), encoding="utf8")

    def invoke(self, requests, *, state=None, board=None):
        args = [sys.executable, "-B", "-X", "utf8", str(ENTRY), "--project-root", str(self.root),
                "--state", str(state or self.state), "--board", str(board or self.board)]
        lines = [json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params))
                 for i, (method, params) in enumerate(requests, 1)]
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ}
        env.update(HOME=str(self.base), USERPROFILE=str(self.base), CODEX_HOME=str(self.base / "codex"),
                   TMP=str(self.base), TEMP=str(self.base))
        return subprocess.run(args, input="\n".join(lines) + "\n", encoding="utf8", env=env,
                              cwd=self.base, capture_output=True, timeout=12)

    def snapshot(self):
        return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
                for p in self.root.rglob("*")}

    def test_stdio_global_read_only(self):
        before = self.snapshot()
        calls = [("initialize", {"protocolVersion": "2025-06-18"}), ("tools/list", {}),
                 ("resources/list", {}), ("resources/read", {"uri": URI}),
                 ("tools/call", {"name": TOOL, "arguments": {"task_id": "WS-7"}}),
                 ("tools/call", {"name": TOOL, "arguments": {"state": "override"}})]
        result = self.invoke(calls)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        messages = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([m["id"] for m in messages], list(range(1, len(calls) + 1)))
        init, listing, resources, page, query = [m["result"] for m in messages[:-1]]
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        tool, = listing["tools"]
        self.assertEqual(tool["name"], TOOL)
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertEqual(tool["_meta"]["ui"]["resourceUri"], URI)
        self.assertIn({"type": "global"}, tool["_meta"]["openai/ui"]["entrypoints"])
        self.assertIn(URI, [r["uri"] for r in resources["resources"]])
        content, = page["contents"]
        self.assertEqual(content["uri"], URI)
        self.assertIn("美术审核", content["text"])
        self.assertNotIn("ReviewTask.cmd", content["text"])
        data = query["structuredContent"]
        self.assertEqual(data["total"], 1)
        self.assertEqual([t["task_id"] for t in data["tasks"]], ["WS-7"])
        self.assertEqual(data["detail"]["history"][0]["kind"], "result")
        report, = data["reports"]
        self.assertEqual((report["role"], report["reported"]), ("美术", True))
        self.assertEqual(report["entries"], [dict(task_id="WS-7", link="linked",
                                                  scope_version="v2", package_generation=2)])
        self.assertIn("error", messages[-1])
        output = json.dumps(messages, ensure_ascii=False) + result.stderr
        for secret in (THREAD, SID, self.base.name, "private-task", "private-event", "private-claim",
                       "private-ref", "private-report", "private-evidence", '"payload"', '"claim_token"'):
            self.assertNotIn(secret, output, secret)

    def assert_rejected(self, **kwargs):
        result = self.invoke([("tools/call", {"name": TOOL, "arguments": {}})], **kwargs)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("structuredContent", result.stdout)

    def test_existing_paths_outside_project_rejected(self):
        outside = self.base / "elsewhere.sqlite3"
        shutil.copyfile(self.state, outside)
        other = self.base / "elsewhere"
        shutil.copytree(self.board, other)
        self.assert_rejected(state=outside)
        self.assert_rejected(board=other)

    def test_linked_board_rejected(self):
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.board, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            # A junction also works on Windows hosts without symlink privileges.
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(self.board)],
                           check=True, capture_output=True, timeout=5)
        self.assertEqual(alias.resolve(), self.board)
        self.assert_rejected(board=alias)


if __name__ == "__main__":
    unittest.main()
