"""Synthetic regression coverage for exact, bounded Workflow board handoffs.

The fixtures use a disposable Workflow SQLite database. No board publisher or
production binding/configuration is opened by these tests.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from unittest.mock import Mock

from board_readback import BoardReadback
from board_sync import BoardSync


def _workflow_class():
    board_source = Path(sys.modules["board_sync"].__file__).resolve()
    runtime_source = next((parent / "tools" / "workflow-runtime" / "workflow_runtime.py"
                           for parent in board_source.parents
                           if (parent / "tools" / "workflow-runtime" / "workflow_runtime.py").is_file()), None)
    if runtime_source is None:
        raise RuntimeError("matching workflow runtime source is not available from this checkout")
    spec = importlib.util.spec_from_file_location("coverage_workflow_runtime", runtime_source)
    if spec is None or spec.loader is None:
        raise RuntimeError("workflow runtime source cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Workflow


Workflow = _workflow_class()


class BoardCoverageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "artifacts").mkdir()
        self.workflow = Workflow(self.root / "workflow.sqlite3")
        for task_id in ("task-a", "task-b", "task-c"):
            self.workflow.submit({
                "task_id": task_id,
                "scope_version": "v1",
                "worker": "worker-demo",
                "acceptor": "owner-demo",
                "dependencies": [],
                "artifact_root": str(self.root / "artifacts"),
                "package_ref": f"WORKLOG#{task_id}",
            })

        self.bindings_path = self.root / "board-bindings.json"
        self.roles_path = self.root / "roles.json"
        self._write_binding("demo-role", "demo-thread", ["task-a", "task-b"])
        self.roles_path.write_text(json.dumps([{
            "role": "demo-role", "thread_id": "demo-thread"
        }]), encoding="utf-8")
        # The private source reads its historic project roles path; the public
        # source accepts an explicit roles path. Keep both fixtures equivalent.
        legacy_roles = (self.root / "outputs" / "2026-10-28-organization-foundation-assistant"
                        / "web-board" / "roles.json")
        legacy_roles.parent.mkdir(parents=True)
        legacy_roles.write_text(self.roles_path.read_text(encoding="utf-8"), encoding="utf-8")
        public_roles = self.root / "var" / "board" / "roles.json"
        public_roles.parent.mkdir(parents=True)
        public_roles.write_text(self.roles_path.read_text(encoding="utf-8"), encoding="utf-8")

        kwargs = {"publish_cli": lambda payload: ("failed", {"reason": "should_not_publish"}),
                  "can_publish": lambda: False}
        if "roles_path" in inspect.signature(BoardSync.__init__).parameters:
            kwargs["roles_path"] = self.roles_path
        self.sync = BoardSync(self.root, self.bindings_path, **kwargs)
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a", "task-b"], "owner-demo")

    def tearDown(self):
        self.workflow = None
        self.temp.cleanup()

    def _write_binding(self, role: str, thread_id: str, task_ids: list[str]):
        self.bindings_path.write_text(json.dumps({
            "schema_version": 1,
            "bindings": [{
                "role": role,
                "thread_id": thread_id,
                "tasks": [{"task_id": task_id, "worker": "worker-demo",
                           "acceptor": "owner-demo"} for task_id in task_ids],
            }],
        }), encoding="utf-8")

    def _configure_roles(self, bindings):
        self.bindings_path.write_text(json.dumps({"schema_version": 1, "bindings": bindings}),
                                      encoding="utf-8")
        roles = [{k: b[k] for k in ("role", "thread_id")} for b in bindings]
        for path in self.root.rglob("roles.json"):
            path.write_text(json.dumps(roles), encoding="utf-8")

    @staticmethod
    def _card(*ids, role="demo-role", thread="demo-thread"):
        return {"role": role, "thread_id": thread, "report_id": "report-" + role,
                "tasks": [{"id": key, "workflow_status": "submitted", "scope_version": "v1",
                           "package_generation": 1, "title": "hidden-title", "body": "hidden-body"}
                          for key in ids]}

    def _overview(self, expected, cards=(), *, calls=1, offline=False):
        payload = json.dumps({"schema_version": 1, "progress_cards": cards}).encode()
        get = Mock(return_value=(200, {"content-type": "application/json"}, payload),
                   side_effect=ConnectionError("hidden-error") if offline else None)
        result = BoardReadback(get).overview(self.workflow, self.sync, list(expected))
        self.assertEqual(get.call_count, calls)
        self.assertEqual(result["status"], "ok" if set(expected.values()) == {"matched"} else "partial")
        self.assertEqual([(row["task_id"], row["state"]) for row in result["items"]],
                         list(expected.items()))
        self.assertNotIn("hidden-", json.dumps(result))
        return result

    def test_reporting_thread_can_also_be_the_next_worker(self):
        thread = str(uuid.UUID(int=1))
        binding = self.sync.configured_bindings()[0]
        binding["thread_id"] = thread
        self._configure_roles([binding])
        self.workflow.submit({"task_id": "task-d", "scope_version": "v1", "worker": "thread:" + thread,
                              "acceptor": "owner-other", "dependencies": [],
                              "artifact_root": str(self.root / "artifacts"), "package_ref": "demo-d"})
        prior = self.bindings_path.read_bytes()
        registered = self.workflow.list_board_bindings()
        notice, = self.sync.sync_after_change(self.workflow, "task-d")
        self.assertEqual(notice["binding_conflict"], "reporting_thread_has_other_acceptor")
        self.assertEqual(self.bindings_path.read_bytes(), prior)
        self.assertEqual(self.workflow.list_board_bindings(), registered)

    def test_missing_binding_warns_of_existing_owner_without_changing_registration(self):
        self.workflow.submit({"task_id": "task-d", "scope_version": "v1", "worker": "worker-demo",
                              "acceptor": "owner-other", "dependencies": [],
                              "artifact_root": str(self.root / "artifacts"), "package_ref": "demo-d"})
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a", "task-b"], "owner-demo")
        before = self.workflow.list_board_bindings()
        notice, = self.sync.sync_after_change(self.workflow, "task-d")
        self.assertEqual(notice["state"], "board_binding_missing")
        self.assertEqual(notice["binding_conflict"], "worker_has_other_acceptor")
        same, = self.sync.sync_after_change(self.workflow, "task-c")
        self.assertNotIn("binding_conflict", same)
        self.assertEqual(self.workflow.list_board_bindings(), before)

    def test_overview_cross_role_mixed_acceptors_does_not_enable_writes(self):
        self.workflow.submit({"task_id": "task-d", "scope_version": "v1", "worker": "worker-demo",
                              "acceptor": "owner-other", "dependencies": [],
                              "artifact_root": str(self.root / "artifacts"), "package_ref": "demo-d"})
        first = self.sync.configured_bindings()[0]
        first["tasks"].append({"task_id": "task-d", "worker": "worker-demo", "acceptor": "owner-other"})
        second = {"role": "other-role", "thread_id": "other-thread",
                  "tasks": [dict(first["tasks"][0], task_id="task-c")]}
        self._configure_roles([first, second])
        before = self.workflow.list_board_bindings()
        view = self._overview({"task-d": "matched", "task-c": "matched", "task-a": "matched"},
                       [self._card("task-a", "task-b", "task-d", "hidden-row"),
                        self._card("task-c", role="other-role", thread="other-thread")])
        self.assertEqual([row["mixed_acceptors"] for row in view["items"]], [True, False, True])
        writes = self.sync.sync_after_change(self.workflow, "task-d")
        self.assertEqual([row["state"] for row in writes], ["mixed_acceptors"])
        self.assertEqual(self.workflow.list_board_bindings(), before)

    def test_overview_partial_requires_current_status_scope_and_generation(self):
        expected = {"task-b": "missing", "task-a": "matched"}
        self._overview(expected, [self._card("task-a"), self._card("task-b", thread="hidden-thread")])
        for field, value in (("workflow_status", "running"), ("scope_version", "v0"),
                             ("package_generation", 2)):
            with self.subTest(field=field):
                card = self._card("task-a", "task-b")
                card["tasks"][1][field] = value
                self._overview({**expected, "task-b": "stale"}, [card])
                del card["tasks"][1][field]
                self._overview({**expected, "task-b": "unverified"}, [card])

    def test_overview_differences_distinguish_coverage_from_version_drift(self):
        flag = "stale_in_latest_report"
        omitted = "not_in_latest_report"
        cases = [
            ({flag: True}, "stale", [omitted]),
            ({flag: True, "package_generation": 2, "scope_version": "v0", "workflow_status": "running"},
             "stale", [omitted, "workflow_status", "scope_version", "package_generation"]),
            ({flag: True, "package_generation": True}, "stale", [omitted, "invalid_package_generation"]),
            ({flag: False, "scope_version": "v0"}, "stale", ["scope_version"]),
            ({flag: 1, "workflow_status": "running"}, "unverified", ["invalid_coverage", "workflow_status"]),
            ({flag: None}, "unverified", ["invalid_coverage"]),
            ({"workflow_status": [], "scope_version": 1, "package_generation": True},
             "unverified", ["invalid_workflow_status", "invalid_scope_version", "invalid_package_generation"]),
        ]
        for changes, state, reasons in cases:
            with self.subTest(changes=changes):
                card = self._card("task-a")
                card["tasks"][0].update(changes)
                row, = self._overview({"task-a": state}, [card])["items"]
                self.assertEqual(row.get("differences"), reasons)

    def test_overview_differences_require_a_verified_row(self):
        card = self._card("task-a", "task-c")
        card["tasks"][1]["stale_in_latest_report"] = True
        expected = {"task-a": "matched", "task-b": "missing", "task-c": "unbound"}
        for row in self._overview(expected, [card])["items"]:
            self.assertNotIn("differences", row)
        del card["tasks"][0]["workflow_status"]
        row, = self._overview({"task-a": "unverified"}, [card])["items"]
        self.assertEqual(row.get("differences"), ["invalid_workflow_status"])

    def test_overview_ambiguous_and_unbound_no_transport_without_valid_scope(self):
        first = self.sync.configured_bindings()[0]
        second = {"role": "other-role", "thread_id": "other-thread", "tasks": first["tasks"][:1]}
        self._configure_roles([first, second])
        expected = {"task-a": "ambiguous", "task-c": "unbound"}
        self._overview(expected, calls=0)
        self._overview({**expected, "task-b": "matched"},
                       [self._card("task-a", "task-b", "task-c", "hidden-row")])

    def test_overview_incomplete_binding_rejects_even_valid_sibling(self):
        for field in ("worker", "acceptor"):
            with self.subTest(field=field):
                self._write_binding("demo-role", "demo-thread", ["task-a", "task-b"])
                binding = self.sync.configured_bindings()[0]
                binding["tasks"][1][field] = "wrong-identity"
                self._configure_roles([binding])
                self._overview({"task-a": "unbound"}, calls=0)

    def test_overview_invalid_requests_and_offline(self):
        get = Mock()
        reader = BoardReadback(get)
        for ids in (None, [], "task-a", [" "], [1], ["task-a", " task-a "],
                    [f"task-{i}" for i in range(101)]):
            with self.subTest(ids=ids):
                self.assertEqual(reader.overview(self.workflow, self.sync, ids)["status"], "invalid_request")
        get.assert_not_called()
        self._overview({"task-a": "unavailable", "task-c": "unbound"}, offline=True)

    def _snapshot(self, report_id: str, role: str, thread_id: str,
                  task_ids: list[str]):
        tasks = [{"id": task_id, "synthetic": True} for task_id in task_ids]
        payload = {"schema_version": 1, "role": role, "thread_id": thread_id,
                   "report_id": report_id, "tasks": tasks}
        return self.workflow.prepare_board_publish(report_id, role, thread_id, payload,
                                                   task_ids=task_ids)["handoff"]

    def _clone_rows(self, template_id: str, prefix: str, count: int,
                    first_time: float, step: float = 1.0):
        columns = ("handoff_id", "event_id", "task_id", "package_generation", "scope_version",
                   "recipient", "kind", "payload", "state", "reserved_by", "reserved_at",
                   "recorded_at", "receipt", "created_at", "updated_at")
        names = ",".join(columns)
        with closing(sqlite3.connect(self.workflow.path)) as db:
            source = db.execute(f"SELECT {names} FROM workflow_handoffs WHERE handoff_id=?",
                                (template_id,)).fetchone()
            self.assertIsNotNone(source)
            placeholders = ",".join("?" for _ in columns)
            clones = []
            for index in range(count):
                row = list(source)
                row[0] = f"{prefix}-{index:04d}"
                row[-2] = first_time + index * step
                row[-1] = first_time + index * step
                clones.append(tuple(row))
            db.executemany(f"INSERT INTO workflow_handoffs({names}) VALUES({placeholders})", clones)
            db.commit()

    def test_scoped_flush_selects_latest_complete_match_after_large_interference(self):
        # Create same-role historical subset and another role with the same
        # recipient. These records must not steal the exact configured scope.
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a"], "owner-demo")
        subset = self._snapshot("subset-template", "demo-role", "demo-thread", ["task-a"])
        self.workflow.bind_board("other-role", "demo-thread", ["task-c"], "owner-demo")
        other_role = self._snapshot("other-role-same-recipient", "other-role", "demo-thread",
                                    ["task-c"])
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a", "task-b"], "owner-demo")
        older = self._snapshot("older-complete-template", "demo-role", "demo-thread",
                               ["task-a", "task-b"])
        self._clone_rows(older["handoff_id"], "older-complete", 501, 1)
        latest = self._snapshot("latest-target", "demo-role", "demo-thread",
                                ["task-a", "task-b"])
        # 501 newer same-recipient subset records sit ahead of the exact target
        # in a newest-first raw sample. Cursor filtering must happen before limit.
        self._clone_rows(subset["handoff_id"], "newer-subset", 501, 3000)
        with closing(sqlite3.connect(self.workflow.path)) as db:
            db.execute("UPDATE workflow_handoffs SET created_at=2000,updated_at=2000 "
                       "WHERE handoff_id=?", (latest["handoff_id"],))
            db.execute("UPDATE workflow_handoffs SET created_at=0,updated_at=0 "
                       "WHERE handoff_id=?", (older["handoff_id"],))
            db.execute("UPDATE workflow_handoffs SET created_at=4000,updated_at=4000 "
                       "WHERE handoff_id=?", (other_role["handoff_id"],))
            db.commit()

        unknown = self._snapshot("unknown-target", "demo-role", "demo-thread",
                                 ["task-a", "task-b"])
        failed = self._snapshot("failed-target", "demo-role", "demo-thread",
                                ["task-a", "task-b"])
        self.workflow.reserve_board_publish(unknown["handoff_id"], "synthetic-publisher")
        self.workflow.record_board_publish(unknown["handoff_id"], "synthetic-publisher",
                                           "unknown", {"synthetic": True})
        self.workflow.reserve_board_publish(failed["handoff_id"], "synthetic-publisher")
        self.workflow.record_board_publish(failed["handoff_id"], "synthetic-publisher",
                                           "failed", {"reason": "synthetic"})
        with closing(sqlite3.connect(self.workflow.path)) as db:
            db.execute("UPDATE workflow_handoffs SET created_at=10000,updated_at=10000 "
                       "WHERE handoff_id=?", (unknown["handoff_id"],))
            db.execute("UPDATE workflow_handoffs SET created_at=10001,updated_at=10001 "
                       "WHERE handoff_id=?", (failed["handoff_id"],))
            db.commit()

        chosen: list[str] = []
        self.sync._publish_handoff = lambda workflow, row: (
            chosen.append(row["handoff_id"]) or {"handoff_id": row["handoff_id"], "state": "captured"})
        result = self.sync.flush(self.workflow, task_ids=["task-a", "task-b"])

        self.assertEqual(result["considered"], 1)
        self.assertEqual(chosen, [latest["handoff_id"]])
        self.assertNotIn(subset["handoff_id"], chosen)
        self.assertNotIn(other_role["handoff_id"], chosen)
        self.assertNotIn(unknown["handoff_id"], chosen)
        self.assertNotIn(failed["handoff_id"], chosen)

    def test_status_limit_keeps_latest_target_and_exact_scope_only(self):
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a"], "owner-demo")
        subset = self._snapshot("status-subset-template", "demo-role", "demo-thread", ["task-a"])
        self.workflow.bind_board("other-role", "demo-thread", ["task-c"], "owner-demo")
        self._snapshot("status-other-role", "other-role", "demo-thread", ["task-c"])
        self.workflow.bind_board("demo-role", "demo-thread", ["task-a", "task-b"], "owner-demo")
        older = self._snapshot("status-older-template", "demo-role", "demo-thread",
                               ["task-a", "task-b"])
        self._clone_rows(older["handoff_id"], "status-older", 501, 1)
        latest = self._snapshot("status-latest", "demo-role", "demo-thread",
                                ["task-a", "task-b"])
        self._clone_rows(subset["handoff_id"], "status-newer-subset", 501, 3000)
        with closing(sqlite3.connect(self.workflow.path)) as db:
            db.execute("UPDATE workflow_handoffs SET created_at=2000,updated_at=2000 "
                       "WHERE handoff_id=?", (latest["handoff_id"],))
            db.execute("UPDATE workflow_handoffs SET created_at=0,updated_at=0 "
                       "WHERE handoff_id=?", (older["handoff_id"],))
            db.commit()

        status = self.sync.status(self.workflow, limit=1)
        self.assertEqual(len(status["handoffs"]), 1)
        self.assertEqual(status["handoffs"][0]["handoff_id"], latest["handoff_id"])
        self.assertEqual(status["handoffs"][0]["task_ids"], ["task-a", "task-b"])

    def test_equal_timestamps_choose_deterministically_without_replaying_unknown_or_failed(self):
        first = self._snapshot("tie-first", "demo-role", "demo-thread", ["task-a", "task-b"])
        second = self._snapshot("tie-second", "demo-role", "demo-thread", ["task-a", "task-b"])
        unknown = self._snapshot("tie-unknown", "demo-role", "demo-thread", ["task-a", "task-b"])
        failed = self._snapshot("tie-failed", "demo-role", "demo-thread", ["task-a", "task-b"])
        self.workflow.reserve_board_publish(unknown["handoff_id"], "synthetic-publisher")
        self.workflow.record_board_publish(unknown["handoff_id"], "synthetic-publisher",
                                           "unknown", {"synthetic": True})
        self.workflow.reserve_board_publish(failed["handoff_id"], "synthetic-publisher")
        self.workflow.record_board_publish(failed["handoff_id"], "synthetic-publisher",
                                           "failed", {"reason": "synthetic"})
        with closing(sqlite3.connect(self.workflow.path)) as db:
            db.execute("UPDATE workflow_handoffs SET created_at=100,updated_at=100 "
                       "WHERE handoff_id IN (?,?)", (first["handoff_id"], second["handoff_id"]))
            db.commit()

        chosen: list[str] = []
        self.sync._publish_handoff = lambda workflow, row: (
            chosen.append(row["handoff_id"]) or {"handoff_id": row["handoff_id"], "state": "captured"})
        result = self.sync.flush(self.workflow, task_ids=["task-a", "task-b"])
        self.assertEqual(result["considered"], 1)
        self.assertEqual(chosen, [second["handoff_id"]])
        self.assertNotIn(unknown["handoff_id"], chosen)
        self.assertNotIn(failed["handoff_id"], chosen)

    def test_status_explains_missing_runtime_binding_and_shows_safe_pending_scope(self):
        pending = self._snapshot("runtime-binding-missing", "demo-role", "demo-thread",
                                 ["task-a", "task-b"])
        with closing(sqlite3.connect(self.workflow.path)) as db:
            db.execute("DELETE FROM workflow_board_bindings WHERE role=? AND thread_id=?",
                       ("demo-role", "demo-thread"))
            db.commit()

        status = self.sync.status(self.workflow, limit=10)
        diagnostic = next((row for row in status["configured_pending"]
                           if row.get("reason") == "runtime_binding_missing"), None)
        self.assertIsNotNone(diagnostic, status["configured_pending"])
        self.assertEqual(diagnostic.get("role"), "demo-role")
        self.assertEqual(diagnostic.get("thread_id"), "demo-thread")
        self.assertEqual(set(diagnostic.get("task_ids", [])), {"task-a", "task-b"})

        visible = [row for row in status.get("handoffs", [])
                   if row.get("handoff_id") == pending["handoff_id"]]
        if not visible:
            visible = [row for row in diagnostic.get("handoffs", [])
                       if row.get("handoff_id") == pending["handoff_id"]]
        self.assertEqual(len(visible), 1, "the same-scope pending record must remain inspectable")
        safe = visible[0]
        self.assertEqual(safe.get("state"), "pending")
        self.assertEqual(set(safe.get("task_ids", [])), {"task-a", "task-b"})
        self.assertNotIn("payload", safe)
        self.assertNotIn("tasks", safe)
        self.assertEqual(self.workflow.list_board_bindings(), [], "status must not recreate a runtime binding")


if __name__ == "__main__":
    unittest.main()
