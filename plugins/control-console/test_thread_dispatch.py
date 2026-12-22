import json
import tempfile
import unittest
from pathlib import Path

from heartbeat_policy import save_policy
from server import ControlConsole
from thread_dispatch import ThreadDispatch


class FakeWorkflow:
    def __init__(self, tasks):
        self.tasks = tasks

    def list_board(self, *, limit):
        return {"tasks": self.tasks}

    def list_proposals(self, status, limit):
        return []

    def list_handoffs(self, *, state, recipient, limit, task_ids):
        return [{"kind": "ready", "task_id": task_ids[0]}]


def make_console(root, workflow, dispatch):
    console = object.__new__(ControlConsole)
    console.project_root = root
    console.workflow = workflow
    console.thread_dispatch = dispatch
    return console


class ThreadDispatchIntegrationTests(unittest.TestCase):
    def test_unbound_submitted_task_is_visible_as_binding_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch = ThreadDispatch(root)
            workflow = FakeWorkflow([{"task_id": "TASK-A", "status": "submitted"}])
            save_policy(root, enabled=True, actor="test-owner")
            heartbeat = make_console(root, workflow, dispatch).heartbeat_tick({})
            self.assertEqual(heartbeat["decision"]["action"], "binding_review")
            self.assertEqual(heartbeat["decision"]["reason"], "eligible_tasks_unbound")
            self.assertEqual(heartbeat["decision"]["task_ids"], ["TASK-A"])

    def test_missing_bindings_are_unconfigured_in_dispatch_and_heartbeat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dispatch = ThreadDispatch(root)
            workflow = FakeWorkflow([{"task_id": "TASK-A", "status": "submitted"}])

            direct = dispatch.dispatch_pending(workflow, "heartbeat")
            self.assertEqual(direct, {
                "state": "unconfigured",
                "reason": "dispatch_allowlist_empty",
                "results": [],
            })

            save_policy(root, enabled=True, actor="test-owner")
            heartbeat = make_console(root, workflow, dispatch).heartbeat_tick({})
            self.assertEqual(heartbeat["dispatch"], {
                "state": "unconfigured",
                "reason": "dispatch_allowlist_empty",
                "results": [],
            })

    def test_binding_failure_is_isolated_and_success_is_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = root / "authority.md"
            authority.write_text("test authority\n", encoding="utf-8")
            codex = root / "codex.exe"
            codex.write_text("placeholder\n", encoding="utf-8")
            thread_db = root / "threads.sqlite"
            thread_db.write_bytes(b"placeholder")
            dispatcher_source = root / "workflow_dispatch.py"
            dispatcher_source.write_text("# fake dispatcher source\n", encoding="utf-8")
            bindings_path = root / "var" / "config" / "dispatch-bindings.json"
            bindings_path.parent.mkdir(parents=True)
            bindings_path.write_text(json.dumps([
                {"thread_id": "A", "recipient": "A", "cwd": str(root),
                 "task_ids": ["TASK-A"], "authority_ref": str(authority)},
                {"thread_id": "B", "recipient": "B", "cwd": str(root),
                 "task_ids": ["TASK-B"], "authority_ref": str(authority)},
            ]), encoding="utf-8")
            calls = []

            def pump(workflow, bindings, **kwargs):
                binding = bindings[0]
                calls.append(binding["recipient"])
                if binding["recipient"] == "B":
                    raise RuntimeError("simulated pump failure")
                return [{"handoff_id": "A", "state": "queued", "recipient": "A"}]

            dispatch = ThreadDispatch(root, pump=pump, codex_path=codex,
                                     thread_db=thread_db, bindings_path=bindings_path)
            dispatch.dispatch_path = dispatcher_source
            workflow = FakeWorkflow([
                {"task_id": "TASK-A", "status": "submitted"},
                {"task_id": "TASK-B", "status": "submitted"},
            ])

            result = dispatch.dispatch_pending(workflow, "heartbeat")
            self.assertEqual(calls, ["A", "B"])
            self.assertEqual(result["state"], "partial")
            self.assertEqual(result["results"][0]["state"], "queued")
            self.assertEqual(result["results"][1], {
                "state": "unavailable",
                "reason": "dispatch_binding_failed",
                "reason_category": "RuntimeError",
                "thread_id": "B",
                "recipient": "B",
                "task_ids": ["TASK-B"],
            })

            save_policy(root, enabled=True, actor="test-owner")
            heartbeat = make_console(root, workflow, dispatch).heartbeat_tick({})
            self.assertEqual(heartbeat["dispatch"]["state"], "partial")
            self.assertEqual(heartbeat["dispatch"]["results"][1]["recipient"], "B")

    def test_concrete_binding_gate_is_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = root / "authority.md"
            authority.write_text("test authority\n", encoding="utf-8")
            codex = root / "codex.exe"
            codex.write_text("placeholder\n", encoding="utf-8")
            thread_db = root / "threads.sqlite"
            thread_db.write_bytes(b"placeholder")
            dispatcher_source = root / "workflow_dispatch.py"
            dispatcher_source.write_text("# fake dispatcher source\n", encoding="utf-8")
            bindings_path = root / "var" / "config" / "dispatch-bindings.json"
            bindings_path.parent.mkdir(parents=True)
            bindings_path.write_text(json.dumps([{
                "thread_id": "A", "recipient": "A", "cwd": str(root),
                "task_ids": ["TASK-A"], "authority_ref": str(authority),
            }]), encoding="utf-8")

            def pump(workflow, bindings, **kwargs):
                raise ValueError("thread_missing_or_archived")

            dispatch = ThreadDispatch(root, pump=pump, codex_path=codex,
                                     thread_db=thread_db, bindings_path=bindings_path)
            dispatch.dispatch_path = dispatcher_source
            result = dispatch.dispatch_pending(
                FakeWorkflow([{"task_id": "TASK-A", "status": "submitted"}]), "heartbeat")
            self.assertEqual(result["state"], "configuration_error")
            self.assertEqual(result["results"][0]["reason"], "thread_missing_or_archived")
            self.assertEqual(result["results"][0]["reason_category"], "ValueError")


if __name__ == "__main__":
    unittest.main()
