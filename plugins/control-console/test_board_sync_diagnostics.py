"""Synthetic regression tests for explicit unbound-task diagnostics."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from board_sync import BoardSync


class Projection:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[list[str]] = []
        self.bound: list[tuple[str, str, list[str], str]] = []

    def list_board(self, task_ids=None):
        ids = list(task_ids or [])
        self.calls.append(ids)
        if self.fail:
            raise RuntimeError("synthetic projection unavailable")
        rows = {
            "demo-unbound-task": {
                "task_id": "demo-unbound-task",
                "scope_version": "demo-v1",
                "worker": "demo-worker",
                "acceptor": "demo-owner",
            }
        }
        return {"tasks": [rows[task_id] for task_id in ids if task_id in rows]}

    def bind_board(self, role, thread_id, task_ids, actor):
        self.bound.append((role, thread_id, list(task_ids), actor))


class BoardSyncDiagnosticsTests(unittest.TestCase):
    def _sync(self, root: Path, *, configured: bool, projection: Projection):
        bindings_path = root / "board-bindings.json"
        roles_path = root / "roles.json"
        if configured:
            bindings_path.write_text(json.dumps({
                "schema_version": 1,
                "bindings": [{
                    "role": "demo-role",
                    "thread_id": "demo-thread",
                    "tasks": [{
                        "task_id": "demo-configured-task",
                        "worker": "demo-worker",
                        "acceptor": "demo-owner",
                    }],
                }],
            }), encoding="utf-8")
            roles_path.write_text(json.dumps([{
                "role": "demo-role",
                "thread_id": "demo-thread",
            }]), encoding="utf-8")
        else:
            bindings_path.write_text(json.dumps({"schema_version": 1, "bindings": []}),
                                     encoding="utf-8")
        published: list[dict] = []

        def publish(payload):
            published.append(payload)
            return "unexpected", {}

        sync = BoardSync(root, bindings_path, publish_cli=publish, can_publish=lambda: False,
                         roles_path=roles_path)
        return sync, published

    def test_unbound_task_reports_action_and_context_without_mutation_or_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workflow = Projection()
            sync, published = self._sync(root, configured=False, projection=workflow)

            result = sync.sync_after_change(workflow, "demo-unbound-task")

        self.assertEqual(len(result), 1)
        diagnostic = result[0]
        self.assertEqual(diagnostic["state"], "board_binding_missing")
        self.assertEqual(diagnostic["context_state"], "available")
        self.assertEqual(diagnostic["task_context"], {
            "scope_version": "demo-v1",
            "worker": "demo-worker",
            "acceptor": "demo-owner",
        })
        self.assertIn("不会自动绑定或发布", diagnostic["next_action"])
        self.assertEqual(workflow.bound, [])
        self.assertEqual(published, [])

    def test_unbound_task_outside_allowlist_is_diagnosed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workflow = Projection()
            sync, published = self._sync(root, configured=True, projection=workflow)

            result = sync.sync_after_change(workflow, "demo-unbound-task")

        self.assertEqual([row["state"] for row in result], ["board_binding_missing"])
        self.assertEqual(result[0]["context_state"], "available")
        self.assertEqual(workflow.bound, [])
        self.assertEqual(published, [])

    def test_projection_failure_keeps_missing_binding_diagnostic_actionable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            workflow = Projection(fail=True)
            sync, published = self._sync(root, configured=False, projection=workflow)

            result = sync.sync_after_change(workflow, "demo-unbound-task")

        self.assertEqual(result[0]["state"], "board_binding_missing")
        self.assertEqual(result[0]["context_state"], "task_projection_unavailable")
        self.assertIn("本诊断不会自动绑定或发布", result[0]["next_action"])
        self.assertEqual(workflow.bound, [])
        self.assertEqual(published, [])


if __name__ == "__main__":
    unittest.main()
