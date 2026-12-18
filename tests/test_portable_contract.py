from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class PortableContractTests(unittest.TestCase):
    def setUp(self):
        scratch_root = ROOT / ".scratch"
        scratch_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="portable-", dir=scratch_root)
        self.root = Path(self.temp.name) / "install"
        self.root.mkdir()
        for directory in ("plugins/control-console", "tools/workflow-runtime", "tools/workflow-quality", "scripts"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        shutil.copytree(ROOT / "plugins/control-console", self.root / "plugins/control-console", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "tests"))
        shutil.copytree(ROOT / "tools/workflow-runtime", self.root / "tools/workflow-runtime", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "tests"))
        shutil.copy2(ROOT / "tools/workflow-quality/read_coordination_delta.py",
                     self.root / "tools/workflow-quality/read_coordination_delta.py")
        shutil.copy2(ROOT / "scripts/configure_local.py", self.root / "scripts/configure_local.py")
        subprocess.run([sys.executable, str(self.root / "scripts/configure_local.py"), "--root", str(self.root)],
                       check=True, capture_output=True, text=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_initializer_is_idempotent_and_uses_empty_allowlists(self):
        config = json.loads((self.root / "var/config/workflow-service.json").read_text(encoding="utf-8"))
        self.assertEqual(config["bindings"], [])
        self.assertEqual(config["max_executor_calls"], 0)
        before = (self.root / "var/config/board-bindings.json").read_bytes()
        subprocess.run([sys.executable, str(self.root / "scripts/configure_local.py"), "--root", str(self.root)],
                       check=True, capture_output=True, text=True)
        self.assertEqual(before, (self.root / "var/config/board-bindings.json").read_bytes())
        checked = subprocess.run([sys.executable, str(self.root / "scripts/configure_local.py"),
            "--root", str(self.root), "--check"], check=True, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(json.loads(checked.stdout)["execution_authorization"], "not_created_by_initializer")

    def test_initializer_interruption(self):
        script = """import os, sys
from pathlib import Path
sys.path[:0] = ['scripts','tools/workflow-runtime']
import configure_local as c
from workflow_runtime import Workflow
if sys.argv[1]=='json':
    def partial(value, stream, **kwargs):
        stream.write('{')
        stream.flush()
        os._exit(72)
    c.json.dump = partial
else:
    connect=Workflow._connect
    def interrupted(self):
        db=connect(self)
        db.set_trace_callback(lambda sql: os._exit(72) if 'CREATE TABLE IF NOT EXISTS recovery_events' in sql else None)
        return db
    Workflow._connect=interrupted
c.initialize(Path.cwd(),Path(sys.executable))
"""
        roles = self.root / "var/board/roles.json"
        database = self.root / "var/workflow.sqlite3"
        config = self.root / "var/config/board-bindings.json"
        before = config.read_bytes()
        for stage, path in (("json", roles), ("db", database)):
            path.unlink()
            result = subprocess.run([sys.executable,"-B","-c",script,stage],cwd=self.root,timeout=20)
            self.assertEqual(result.returncode,72)
            self.assertFalse(path.exists())
            subprocess.run([sys.executable,"-B","scripts/configure_local.py","--root","."],
                           cwd=self.root,check=True,capture_output=True,timeout=20)
            self.assertEqual(config.read_bytes(),before)
            self.assertEqual(json.loads(roles.read_bytes()),[])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(),("ok",))
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_events").fetchone(),(0,))

    def test_initializer_orphan_log_and_competing_writer(self):
        database = self.root / "var/workflow.sqlite3"
        database.unlink()
        log = database.with_name("workflow.sqlite3-wal")
        log.write_bytes(b"preserve")
        result = subprocess.run([sys.executable,"-B","scripts/configure_local.py","--root","."],
                                cwd=self.root,capture_output=True,timeout=20)
        self.assertNotEqual(result.returncode,0)
        self.assertFalse(database.exists())
        self.assertEqual(log.read_bytes(),b"preserve")
        log.unlink()
        roles = self.root / "var/board/roles.json"
        roles.unlink()
        script = """import sys,subprocess
from pathlib import Path
sys.path.insert(0,'scripts')
import configure_local as c
publish=c._publish
def competing(staged,path):
    if path.name=='roles.json':
        subprocess.run([sys.executable,'-B','-c', '''from pathlib import Path
Path('var/board/roles.json').write_bytes(b'[{"role":"custom"}]')'''],check=True)
    return publish(staged,path)
c._publish=competing
assert c.initialize(Path.cwd(),Path(sys.executable))['var/board/roles.json']=='preserved'
"""
        subprocess.run([sys.executable,"-B","-c",script],cwd=self.root,check=True,timeout=20)
        self.assertEqual(json.loads(roles.read_bytes()),[{"role":"custom"}])

    def test_local_workflow_and_disabled_dispatch(self):
        sys.path.insert(0, str(self.root / "tools/workflow-runtime"))
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from workflow_runtime import Workflow
        from thread_dispatch import ThreadDispatch
        database = self.root / "var/workflow.sqlite3"
        self.assertEqual(Workflow(database).list_tasks("pending"), [])
        self.assertEqual(ThreadDispatch(self.root).dispatch_pending(Workflow(database), "synthetic-owner")["state"],
                         "unconfigured")

    def test_empty_service_configuration_never_constructs_executor(self):
        sys.path.insert(0, str(self.root / "tools/workflow-runtime"))
        import workflow_service
        with patch.object(workflow_service, "_default_executor_factory", side_effect=AssertionError("must_not_run")):
            result = workflow_service.run_service(self.root / "var/config/workflow-service.json", max_runtime_seconds=5)
        self.assertEqual(result["status"], "max_executor_calls_reached")
        self.assertEqual(result["executor_calls"], 0)

    def test_empty_board_bindings_do_not_read_or_publish(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from board_sync import BoardSync
        board = BoardSync(self.root, self.root / "var/config/board-bindings.json")
        roles_path = self.root / "var/board/roles.json"
        roles_path.write_text(json.dumps([{"role": "synthetic-role",
            "thread_id": "11111111-1111-4111-8111-111111111111"}]), encoding="utf-8")
        self.assertEqual(board.roles_path, roles_path.resolve())
        self.assertIn(("synthetic-role", "11111111-1111-4111-8111-111111111111"), board._roles())
        self.assertEqual(board._matching_bindings(object()), ([], []))
        self.assertEqual(board.flush(object())["state"], "unconfigured")

    def test_scoped_board_flush_selects_latest_exact_handoff_and_rejects_wrong_binding(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from board_sync import BoardSync, BoardSyncError

        synthetic_thread = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        task_id = "synthetic-target"
        role = "synthetic-role"
        worker = "synthetic-worker"
        acceptor = "synthetic-owner"
        roles_path = self.root / "var/board/roles.json"
        roles_path.write_text(json.dumps([{"role": role, "thread_id": synthetic_thread}],
                                         ensure_ascii=False), encoding="utf-8")
        bindings_path = self.root / "var/config/board-bindings.json"
        bindings_path.write_text(json.dumps({"schema_version": 1, "bindings": [{
            "role": role, "thread_id": synthetic_thread,
            "tasks": [{"task_id": task_id, "worker": worker, "acceptor": acceptor}]}]},
            ensure_ascii=False), encoding="utf-8")

        def handoff(name, created, ids, task_rows=None):
            payload = {"role": role, "thread_id": synthetic_thread, "task_ids": list(ids),
                       "task_refs": [{"task_id": value, "generation": 1,
                                      "scope_version": "v1", "status": "submitted"} for value in ids],
                       "tasks": task_rows if task_rows is not None else [{"id": value} for value in ids]}
            return {"handoff_id": name, "payload": payload, "state": "pending",
                    "created_at": created, "updated_at": created}

        class FixtureWorkflow:
            def __init__(self):
                # An unrelated same-recipient snapshot precedes two matching
                # snapshots, with the newest match last in the runtime order.
                self.handoffs = [handoff("unrelated", 1, ["synthetic-other"]),
                                 handoff("older", 2, [task_id]), handoff("latest", 3, [task_id])]
                self.reserved = []
                self.queries = []

            def list_board(self, task_ids=None):
                allowed = set(task_ids or [])
                rows = [{"task_id": task_id, "worker": worker, "acceptor": acceptor}]
                return {"tasks": [row for row in rows if row["task_id"] in allowed]}

            def list_handoffs(self, *, state, recipient, kind, task_ids, limit):
                self.queries.append((state, recipient, kind, list(task_ids), limit))
                # Match runtime behavior: candidate SQL limit, then a Python
                # subset filter on task_refs for board_sync rows.
                allowed = set(task_ids)
                rows = [row for row in self.handoffs if row["state"] == state
                        and row["payload"]["thread_id"] == recipient][:limit]
                return [row for row in rows if {ref["task_id"] for ref in row["payload"]["task_refs"]}
                        .issubset(allowed)]

            def reserve_board_publish(self, handoff_id, owner):
                row = next(item for item in self.handoffs if item["handoff_id"] == handoff_id)
                self.reserved.append(handoff_id)
                row["state"] = "sending"
                return {"reserved": True, "handoff": row}

            def record_board_publish(self, handoff_id, owner, outcome, receipt):
                row = next(item for item in self.handoffs if item["handoff_id"] == handoff_id)
                row["state"] = outcome
                return {"state": outcome}

        workflow = FixtureWorkflow()
        published = []
        board = BoardSync(self.root, bindings_path,
            publish_cli=lambda payload: (published.append(payload) or ("submitted", {})),
            can_publish=lambda: True)
        with self.assertRaisesRegex(BoardSyncError, "task_ids_not_exact_configured_binding"):
            board.flush(workflow, task_ids=["synthetic-other"])
        result = board.flush(workflow, task_ids=[task_id])
        self.assertEqual(result["considered"], 1)
        self.assertEqual(workflow.reserved, ["latest"])
        self.assertEqual([row["id"] for row in published[0]["tasks"]], [task_id])
        self.assertEqual(workflow.handoffs[0]["state"], "pending")
        self.assertEqual(workflow.handoffs[1]["state"], "pending")
        self.assertEqual(workflow.handoffs[2]["state"], "submitted")

    def test_board_flush_default_and_mcp_schema_handler_scope_are_connected(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        sys.modules.pop("board_sync", None)
        sys.modules.pop("server", None)
        from server import ControlConsole, HANDLERS, TOOL_DEFS

        schema = next(tool["inputSchema"] for tool in TOOL_DEFS
                      if tool["name"] == "workflow_board_flush")
        self.assertEqual(set(schema["properties"]), {"limit", "task_ids"})
        self.assertTrue(schema["properties"]["task_ids"]["uniqueItems"])
        self.assertEqual(HANDLERS["workflow_board_flush"][1:], ({"limit", "task_ids"}, set()))

        calls = []
        class FlushStub:
            def flush(self, workflow, limit=100, task_ids=None):
                calls.append((limit, task_ids))
                return {"considered": 0, "results": []}
        console = ControlConsole.__new__(ControlConsole)
        console.board_sync = FlushStub()
        console.workflow = object()
        handler, allowed, required = HANDLERS["workflow_board_flush"]
        self.assertEqual((allowed, required), ({"limit", "task_ids"}, set()))
        for args in ({}, {"task_ids": ["synthetic-target"]}):
            self.assertEqual(handler(console, args), {"considered": 0, "results": []})
        self.assertEqual(calls, [(100, None), (100, ["synthetic-target"])])
        sys.modules.pop("server", None)
        sys.modules.pop("board_sync", None)

    def test_board_status_health_uses_one_api_snapshot_for_all_bindings_and_recovers(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        for name in ("server", "board_sync", "board_readback"):
            sys.modules.pop(name, None)
        from board_readback import BoardReadback
        from server import ControlConsole

        bindings = [
            {"role": "synthetic-role-a", "thread_id": "synthetic-thread-a", "task_ids": ["synthetic-task-a"],
             "tasks": [{"task_id": "synthetic-task-a", "worker": "synthetic-worker", "acceptor": "synthetic-owner-a"}]},
            {"role": "synthetic-role-b", "thread_id": "synthetic-thread-b", "task_ids": ["synthetic-task-b"],
             "tasks": [{"task_id": "synthetic-task-b", "worker": "synthetic-worker", "acceptor": "synthetic-owner-b"}]},
        ]
        class Board:
            def __init__(self): self.task_state = {"last_valid_action_at": 123, "state": "pending"}
            def status(self, workflow, limit):
                return {"bindings": [{"role": row["role"], "thread_id": row["thread_id"],
                    "task_ids": row["task_ids"], "acceptors": [row["tasks"][0]["acceptor"]]} for row in bindings],
                    "handoff_summary": {"sampled": 1, "counts_are_totals": False},
                    "handoffs": [{"state": "pending", "acceptors": ["synthetic-owner-a"],
                                  "next_action": "explicit synthetic action"}]}
            def _matching_bindings(self, workflow): return bindings, []
            def configured_bindings(self): return bindings
        responses = [
            (503, {"content-type": "text/plain"}, b"unavailable"),
            (200, {"content-type": "application/json"}, json.dumps({"schema_version": 1,
             "progress_cards": [{"role": row["role"], "thread_id": row["thread_id"],
                 "report_id": "synthetic-report-" + row["role"], "tasks": [{"id": row["task_ids"][0]}]}
                 for row in bindings]}).encode("utf-8")),
        ]
        http_calls = []
        def get_snapshot():
            http_calls.append(True)
            return responses.pop(0)
        console = ControlConsole.__new__(ControlConsole)
        console.board_sync = Board()
        console.board_readback = BoardReadback(http_get=get_snapshot)
        console.workflow = object()
        first = console.board_status({})
        self.assertEqual(len(http_calls), 1)
        second = console.board_status({})
        self.assertEqual(len(http_calls), 2)
        self.assertEqual(first["api_health"]["state"], "unavailable")
        self.assertEqual(first["api_health"]["checks"][0]["reason"], "board_http_unavailable")
        self.assertEqual(second["api_health"]["state"], "healthy")
        self.assertEqual(second["api_health"]["sampled_bindings"], 2)
        self.assertEqual(console.board_sync.task_state, {"last_valid_action_at": 123, "state": "pending"})
        sys.modules.pop("server", None)
        sys.modules.pop("board_sync", None)
        sys.modules.pop("board_readback", None)

    def test_portable_status_has_safe_sampled_outbox_and_cli_error_categories(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        sys.modules.pop("board_sync", None)
        from board_sync import BoardSync

        role, thread_id = "synthetic-role", "synthetic-thread"
        task_id = "synthetic-task"
        worker, acceptor = "synthetic-worker", "synthetic-owner"
        roles = self.root / "var/board/roles.json"
        roles.write_text(json.dumps([{"role": role, "thread_id": thread_id}]), encoding="utf-8")
        binding_path = self.root / "var/config/board-bindings.json"
        binding_path.write_text(json.dumps({"schema_version": 1, "bindings": [{"role": role,
            "thread_id": thread_id, "tasks": [{"task_id": task_id, "worker": worker, "acceptor": acceptor}]}]}),
            encoding="utf-8")
        payload = {"role": role, "thread_id": thread_id, "task_ids": [task_id],
                   "task_refs": [{"task_id": task_id}], "tasks": [{"id": task_id}]}
        class Workflow:
            def __init__(self):
                self.rows = [
                    {"handoff_id": "synthetic-pending", "payload": payload, "state": "pending", "updated_at": 1},
                    {"handoff_id": "synthetic-old-failure", "payload": payload, "state": "failed", "updated_at": 2,
                     "receipt": {"reason": "reported_at_conflict", "exit_code": 1, "detail": "synthetic-private"}},
                    {"handoff_id": "synthetic-submitted", "payload": payload, "state": "submitted", "updated_at": 3},
                    {"handoff_id": "synthetic-unknown", "payload": payload, "state": "unknown", "updated_at": 4,
                     "receipt": {"reason": "synthetic-private", "body": "synthetic-private"}},
                ]
                self.mutations = 0
            def list_board_bindings(self):
                return [{"role": role, "thread_id": thread_id, "task_ids": [task_id], "updated_at": 12}]
            def list_board(self, task_ids=None):
                return {"tasks": [{"task_id": task_id, "worker": worker, "acceptor": acceptor}]}
            def list_handoffs(self, *, state, recipient, kind, task_ids, limit):
                allowed = set(task_ids)
                return [row for row in self.rows[:limit]
                        if {ref["task_id"] for ref in row["payload"]["task_refs"]}.issubset(allowed)]
        workflow = Workflow()
        board = BoardSync(self.root, binding_path, can_publish=lambda: True)
        result = board.status(workflow, limit=3)
        self.assertEqual(result["handoff_summary"]["sampled"], 3)
        self.assertFalse(result["handoff_summary"]["counts_are_totals"])
        self.assertIn("覆盖未知", result["handoff_summary"]["coverage_note"])
        self.assertEqual(result["bindings"][0]["acceptors"], [acceptor])
        failed = next(row for row in result["handoffs"] if row["handoff_id"] == "synthetic-old-failure")
        self.assertEqual(failed["classification"], "historical_failure")
        self.assertEqual(failed["acceptors"], [acceptor])
        self.assertIn("保留此失败历史", failed["next_action"])
        self.assertNotIn("synthetic-private", json.dumps(result, ensure_ascii=False))
        self.assertEqual(workflow.mutations, 0)

        cli = self.root / "web-board/submit_progress.py"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text("# fixture CLI\n", encoding="utf-8")
        conflict = SimpleNamespace(returncode=1,
            stdout=json.dumps({"error": "HTTP 409 Conflict: reported_at is older than the latest report for this role"}),
            stderr="synthetic-private")
        with patch("board_sync.subprocess.run", return_value=conflict):
            outcome, receipt = board._publish_cli({"role": role})
        self.assertEqual(outcome, "failed")
        self.assertEqual(receipt, {"exit_code": 1, "reason": "reported_at_conflict"})
        self.assertNotIn("synthetic-private", json.dumps(receipt))
        self.assertNotIn("http_status", receipt)
        sys.modules.pop("board_sync", None)

    def test_board_publish_probe_validates_loopback_url(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from board_sync import BoardSync
        with patch.dict(os.environ, {"NAICONSOLES_BOARD_URL": "http://127.0.0.1:4837/api/progress"}), \
                patch("board_sync.http.client.HTTPConnection") as connect:
            response=connect.return_value.getresponse.return_value
            response.status=200
            response.getheader.return_value="report-submission"
            self.assertTrue(BoardSync._can_publish())
            connect.assert_called_once_with("127.0.0.1",4837,timeout=1)
            connect.return_value.request.assert_called_once_with("HEAD","/api/progress")
            for capability in (None,"read-only"):
                response.getheader.return_value=capability
                self.assertFalse(BoardSync._can_publish())
        with patch.dict(os.environ, {"NAICONSOLES_BOARD_URL": "http://example.invalid:4837/api/progress"}), \
                patch("board_sync.http.client.HTTPConnection") as connect:
            self.assertFalse(BoardSync._can_publish())
            connect.assert_not_called()

    def test_server_reports_missing_execution_pointer_and_intake(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from server import ControlConsole
        console = ControlConsole(self.root, self.root / "var/workflow.sqlite3")
        self.assertEqual(console.board_sync.roles_path, (self.root / "var/board/roles.json").resolve())
        self.assertEqual(console.execution_control({"action": "status"})["status"], "configuration_error")
        self.assertEqual(console.intake_control({"action": "status"})["status"], "unconfigured")

    def test_mcp_stdio_entry_lists_tools_with_local_empty_state(self):
        server = self.root / "plugins/control-console/server.py"
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        process = subprocess.run([sys.executable, str(server), "--project-root", str(self.root),
            "--state", "var/workflow.sqlite3", "--board-bindings", "var/config/board-bindings.json",
            "--board-roles", "var/board/roles.json", "--dispatch-bindings", "var/config/dispatch-bindings.json"],
            cwd=self.root, input=json.dumps(request) + "\n", capture_output=True, text=True, encoding="utf-8", check=True)
        reply = json.loads(process.stdout.splitlines()[0])
        names = {item["name"] for item in reply["result"]["tools"]}
        self.assertIn("workflow_submit_package", names)
        self.assertIn("workflow_execution_control", names)
        self.assertIn("intake_control", names)


if __name__ == "__main__":
    unittest.main()
