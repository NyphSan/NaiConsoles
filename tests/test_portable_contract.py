from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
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

    def test_board_publish_probe_validates_loopback_url(self):
        sys.path.insert(0, str(self.root / "plugins/control-console"))
        from board_sync import BoardSync
        with patch.dict(os.environ, {"NAICONSOLES_BOARD_URL": "http://127.0.0.1:4837/api/progress"}), \
                patch("board_sync.socket.create_connection") as connect:
            self.assertTrue(BoardSync._can_publish())
            connect.assert_called_once_with(("127.0.0.1", 4837), timeout=1)
        with patch.dict(os.environ, {"NAICONSOLES_BOARD_URL": "http://example.invalid:4837/api/progress"}), \
                patch("board_sync.socket.create_connection") as connect:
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
