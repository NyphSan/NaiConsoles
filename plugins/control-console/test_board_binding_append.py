import json
from pathlib import Path
import tempfile
import unittest

from board_sync import BoardSyncError, append_binding_tasks


class AppendBindingTasksTests(unittest.TestCase):
    def _path(self, root: Path) -> Path:
        path = root / "bindings.json"
        path.write_text(json.dumps({"schema_version": 1, "bindings": [
            {"role": "role", "thread_id": "thread", "tasks": [
                {"task_id": "old", "worker": "worker", "acceptor": "acceptor"}
            ]},
            {"role": "other", "thread_id": "other-thread", "tasks": [
                {"task_id": "keep", "worker": "w2", "acceptor": "a2"}
            ]},
        ]}), encoding="utf-8")
        return path

    def test_appends_existing_binding_and_preserves_other_binding(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._path(Path(temp))
            append_binding_tasks(path, "role", "thread", [
                {"task_id": "new", "worker": "worker", "acceptor": "acceptor"}
            ], expected_worker="worker", expected_acceptor="acceptor")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual([t["task_id"] for t in data["bindings"][0]["tasks"]], ["old", "new"])
            self.assertEqual(data["bindings"][1]["tasks"][0]["task_id"], "keep")

    def test_rejects_missing_binding_duplicate_and_identity_mismatch_without_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = self._path(Path(temp))
            before = path.read_bytes()
            cases = [
                ("missing", "thread", [{"task_id": "x", "worker": "w", "acceptor": "a"}], "board_binding_not_found"),
                ("role", "thread", [{"task_id": "old", "worker": "worker", "acceptor": "acceptor"}], "board_task_duplicate_or_identity_invalid"),
                ("role", "thread", [{"task_id": "x", "worker": "wrong", "acceptor": "acceptor"}], "board_worker_mismatch"),
                ("role", "thread", [{"task_id": "x", "worker": "worker", "acceptor": "wrong"}], "board_acceptor_mismatch"),
            ]
            for role, thread, tasks, error in cases:
                with self.assertRaisesRegex(BoardSyncError, error):
                    append_binding_tasks(path, role, thread, tasks,
                                         expected_worker="worker", expected_acceptor="acceptor")
                self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
