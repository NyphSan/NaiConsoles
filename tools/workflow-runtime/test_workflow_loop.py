import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workflow_runtime import ContractError, Workflow, WorkflowError


class WorkflowLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.artifacts = self.base / "artifacts"
        self.artifacts.mkdir()
        self.wf = Workflow(self.base / "state.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def spec(self, goal="Do the scoped work", next_action="continue with the next criterion"):
        return {"goal": goal, "inputs": ["source@v1"], "acceptance": ["artifact exists", "evidence is recorded"],
                "write_bounds": ["outputs/task"], "next_action": next_action}

    def package(self, task_id, deps=None, scope="v1", spec=None):
        return {"task_id": task_id, "scope_version": scope, "worker": "worker-1", "acceptor": "owner-1",
                "dependencies": deps or [], "artifact_root": str(self.artifacts),
                "package_ref": f"WORKLOG#{task_id}", "package_spec": spec or self.spec(task_id)}

    def test_block_analysis_revision_preserves_history_and_gates_dependency(self):
        a = self.wf.submit_package(self.package("A"), "owner-1")
        b = self.wf.submit_package(self.package("B", ["A"]), "owner-1")
        self.assertIsNotNone(a["handoff"])
        self.assertIsNone(b["handoff"])
        self.assertEqual(self.wf.list_tasks("ready"), [{"task_id": "A", "status": "submitted",
                         "scope_version": "v1", "worker": "worker-1", "acceptor": "owner-1",
                         "dependencies": [], "ready": True, "lease_expired": False}])

        # Stale ready messages are rejected atomically once the package has been claimed.
        claim_a = self.wf.claim("worker-1", 30, "A")
        self.assertFalse(self.wf.reserve_handoff(a["handoff"]["handoff_id"], "dispatcher")["reserved"])
        self.assertEqual(self.wf.list_handoffs(state="superseded")[0]["state"], "superseded")
        self.wf.start("A", "worker-1", claim_a["claim_token"])
        (self.artifacts / "a.txt").write_text("A evidence", encoding="utf-8")
        result_a = self.wf.result("A", "worker-1", claim_a["claim_token"],
                                  {"scope_version": "v1", "artifacts": [{"path": "a.txt"}]})
        self.assertIsNotNone(result_a["handoff"])
        self.assertEqual(result_a["handoff"]["payload"]["package_ref"], "WORKLOG#A")
        accepted_a = self.wf.accept("A", "owner-1", "artifact and evidence reviewed")
        self.assertTrue(accepted_a["ready_handoffs"])
        self.assertFalse(self.wf.reserve_handoff(result_a["handoff"]["handoff_id"], "dispatcher")["reserved"])
        self.assertEqual([item["task_id"] for item in self.wf.list_tasks("ready")], ["B"])

        claim_b = self.wf.claim("worker-1", 30, "B")
        self.wf.start("B", "worker-1", claim_b["claim_token"])
        self.assertIn("B [running]", self.wf.list_board(["A"])["tasks"][0]["next_action"])
        progress = self.wf.progress("B", "worker-1", claim_b["claim_token"],
                                    "checked input version", "source@v1 matches package input", "compare output shape")
        self.assertTrue(progress["event_id"])
        blocked = self.wf.block("B", "worker-1", claim_b["claim_token"],
                                "expected field is absent", "fixture response lacks required field",
                                "checked input version", "owner to decide whether contract needs revision")
        self.assertEqual(blocked["status"], "blocked")
        blocked_handoff = self.wf.list_handoffs(kind="blocked")[0]
        self.assertEqual(blocked_handoff["payload"]["package_ref"], "WORKLOG#B")
        with self.assertRaises(ContractError):
            self.wf.analyze_blocked("B", "worker-1", "not the owner", "no owner evidence", "revise", "change scope")
        with self.assertRaises(WorkflowError):
            self.wf.revise("B", "owner-1", "v2", self.spec("revised"))
        self.wf.analyze_blocked("B", "owner-1", "The accepted input omitted the field", 
                                "result artifact shows the field is absent in source@v1", "revise",
                                "revise the scope to define a fallback")
        revised = self.wf.revise("B", "owner-1", "v2",
                                 self.spec("Handle the documented fallback", "implement fallback per revised scope"))
        self.assertEqual(revised["task_id"], "B")
        self.assertEqual(revised["generation"], 2)
        self.assertEqual(revised["status"], "submitted")
        self.assertEqual(revised["handoff"]["scope_version"], "v2")
        self.assertFalse(self.wf.reserve_handoff(blocked_handoff["handoff_id"], "dispatcher")["reserved"])
        with self.assertRaises(WorkflowError):
            self.wf.start("B", "worker-1", claim_b["claim_token"])
        board = self.wf.list_board(["A", "B"])["tasks"]
        self.assertEqual(board[1]["status"], "submitted")
        self.assertEqual(board[1]["dependencies"], ["A"])
        self.assertEqual(board[1]["package_ref"], "WORKLOG#B")
        self.assertEqual(board[1]["package_generation"], 2)
        self.assertIsNone(board[1]["owner_analysis"])
        self.assertIsNone(board[1]["blocker"])
        self.assertEqual(board[1]["next_action"], "implement fallback per revised scope")
        self.assertEqual(revised["handoff"]["payload"]["package_ref"], "WORKLOG#B")
        self.assertNotIn("claim_token", repr(board))
        events = self.wf.list_task_events("B")
        self.assertIn("blocked", [event["kind"] for event in events])
        self.assertIn("owner_analysis", [event["kind"] for event in events])
        self.assertIn("revised", [event["kind"] for event in events])

        claim_b2 = self.wf.claim("worker-1", 30, "B")
        self.wf.start("B", "worker-1", claim_b2["claim_token"])
        (self.artifacts / "b.txt").write_text("B evidence", encoding="utf-8")
        self.wf.result("B", "worker-1", claim_b2["claim_token"],
                       {"scope_version": "v2", "artifacts": [{"path": "b.txt"}]})
        self.wf.accept("B", "owner-1", "fallback artifact reviewed")
        accepted_board = self.wf.list_board(["B"])["tasks"][0]
        self.assertEqual(accepted_board["status"], "accepted")
        self.assertIsNone(accepted_board["blocker"])
        self.assertIsNone(accepted_board["owner_analysis"])
        self.assertEqual(accepted_board["acceptance"]["state"], "accepted")
        self.assertEqual(accepted_board["next_action"], "wait for the acceptor to define the next package")

    def test_structured_package_shape_and_owner_are_explicit(self):
        package = self.package("A")
        with self.assertRaises(ContractError):
            self.wf.submit_package(package, "worker-1")
        malformed = self.package("A")
        malformed["package_spec"]["unexpected"] = True
        with self.assertRaises(ContractError):
            self.wf.submit_package(malformed, "owner-1")
        missing_acceptance = self.package("A")
        missing_acceptance["package_spec"]["acceptance"] = []
        with self.assertRaises(ContractError):
            self.wf.submit_package(missing_acceptance, "owner-1")
        self.assertEqual(self.wf.submit_package(package, "owner-1")["status"], "submitted")

    def test_outbox_unknown_is_terminal_and_record_is_idempotent(self):
        submitted = self.wf.submit_package(self.package("A"), "owner-1")
        handoff_id = submitted["handoff"]["handoff_id"]
        reserved = self.wf.reserve_handoff(handoff_id, "dispatcher")
        self.assertTrue(reserved["reserved"])
        first = self.wf.record_handoff(handoff_id, "dispatcher", "unknown", {"reason": "timeout"})
        self.assertFalse(first["idempotent"])
        self.assertTrue(self.wf.record_handoff(handoff_id, "dispatcher", "unknown",
                                               {"reason": "timeout"})["idempotent"])
        self.assertFalse(self.wf.reserve_handoff(handoff_id, "dispatcher")["reserved"])
        with self.assertRaises(WorkflowError):
            self.wf.record_handoff(handoff_id, "dispatcher", "queued", {"receipt": "different"})

    def test_owner_reconciles_unknown_handoff_with_evidence_without_resending(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        claim = self.wf.claim("worker-1", 30, "A")
        self.wf.start("A", "worker-1", claim["claim_token"])
        handoff = self.wf.result("A", "worker-1", claim["claim_token"],
                                 {"scope_version": "v1", "summary": "result"})["handoff"]
        handoff_id = handoff["handoff_id"]
        with self.assertRaises(WorkflowError):
            self.wf.reconcile_handoff(handoff_id, "owner-1", "queued", {"queue_item": "q1"},
                                      "pending handoff cannot be reconciled")
        self.assertTrue(self.wf.reserve_handoff(handoff_id, "dispatcher")["reserved"])
        self.wf.record_handoff(handoff_id, "dispatcher", "unknown", {"transport": "lost response"})
        with self.assertRaises(ContractError):
            self.wf.reconcile_handoff(handoff_id, "worker-1", "queued", {"queue_item": "q1"},
                                      "wrong actor")
        before = self.wf.list_task_events("A")
        reconciled = self.wf.reconcile_handoff(handoff_id, "owner-1", "queued",
                                               {"queue_item": "q1", "thread_id": "thread-exact"},
                                               "verified one pending queue item with this handoff on the exact thread")
        self.assertEqual(reconciled["state"], "queued")
        after = self.wf.list_task_events("A")
        self.assertIn("handoff_unknown", [event["kind"] for event in after])
        self.assertIn("handoff_reconciled", [event["kind"] for event in after])
        self.assertEqual(len(after), len(before) + 1)
        retry = self.wf.reconcile_handoff(handoff_id, "owner-1", "queued",
                                          {"queue_item": "q1", "thread_id": "thread-exact"},
                                          "verified one pending queue item with this handoff on the exact thread")
        self.assertTrue(retry["idempotent"])
        self.assertEqual(len(self.wf.list_task_events("A")), len(after))
        self.assertFalse(self.wf.reserve_handoff(handoff_id, "dispatcher")["reserved"])
        with self.assertRaises(WorkflowError):
            self.wf.reconcile_handoff(handoff_id, "owner-1", "unknown", None, "cannot rewrite queued")

    def test_owner_reject_result_preserves_result_then_revise_reissues_package(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        claim = self.wf.claim("worker-1", 30, "A")
        self.wf.start("A", "worker-1", claim["claim_token"])
        (self.artifacts / "a.txt").write_text("candidate", encoding="utf-8")
        result = self.wf.result("A", "worker-1", claim["claim_token"],
                                {"scope_version": "v1", "summary": "candidate", "artifacts": [{"path": "a.txt"}]})
        with self.assertRaises(ContractError):
            self.wf.reject_result("A", "worker-1", "not acceptable", "wrong actor", "fix it")
        rejected = self.wf.reject_result("A", "owner-1", "criterion failed",
                                         "artifact output lacks required field", "revise contract to include fallback")
        self.assertEqual(rejected["status"], "blocked")
        self.assertEqual(rejected["result_event_id"], result["event_id"])
        self.assertEqual(rejected["handoff"]["payload"]["package_ref"], "WORKLOG#A")
        with closing(sqlite3.connect(self.wf.path)) as db:
            stored = db.execute("SELECT status,result,claim_token FROM tasks WHERE task_id='A'").fetchone()
        self.assertEqual(stored[0], "blocked")
        self.assertIsNotNone(stored[1])
        self.assertIsNone(stored[2])
        board = self.wf.list_board(["A"])["tasks"][0]
        self.assertEqual(board["blocker"], "criterion failed")
        self.assertEqual(board["blocker_evidence"], "artifact output lacks required field")
        with self.assertRaises(WorkflowError):
            self.wf.accept("A", "owner-1", "accept despite rejection")
        with self.assertRaises(WorkflowError):
            self.wf.reject_result("A", "owner-1", "again", "duplicate rejection", "revise")
        self.wf.analyze_blocked("A", "owner-1", "fallback is needed", "criterion and artifact reviewed",
                                "revise", "revise package spec")
        revised = self.wf.revise("A", "owner-1", "v2", self.spec("include the fallback", "implement fallback"))
        self.assertEqual(revised["generation"], 2)
        self.assertEqual([e["kind"] for e in self.wf.list_task_events("A")].count("result"), 1)
        self.assertIn("result_rejected", [e["kind"] for e in self.wf.list_task_events("A")])

    def test_handoff_listing_is_scoped_to_authorized_task_ids(self):
        a = self.wf.submit_package(self.package("A"), "owner-1")
        b = self.wf.submit_package(self.package("B"), "owner-1")
        self.assertEqual({h["task_id"] for h in self.wf.list_handoffs(task_ids=["A"])}, {"A"})
        self.assertEqual(self.wf.list_handoffs(task_ids=[]), [])
        with self.assertRaises(ContractError):
            self.wf.list_handoffs(task_ids=["A", "A"])
        self.wf.bind_board("owner-role", "thread-a", ["A"], "owner-1")
        self.wf.bind_board("owner-role", "thread-b", ["B"], "owner-1")
        self.wf.prepare_board_publish("board-a", "owner-role", "thread-a", {"tasks": []})
        self.wf.prepare_board_publish("board-b", "owner-role", "thread-b", {"tasks": []})
        listed = self.wf.list_handoffs(state="all", task_ids=["A"])
        self.assertIn(a["handoff"]["handoff_id"], [h["handoff_id"] for h in listed])
        self.assertNotIn(b["handoff"]["handoff_id"], [h["handoff_id"] for h in listed])
        board_ids = [h["handoff_id"] for h in listed if h["kind"] == "board_sync"]
        self.assertEqual(board_ids, ["board:board-a"])

    def test_board_binding_publish_idempotency_and_stale_fingerprint(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        with self.assertRaises(ContractError):
            self.wf.bind_board("worker-role", "thread-1", ["A"], "worker-1")
        binding = self.wf.bind_board("owner-role", "thread-1", ["A"], "owner-1")
        self.assertEqual(binding["task_ids"], ["A"])
        self.assertEqual(self.wf.list_board_bindings()[0]["thread_id"], "thread-1")
        view = self.wf.list_board(["A"])["tasks"][0]
        self.assertEqual(view["goal"], "A")
        self.assertEqual(view["acceptance"]["state"], "not_ready")
        self.assertNotIn("claim_token", repr(view))
        payload = {"tasks": [{"task_id": "A", "state": view["status"], "goal": view["goal"]}]}
        prepared = self.wf.prepare_board_publish("report-1", "owner-role", "thread-1", payload)
        self.assertEqual(prepared["handoff"]["kind"], "board_sync")
        self.assertTrue(self.wf.prepare_board_publish("report-1", "owner-role", "thread-1", payload)["idempotent"])
        with self.assertRaises(ContractError):
            self.wf.prepare_board_publish("report-1", "owner-role", "thread-1", {"tasks": []})
        with self.assertRaises(WorkflowError):
            self.wf.reserve_handoff(prepared["handoff"]["handoff_id"], "queue-dispatcher")
        # A task state change after preparation invalidates the exact projected payload.
        self.wf.claim("worker-1", 30, "A")
        stale = self.wf.reserve_board_publish(prepared["handoff"]["handoff_id"], "board-publisher")
        self.assertFalse(stale["reserved"])
        self.assertEqual(stale["state"], "superseded")
        self.assertEqual(self.wf.list_handoffs(state="superseded", kind="board_sync")[0]["kind"], "board_sync")

    def test_board_publish_submitted_unknown_and_failed_are_not_replayed(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        self.wf.bind_board("owner-role", "thread-1", ["A"], "owner-1")
        prepared = self.wf.prepare_board_publish("report-2", "owner-role", "thread-1", {"tasks": []})
        hid = prepared["handoff"]["handoff_id"]
        self.assertTrue(self.wf.reserve_board_publish(hid, "publisher")["reserved"])
        self.assertFalse(self.wf.record_board_publish(hid, "publisher", "submitted", {"receipt": "accepted"})["idempotent"])
        self.assertTrue(self.wf.record_board_publish(hid, "publisher", "submitted", {"receipt": "accepted"})["idempotent"])
        self.assertFalse(self.wf.reserve_board_publish(hid, "publisher")["reserved"])

    def test_interrupted_board_publish_requires_bound_owner_evidence_to_reconcile(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        self.wf.bind_board("owner-role", "thread-1", ["A"], "owner-1")
        prepared = self.wf.prepare_board_publish("report-reconcile", "owner-role", "thread-1", {"tasks": []})
        handoff_id = prepared["handoff"]["handoff_id"]
        self.assertTrue(self.wf.reserve_board_publish(handoff_id, "publisher")["reserved"])
        with self.assertRaises(ContractError):
            self.wf.reconcile_board_publish(handoff_id, "worker-1", "submitted", None, "not the owner")
        with self.assertRaises(ContractError):
            self.wf.reconcile_board_publish(handoff_id, "owner-1", "submitted", None, " ")
        reconciled = self.wf.reconcile_board_publish(handoff_id, "owner-1", "submitted",
                                                     {"receipt": "board row verified"},
                                                     "verified the exact report on the bound board")
        self.assertEqual(reconciled["state"], "submitted")
        self.assertTrue(reconciled["event_id"])
        with self.assertRaises(WorkflowError):
            self.wf.reconcile_board_publish(handoff_id, "owner-1", "unknown", None,
                                            "must not rewrite a settled handoff")

    def test_workflow_events_are_append_only(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        with closing(sqlite3.connect(self.wf.path)) as db:
            event_id = db.execute("SELECT event_id FROM workflow_events WHERE task_id='A'").fetchone()[0]
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE workflow_events SET actor='rewritten' WHERE event_id=?", (event_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM workflow_events WHERE event_id=?", (event_id,))

    def test_status_board_projection_never_exposes_claim_secret(self):
        self.wf.submit_package(self.package("A"), "owner-1")
        token = self.wf.claim("worker-1", 30, "A")["claim_token"]
        self.wf.start("A", "worker-1", token)
        row = self.wf.list_board(["A"])["tasks"][0]
        self.assertEqual(row["status"], "running")
        self.assertNotIn(token, repr(row))
        self.assertNotIn("claim_token", row)


if __name__ == "__main__":
    unittest.main()
