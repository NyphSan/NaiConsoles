import hashlib
import json
import multiprocessing
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from workflow_runtime import ContractError, Workflow, WorkflowError


def claim_process(state, actor, queue):
    try:
        queue.put(Workflow(state).claim(actor, 30))
    except Exception as exc:  # pragma: no cover - diagnostic from child process
        queue.put({"error": str(exc)})


class WorkflowRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.state = str(self.base / "runtime.sqlite3")
        self.root = self.base / "artifacts"
        self.root.mkdir()
        self.wf = Workflow(self.state)

    def tearDown(self):
        self.temp.cleanup()

    def contract(self, task="A", deps=None, version="v1"):
        return {"task_id": task, "scope_version": version, "worker": "worker-1", "acceptor": "owner-1",
                "dependencies": deps or [], "artifact_root": str(self.root), "package_ref": f"WORKLOG#{task}"}

    def claim_and_start(self, task="A"):
        claim = self.wf.claim("worker-1", 30)
        self.assertTrue(claim["claimed"])
        self.wf.start(task, "worker-1", claim["claim_token"])
        return claim["claim_token"]

    def local_package(self, task="A", deps=None):
        spec = {"goal": "write", "inputs": [], "acceptance": ["manual review"],
                "write_bounds": ["first.txt", "second.txt"], "next_action": "deliver"}
        self.wf.submit_package({**self.contract(task, deps), "package_spec": spec}, "owner-1")
        return spec

    def local_text(self, **overrides):
        args = {"task_id": "A", "actor": "worker-1", "scope_version": "v1", "package_generation": 1,
                "artifact_path": "first.txt", "content": "原件\n", "submission_guard": lambda db, row: None}
        return self.wf.submit_local_text(**{**args, **overrides})

    def assert_no_local_work(self):
        with closing(sqlite3.connect(self.state)) as db:
            row = db.execute("""SELECT status,claim_generation,claim_token,lease_until,result FROM tasks
                                WHERE task_id='A'""").fetchone()
        self.assertEqual(row, ("submitted", 0, None, None, None))
        self.assertEqual([e["kind"] for e in self.wf.list_task_events("A")], ["submitted"])
        self.assertEqual(self.wf.list_handoffs(kind="result"), [])

    def test_local_text_delivers_only_selected_task_and_leaves_acceptance_pending(self):
        self.local_package("other")
        self.local_package()
        self.local_package("dependent", ["A"])
        receipt = self.local_text()
        self.assertEqual(set(receipt), {"task_id", "status", "event_id", "idempotent", "result", "handoff"})
        self.assertEqual(receipt["status"], "result")
        self.assertEqual(receipt["handoff"]["recipient"], "owner-1")
        self.assertEqual(receipt["handoff"]["state"], "pending")
        artifact = self.root / "first.txt"
        data = "原件\n".encode()
        self.assertEqual(artifact.read_bytes(), data)
        self.assertEqual(receipt["result"], {
            "scope_version": "v1", "summary": "本机角色提交文本（身份自报）", "submission_mode": "local_role",
            "artifacts": [{"path": str(artifact.resolve()), "size": len(data),
                           "sha256": hashlib.sha256(data).hexdigest()}]})
        events = self.wf.list_task_events("A")
        self.assertEqual([e["kind"] for e in events],
                         ["submitted", "claimed", "started", "artifact_write", "result"])
        self.assertEqual([e["actor"] for e in events[1:]], ["worker-1"] * 4)
        self.assertEqual(events[-1]["payload"]["result"], receipt["result"])
        self.assertNotIn("claim_token", json.dumps([receipt, events]))
        self.assertEqual([r["task_id"] for r in self.wf.list_tasks("ready")], ["other"])
        with self.assertRaises(WorkflowError):
            self.local_text(artifact_path="second.txt")
        self.assertFalse((self.root / "second.txt").exists())
        self.assertEqual(Workflow(self.state).accept("A", "owner-1", "reviewed")["status"], "accepted")
        self.assertEqual({r["task_id"] for r in self.wf.list_tasks("ready")}, {"dependent", "other"})

    def test_local_text_requires_guard_before_claim_and_propagates_refusal(self):
        self.local_package()

        def reject(db, row):
            self.assertTrue(db.in_transaction)
            self.assertEqual((row["task_id"], row["status"], row["claim_token"]), ("A", "submitted", None))
            with closing(sqlite3.connect(self.state, timeout=0)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
            raise ValueError("opt-in revoked")

        with self.assertRaises(ContractError):
            self.local_text(submission_guard=None)
        with self.assertRaisesRegex(WorkflowError, "guard refused"):
            self.local_text(submission_guard=lambda db, row: False)
        with self.assertRaisesRegex(WorkflowError, "ended the transaction"):
            self.local_text(submission_guard=lambda db, row: db.rollback())
        with self.assertRaisesRegex(ValueError, "opt-in revoked"):
            self.local_text(submission_guard=reject)
        self.assert_no_local_work()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_local_text_rejects_wrong_role_invalid_content_and_unsafe_or_existing_path(self):
        self.local_package()
        existing = self.root / "second.txt"
        existing.write_bytes(b"preserve")
        for changes in ({"task_id": "unknown"}, {"actor": "owner-1"}, {"actor": "worker-2"},
                        {"package_generation": True}, {"content": " "}, {"content": "文" * 350000},
                        {"artifact_path": "../escape.txt"}, {"artifact_path": "outside.txt"},
                        {"artifact_path": "second.txt"}):
            with self.subTest(fields=list(changes)), self.assertRaises(WorkflowError):
                self.local_text(**changes)
        self.assert_no_local_work()
        self.assertEqual(list(self.root.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b"preserve")
        self.assertFalse((self.base / "escape.txt").exists())

    def test_local_text_respects_dependencies_pause_cancel_and_live_claim(self):
        self.local_package()
        self.local_package("dependent", ["A"])
        with self.assertRaisesRegex(WorkflowError, "dependencies_not_accepted"):
            self.local_text(task_id="dependent")
        self.wf.set_execution_authorization("A", "owner-1", "pause", "v1", 1, "hold")
        with self.assertRaisesRegex(WorkflowError, "execution_paused"):
            self.local_text()
        self.wf.set_execution_authorization("A", "owner-1", "resume", "v1", 1, "resume")
        token = self.wf.claim("worker-1", task_id="A")["claim_token"]
        with self.assertRaisesRegex(WorkflowError, "task_not_submitted"):
            self.local_text()
        self.wf.start("A", "worker-1", token)
        self.local_package("cancelled")
        with closing(self.wf._tx()) as db, db:
            self.wf._append_event(db, "cancelled", 1, "execution_authorization", "owner-1",
                                  {"decision": "cancel"}, 1)
        with self.assertRaisesRegex(WorkflowError, "execution_paused"):
            self.local_text(task_id="cancelled")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_local_text_cannot_reuse_stale_version_or_generation_after_revision(self):
        spec = self.local_package()
        self.local_text()
        self.wf.reject_result("A", "owner-1", "change", "first.txt", "revise")
        self.wf.analyze_blocked("A", "owner-1", "rewrite", "first.txt", "revise", "revise")
        self.wf.revise("A", "owner-1", "v2", spec)
        for version, generation in (("v1", 2), ("v2", 1)):
            with self.assertRaisesRegex(WorkflowError, "stale"):
                self.local_text(artifact_path="second.txt", scope_version=version, package_generation=generation)
        receipt = self.local_text(artifact_path="second.txt", scope_version="v2", package_generation=2)
        self.assertEqual(receipt["handoff"]["generation"], 2)
        self.assertEqual((self.root / "first.txt").read_bytes(), "原件\n".encode())

    def test_local_text_handles_write_and_late_handoff_failures_without_losing_retry(self):
        self.local_package()
        for operation in ("fdopen", "fsync"):
            with patch("workflow_runtime.os." + operation, side_effect=OSError("storage failed")):
                with self.assertRaisesRegex(OSError, "storage failed"):
                    self.local_text()
            self.assert_no_local_work()
            self.assertEqual(list(self.root.iterdir()), [])
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("""CREATE TRIGGER refuse_result BEFORE INSERT ON workflow_handoffs
                          WHEN NEW.kind='result' BEGIN SELECT RAISE(ABORT,'handoff failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "handoff failed"):
            self.local_text()
        self.assert_no_local_work()
        self.assertEqual(list(self.root.iterdir()), [])
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("DROP TRIGGER refuse_result")
        self.assertEqual(self.local_text()["status"], "result")

    def test_local_text_cleans_file_even_if_commit_fails(self):
        self.local_package()

        def refuse_commit(db, row):
            def authorize(action, statement, *_):
                if action == sqlite3.SQLITE_TRANSACTION and statement == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(authorize)

        with self.assertRaises(sqlite3.DatabaseError):
            self.local_text(submission_guard=refuse_commit)
        self.assert_no_local_work()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.local_text()["status"], "result")

    def test_local_text_rollback_preserves_replacement_file(self):
        self.local_package()
        original_result_value = self.wf._result_value

        def replaced(root, result):
            replacement = self.base / "replacement.txt"
            replacement.write_bytes(b"external change")
            replacement.replace(self.root / "first.txt")
            return original_result_value(root, result)

        with patch.object(self.wf, "_result_value", side_effect=replaced):
            with self.assertRaisesRegex(WorkflowError, "artifact changed"):
                self.local_text()
        self.assert_no_local_work()
        self.assertEqual((self.root / "first.txt").read_bytes(), b"external change")

    def test_competing_local_submissions_create_only_one_file_and_result(self):
        self.local_package()
        ready = threading.Barrier(2, timeout=5)

        def submit(name):
            ready.wait()
            try:
                return self.local_text(artifact_path=name)["status"]
            except WorkflowError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(submit, ["first.txt", "second.txt"]))
        self.assertCountEqual(outcomes, ["result", "task_not_submitted"])
        self.assertEqual(len(list(self.root.iterdir())), 1)
        self.assertEqual(len(self.wf.list_handoffs(kind="result")), 1)

    def test_competing_process_claim_is_atomic(self):
        self.wf.submit(self.contract())
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        ps = [ctx.Process(target=claim_process, args=(self.state, "worker-1", q)) for _ in range(2)]
        for p in ps: p.start()
        for p in ps: p.join(15)
        self.assertTrue(all(p.exitcode == 0 for p in ps))
        replies = [q.get(timeout=3), q.get(timeout=3)]
        self.assertEqual(sum(bool(r.get("claimed")) for r in replies), 1, replies)

    def test_board_exposes_only_current_generation_progress_event_time(self):
        self.wf.submit(self.contract())
        claim = self.wf.claim("worker-1", 30, task_id="A")
        self.wf.start("A", "worker-1", claim["claim_token"])

        before_progress = self.wf.list_board(["A"])["tasks"][0]
        self.assertIsNone(before_progress["last_valid_action_at"])

        self.wf.progress("A", "worker-1", claim["claim_token"],
                         "read the original entry", "entry returned task A", "continue")
        with closing(sqlite3.connect(self.state)) as db:
            progress_time = db.execute(
                "SELECT created_at FROM workflow_events WHERE task_id='A' AND kind='progress' ORDER BY event_seq DESC LIMIT 1"
            ).fetchone()[0]

        first = self.wf.list_board(["A"])["tasks"][0]
        second = self.wf.list_board(["A"])["tasks"][0]
        self.assertEqual(first["last_valid_action_at"], progress_time)
        self.assertEqual(second["last_valid_action_at"], progress_time)

    def test_board_preserves_pause_reason_and_actor_without_mutating_authorization(self):
        self.wf.submit(self.contract())
        self.wf.set_execution_authorization("A", "owner-1", "pause", "v1", 1,
                                            "master requested a pause")
        with closing(sqlite3.connect(self.state)) as db:
            before_events = db.execute(
                "SELECT COUNT(*) FROM workflow_events WHERE task_id='A'"
            ).fetchone()[0]

        row = self.wf.list_board(["A"])["tasks"][0]
        authorization = row["execution_authorization"]
        self.assertFalse(authorization["authorized"])
        self.assertEqual(authorization["decision"], "pause")
        self.assertEqual(authorization["reason"], "master requested a pause")
        self.assertEqual(authorization["actor"], "owner-1")
        self.assertEqual(row["status"], "submitted")

        with closing(sqlite3.connect(self.state)) as db:
            after_events = db.execute(
                "SELECT COUNT(*) FROM workflow_events WHERE task_id='A'"
            ).fetchone()[0]
        self.assertEqual(after_events, before_events)

    def test_claim_can_atomically_target_exact_task(self):
        self.wf.submit(self.contract("A"))
        self.wf.submit(self.contract("B"))
        claim = self.wf.claim("worker-1", 30, task_id="B")
        self.assertTrue(claim["claimed"])
        self.assertEqual(claim["task_id"], "B")
        self.assertEqual([row["task_id"] for row in self.wf.list_tasks("ready")], ["A"])
        missing = self.wf.claim("worker-1", 30, task_id="missing")
        self.assertFalse(missing["claimed"])
        self.assertEqual(missing["task_id"], "missing")

    def test_latest_pause_blocks_ready_and_claim_then_resume_creates_fresh_handoff(self):
        self.wf.submit_package({**self.contract("A"), "package_spec": {
            "goal": "g", "inputs": [], "acceptance": ["a"], "write_bounds": [], "next_action": "n"}}, "owner-1")
        old = self.wf.list_handoffs(state="pending", kind="ready")[0]
        paused = self.wf.set_execution_authorization("A", "owner-1", "pause", "v1", 1,
                                                     "explicit owner pause")
        self.assertFalse(paused["authorized"])
        self.assertEqual(self.wf.list_tasks("ready"), [])
        self.assertEqual(self.wf.claim("worker-1", task_id="A")["claimed"], False)
        self.assertFalse(self.wf.execution_authorization("A", "v1", 1, "worker-1",
                                                         operation="claim")["allowed"])
        resumed = self.wf.set_execution_authorization("A", "owner-1", "resume", "v1", 1,
                                                       "explicit owner resume")
        self.assertTrue(resumed["authorized"])
        self.assertNotEqual(resumed["handoff"]["handoff_id"], old["handoff_id"])
        self.assertEqual(self.wf.reserve_handoff(old["handoff_id"], "dispatcher")["reason"],
                         "handoff_not_pending")
        ready = self.wf.list_handoffs(state="pending", kind="ready")
        self.assertEqual([h["handoff_id"] for h in ready], [resumed["handoff"]["handoff_id"]])
        self.assertTrue(self.wf.claim("worker-1", task_id="A")["claimed"])

        self.wf.submit(self.contract("B"))
        unstarted = self.wf.claim("worker-1", task_id="B")
        self.wf.set_execution_authorization("B", "owner-1", "pause", "v1", 1,
                                            "pause after claim and before first worker action")
        with self.assertRaises(WorkflowError):
            self.wf.start("B", "worker-1", unstarted["claim_token"])
        self.wf.set_execution_authorization("B", "owner-1", "resume", "v1", 1,
                                            "explicitly resume current claim")
        self.assertEqual(self.wf.start("B", "worker-1", unstarted["claim_token"])["status"], "running")

    def test_paused_started_work_can_checkpoint_or_report_but_cannot_write(self):
        self.wf.submit(self.contract())
        claim = self.wf.claim("worker-1", task_id="A")
        token = claim["claim_token"]
        self.wf.start("A", "worker-1", token)
        (self.root / "partial.txt").write_text("existing bytes", encoding="utf-8")
        self.wf.set_execution_authorization("A", "owner-1", "pause", "v1", 1,
                                            "stop new work; preserve running output")
        write_check = self.wf.execution_authorization("A", "v1", 1, "worker-1", token, "write")
        checkpoint_check = self.wf.execution_authorization("A", "v1", 1, "worker-1", token, "checkpoint")
        self.assertFalse(write_check["allowed"])
        self.assertTrue(checkpoint_check["allowed"])
        checkpoint = self.wf.checkpoint("A", "worker-1", token, "v1", 1,
                                        "stage 1 complete", "partial.txt", "continue at stage 2",
                                        [{"path": "partial.txt"}])
        self.assertEqual(checkpoint["checkpoint"]["artifacts"][0]["size"], len("existing bytes"))
        with self.assertRaises(WorkflowError):
            self.wf.progress("A", "worker-1", token, "write new code", "new file", "next")
        (self.root / "final.txt").write_text("finished output", encoding="utf-8")
        report = self.wf.result("A", "worker-1", token,
                                {"scope_version": "v1", "summary": "finished already-started work",
                                 "artifacts": [{"path": "final.txt"}]})
        self.assertEqual(report["status"], "result")

    def test_execution_authorization_rejects_stale_scope_generation_and_token(self):
        self.wf.submit(self.contract())
        self.wf.claim("worker-1", task_id="A")
        stale = self.wf.execution_authorization("A", "v2", 1, "worker-1", operation="claim")
        self.assertFalse(stale["allowed"])
        self.assertEqual(stale["reason"], "stale_scope_or_generation")
        wrong_generation = self.wf.execution_authorization("A", "v1", 2, "worker-1", operation="claim")
        self.assertFalse(wrong_generation["allowed"])
        self.assertEqual(wrong_generation["reason"], "stale_scope_or_generation")
        invalid_token = self.wf.execution_authorization("A", "v1", 1, "worker-1", "bad-token", "write")
        self.assertFalse(invalid_token["allowed"])
        self.assertNotIn("claim_token", invalid_token)

    def test_checkpoint_only_registers_existing_file_and_survives_same_id_recovery(self):
        self.wf.submit(self.contract())
        claim = self.wf.claim("worker-1", task_id="A")
        self.wf.start("A", "worker-1", claim["claim_token"])
        (self.root / "partial.txt").write_text("kept", encoding="utf-8")
        with self.assertRaises(ContractError):
            self.wf.checkpoint("A", "worker-1", claim["claim_token"], "v1", 1,
                               "partial", "no new content", "continue", [{"path": "missing.py"}])
        self.wf.checkpoint("A", "worker-1", claim["claim_token"], "v1", 1,
                           "stage 1", "partial.txt exists", "continue stage 2", [{"path": "partial.txt"}])
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE tasks SET lease_until=0 WHERE task_id='A'")
            db.commit()
        self.wf.list_tasks("pending")
        self.wf.recover("A", "owner-1", True)
        next_claim = self.wf.claim("worker-1", task_id="A")
        self.assertEqual(next_claim["task_id"], "A")
        self.assertEqual(next_claim["resume_checkpoint"]["latest"]["next_action"], "continue stage 2")
        self.assertEqual(next_claim["resume_checkpoint"]["latest"]["artifacts"][0]["size"], 4)

    def test_external_wait_stays_blocked_while_independent_ready_package_advances(self):
        self.wf.submit(self.contract("WAIT"))
        waiting_claim = self.wf.claim("worker-1", task_id="WAIT")
        self.wf.start("WAIT", "worker-1", waiting_claim["claim_token"])
        self.wf.block("WAIT", "worker-1", waiting_claim["claim_token"],
                      "waiting for external input", "input not provided", "wait for owner", "resume after input")
        self.wf.analyze_blocked("WAIT", "owner-1", "external input is still missing",
                                "source owner has not supplied it", "wait", "resume when source arrives")
        self.wf.submit(self.contract("INDEPENDENT"))
        ready = self.wf.list_tasks("ready")
        self.assertEqual([row["task_id"] for row in ready], ["INDEPENDENT"])
        next_claim = self.wf.claim("worker-1")
        self.assertEqual(next_claim["task_id"], "INDEPENDENT")
        self.assertEqual(self.wf.list_tasks("pending")[0]["status"], "blocked")

    def test_submit_is_idempotent_and_payload_conflicts_reject(self):
        self.assertFalse(self.wf.submit(self.contract())["idempotent"])
        self.assertTrue(self.wf.submit(self.contract())["idempotent"])
        with self.assertRaises(ContractError):
            self.wf.submit(self.contract(version="v2"))

    def test_result_requires_start_and_acceptance_gates_dependency(self):
        self.wf.submit(self.contract())
        self.wf.submit(self.contract("B", ["A"]))
        self.assertEqual([x["task_id"] for x in self.wf.list_tasks("ready")], ["A"])
        token = self.wf.claim("worker-1")["claim_token"]
        with self.assertRaises(WorkflowError):
            self.wf.result("A", "worker-1", token, {"scope_version": "v1", "summary": "too early"})
        self.wf.start("A", "worker-1", token)
        (self.root / "out.txt").write_text("ok", encoding="utf-8")
        result = self.wf.result("A", "worker-1", token, {"scope_version": "v1", "summary": "done", "artifacts": [{"path": "out.txt"}]})
        self.assertEqual(result["status"], "result")
        self.assertEqual(self.wf.list_tasks("ready"), [])
        with self.assertRaises(ContractError):
            self.wf.accept("A", "worker-1", "I accept")
        accepted = self.wf.accept("A", "owner-1", "checked against original package")
        self.assertFalse(accepted["idempotent"])
        retry = self.wf.accept("A", "owner-1", "checked against original package")
        self.assertTrue(retry["idempotent"])
        self.assertEqual(retry["decision"], "checked against original package")
        with self.assertRaises(ContractError):
            self.wf.accept("A", "owner-1", "looks good")
        reopened = Workflow(self.state)
        self.assertTrue(reopened.accept("A", "owner-1", "checked against original package")["idempotent"])
        self.assertEqual([x["task_id"] for x in self.wf.list_tasks("ready")], ["B"])

    def test_legacy_accepted_row_decision_migrates_as_unknown(self):
        legacy_state = str(self.base / "legacy.sqlite3")
        with closing(sqlite3.connect(legacy_state)) as db:
            db.execute("""CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
                worker TEXT NOT NULL, acceptor TEXT NOT NULL, scope_version TEXT NOT NULL,
                artifact_root TEXT NOT NULL, dependencies TEXT NOT NULL, package_ref TEXT NOT NULL,
                claim_token TEXT, lease_until REAL, claim_generation INTEGER NOT NULL DEFAULT 0,
                result TEXT, accepted_by TEXT, accepted_at REAL, created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )""")
            db.execute("""INSERT INTO tasks(task_id,payload,status,worker,acceptor,scope_version,
                artifact_root,dependencies,package_ref,accepted_by,accepted_at,created_at,updated_at)
                VALUES('legacy','{}','accepted','worker-1','owner-1','v1',?,?,?, 'owner-1',1,1,1)""",
                       (str(self.root), "[]", "WORKLOG#legacy"))
            db.commit()
        migrated = Workflow(legacy_state)
        with closing(sqlite3.connect(legacy_state)) as db:
            decision = db.execute("SELECT acceptance_decision FROM tasks WHERE task_id='legacy'").fetchone()[0]
        self.assertIsNone(decision)
        with self.assertRaisesRegex(WorkflowError, "decision is unknown"):
            migrated.accept("legacy", "owner-1", "assume accepted")
        with closing(sqlite3.connect(legacy_state)) as db:
            self.assertIsNone(db.execute("SELECT acceptance_decision FROM tasks WHERE task_id='legacy'").fetchone()[0])

    def test_result_retry_exact_and_conflict(self):
        self.wf.submit(self.contract())
        token = self.claim_and_start()
        result = {"scope_version": "v1", "summary": "done"}
        self.assertFalse(self.wf.result("A", "worker-1", token, result)["idempotent"])
        self.assertTrue(self.wf.result("A", "worker-1", token, result)["idempotent"])
        with self.assertRaises(ContractError):
            self.wf.result("A", "worker-1", token, {"scope_version": "v1", "summary": "different"})

    def test_reopen_preserves_state_scope_and_old_token_cannot_submit(self):
        self.wf.submit(self.contract(version="v5"))
        token = self.wf.claim("worker-1")["claim_token"]
        reopened = Workflow(self.state)
        row = reopened.list_tasks("pending")[0]
        self.assertEqual(row["scope_version"], "v5")
        reopened.start("A", "worker-1", token)
        with self.assertRaises(WorkflowError):
            reopened.result("A", "worker-1", "old-token", {"scope_version": "v5", "summary": "bad"})
        with self.assertRaises(ContractError):
            reopened.result("A", "worker-1", token, {"scope_version": "v4", "summary": "stale"})

    def test_expired_claim_requires_owner_recovery_and_old_token_dies(self):
        self.wf.submit(self.contract())
        token = self.wf.claim("worker-1", 30)["claim_token"]
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE tasks SET lease_until=0 WHERE task_id='A'")
            db.commit()
        self.assertEqual(self.wf.list_tasks("pending")[0]["status"], "recovery_required")
        self.assertFalse(self.wf.claim("worker-1")["claimed"])
        with self.assertRaises(WorkflowError):
            self.wf.start("A", "worker-1", token)
        with self.assertRaises(ContractError):
            self.wf.recover("A", "worker-1", True)
        with self.assertRaises(ContractError):
            self.wf.recover("A", "owner-1", False)
        self.wf.recover("A", "owner-1", True)
        new_token = self.wf.claim("worker-1")["claim_token"]
        self.assertNotEqual(token, new_token)
        with self.assertRaises(WorkflowError):
            self.wf.start("A", "worker-1", token)

    def test_owner_can_explicitly_revoke_nonexpired_active_claim_with_reason(self):
        self.wf.submit(self.contract())
        first_claim = self.wf.claim("worker-1", 30, task_id="A")
        token = first_claim["claim_token"]
        self.wf.start("A", "worker-1", token)
        with self.assertRaises(ContractError):
            self.wf.recover("A", "owner-1", True, revoke_active=True)
        with self.assertRaises(ContractError):
            self.wf.recover("A", "worker-1", True, revoke_active=True, reason="worker cannot recover own package")
        with self.assertRaises(ContractError):
            self.wf.recover("A", "owner-1", False, revoke_active=True, reason="still active")
        with self.assertRaises(WorkflowError):
            self.wf.recover("A", "owner-1", True)

        recovered = self.wf.recover("A", "owner-1", True, revoke_active=True,
                                     reason="worker process exited; no operation remains in flight")
        self.assertEqual(recovered["status"], "submitted")
        self.assertEqual(recovered["prior_status"], "running")
        self.assertEqual(recovered["recovery_mode"], "active_revocation")
        self.assertEqual(recovered["recovery_reason"], "worker process exited; no operation remains in flight")
        with self.assertRaises(WorkflowError):
            self.wf.start("A", "worker-1", token)
        with self.assertRaises(WorkflowError):
            self.wf.result("A", "worker-1", token, {"scope_version": "v1", "summary": "stale"})

        next_claim = self.wf.claim("worker-1", 30, task_id="A")
        self.assertEqual(next_claim["generation"], first_claim["generation"] + 1)
        self.assertNotEqual(next_claim["claim_token"], token)
        with closing(sqlite3.connect(self.state)) as db:
            event = db.execute("SELECT recovered_by,prior_status,recovery_mode,reason FROM recovery_events WHERE task_id='A'").fetchone()
        self.assertEqual(event, ("owner-1", "running", "active_revocation",
                                 "worker process exited; no operation remains in flight"))

    def test_artifact_missing_and_escape_rejected(self):
        self.wf.submit(self.contract())
        token = self.claim_and_start()
        with self.assertRaises(ContractError):
            self.wf.result("A", "worker-1", token, {"scope_version": "v1", "artifacts": [{"path": "missing.txt"}]})
        outside = self.base / "outside.txt"
        outside.write_text("secret", encoding="utf-8")
        with self.assertRaises(ContractError):
            self.wf.result("A", "worker-1", token, {"scope_version": "v1", "artifacts": [{"path": "../outside.txt"}]})

    def test_pending_and_ready_queries_do_not_change_business_state(self):
        self.wf.submit(self.contract())
        with closing(sqlite3.connect(self.state)) as db:
            before = db.execute("SELECT task_id,status,updated_at FROM tasks").fetchall()
        self.wf.list_tasks("pending")
        self.wf.list_tasks("ready")
        with closing(sqlite3.connect(self.state)) as db:
            after = db.execute("SELECT task_id,status,updated_at FROM tasks").fetchall()
        self.assertEqual(before, after)

    def _board_snapshot(self, report_id, role="lead", thread_id="thread-1", task_ids=None,
                        task_projection=None, include_tasks=True):
        ids = task_ids or ["A", "B"]
        self.wf.bind_board(role, thread_id, ids, "owner-1")
        payload = {"summary": "synthetic fixture"}
        if include_tasks:
            projected = ids if task_projection is None else task_projection
            payload["tasks"] = [{"id": task_id} for task_id in projected]
        return self.wf.prepare_board_publish(report_id, role, thread_id,
                                             payload, ids)["handoff"]

    def _board_handoff_by_id(self, handoff_id):
        return next(row for row in self.wf.list_handoffs(state="all", kind="board_sync", limit=500)
                    if row["handoff_id"] == handoff_id)

    def test_board_snapshot_coalescing_only_after_success_and_exact_scope(self):
        for task_id in ("A", "B", "C"):
            self.wf.submit(self.contract(task_id))
        original_tasks = None
        with closing(sqlite3.connect(self.state)) as db:
            original_tasks = db.execute("SELECT task_id,status,updated_at FROM tasks ORDER BY task_id").fetchall()

        first = self._board_snapshot("report-old")
        restarted = Workflow(self.state)
        self.assertEqual(restarted.list_handoffs(state="pending", kind="board_sync")[0]["handoff_id"],
                         first["handoff_id"])

        other_binding = self._board_snapshot("report-other-binding", "other-role", "thread-2")
        other_task_set = self._board_snapshot("report-other-set", "other-role", "thread-3", ["A", "C"])
        malformed = self._board_snapshot("report-malformed")
        with closing(sqlite3.connect(self.state)) as db:
            malformed_payload = json.loads(db.execute(
                "SELECT payload FROM workflow_handoffs WHERE handoff_id=?", (malformed["handoff_id"],)
            ).fetchone()[0])
            malformed_payload["task_refs"] = malformed_payload["task_refs"][:1]
            db.execute("UPDATE workflow_handoffs SET payload=? WHERE handoff_id=?",
                       (json.dumps(malformed_payload), malformed["handoff_id"]))
            db.commit()

        failed = self._board_snapshot("report-failed")
        self.wf.reserve_board_publish(failed["handoff_id"], "publisher")
        self.wf.record_board_publish(failed["handoff_id"], "publisher", "failed", "offline")
        pending_before_failure = self._board_snapshot("report-pending-before-failure")
        self.wf.reserve_board_publish(pending_before_failure["handoff_id"], "publisher")
        self.wf.record_board_publish(pending_before_failure["handoff_id"], "publisher", "unknown", "uncertain")
        sending = self._board_snapshot("report-sending")
        self.wf.reserve_board_publish(sending["handoff_id"], "publisher")
        already_submitted = self._board_snapshot("report-already-submitted", "other-role", "thread-4")
        self.wf.reserve_board_publish(already_submitted["handoff_id"], "publisher")
        self.wf.record_board_publish(already_submitted["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        newer_pending = self._board_snapshot("report-future-pending")
        with closing(sqlite3.connect(self.state)) as db:
            future_time = db.execute("SELECT MAX(created_at)+3600 FROM workflow_handoffs").fetchone()[0]
            db.execute("UPDATE workflow_handoffs SET created_at=? WHERE handoff_id=?",
                       (future_time, newer_pending["handoff_id"]))
            db.commit()
        self.assertEqual(self._board_handoff_by_id(first["handoff_id"])["state"], "pending")
        self.assertEqual(self._board_handoff_by_id(other_binding["handoff_id"])["state"], "pending")

        replacement = self._board_snapshot("report-success")
        idempotent = self.wf.prepare_board_publish("report-success", "lead", "thread-1",
                                                   {"summary": "synthetic fixture",
                                                    "tasks": [{"id": "A"}, {"id": "B"}]}, ["A", "B"])
        self.assertTrue(idempotent["idempotent"])
        self.assertEqual(idempotent["handoff"]["handoff_id"], replacement["handoff_id"])
        self.wf.reserve_board_publish(replacement["handoff_id"], "publisher")
        result = self.wf.record_board_publish(replacement["handoff_id"], "publisher", "submitted",
                                              {"synthetic": True})
        self.assertFalse(result["idempotent"])

        self.assertEqual(self._board_handoff_by_id(first["handoff_id"])["state"], "superseded")
        self.assertEqual(self._board_handoff_by_id(other_binding["handoff_id"])["state"], "pending")
        self.assertEqual(self._board_handoff_by_id(other_task_set["handoff_id"])["state"], "pending")
        self.assertEqual(self._board_handoff_by_id(malformed["handoff_id"])["state"], "pending")
        self.assertEqual(self._board_handoff_by_id(failed["handoff_id"])["state"], "failed")
        self.assertEqual(self._board_handoff_by_id(pending_before_failure["handoff_id"])["state"], "unknown")
        self.assertEqual(self._board_handoff_by_id(sending["handoff_id"])["state"], "sending")
        self.assertEqual(self._board_handoff_by_id(already_submitted["handoff_id"])["state"], "submitted")
        self.assertEqual(self._board_handoff_by_id(newer_pending["handoff_id"])["state"], "pending")

        old_row = self._board_handoff_by_id(first["handoff_id"])
        self.assertEqual(old_row["payload"], first["payload"])
        with closing(sqlite3.connect(self.state)) as db:
            event = db.execute("""SELECT payload FROM workflow_events
                                  WHERE kind='board_handoff_superseded' AND payload LIKE ?""",
                               (f'%"handoff_id":"{first["handoff_id"]}"%',)).fetchone()
            tasks_after = db.execute("SELECT task_id,status,updated_at FROM tasks ORDER BY task_id").fetchall()
        self.assertIsNotNone(event)
        self.assertEqual(json.loads(event[0])["replacement_handoff_id"], replacement["handoff_id"])
        with closing(sqlite3.connect(self.state)) as db:
            old_event = db.execute("SELECT COUNT(*) FROM workflow_events WHERE event_id=?",
                                   (first["event_id"],)).fetchone()[0]
        self.assertEqual(old_event, 1)
        self.assertEqual(tasks_after, original_tasks)

    def test_successful_board_reconciliation_coalesces_older_pending_snapshot(self):
        for task_id in ("A", "B"):
            self.wf.submit(self.contract(task_id))
        old = self._board_snapshot("reconcile-old")
        current = self._board_snapshot("reconcile-success")
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        result = self.wf.reconcile_board_publish(current["handoff_id"], "owner-1", "submitted",
                                                 {"synthetic": True}, "synthetic confirmed publication")
        self.assertFalse(result["idempotent"])
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "superseded")
        self.assertEqual(self._board_handoff_by_id(current["handoff_id"])["state"], "submitted")

    def test_incomplete_successful_task_projection_does_not_supersede_complete_pending_snapshot(self):
        for task_id in ("A", "B", "C"):
            self.wf.submit(self.contract(task_id))
        cases = [
            {"name": "missing", "include_tasks": False},
            {"name": "subset", "task_projection": ["A"]},
            {"name": "duplicate", "task_projection": ["A", "A"]},
            {"name": "mixed", "task_projection": ["A", "C"]},
        ]
        for case in cases:
            with self.subTest(projection=case["name"]):
                old = self._board_snapshot("complete-old-" + case["name"])
                current = self._board_snapshot("incomplete-new-" + case["name"],
                                               task_projection=case.get("task_projection"),
                                               include_tasks=case.get("include_tasks", True))
                self.wf.reserve_board_publish(current["handoff_id"], "publisher")
                self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted",
                                             {"synthetic": True})
                self.assertEqual(self._board_handoff_by_id(current["handoff_id"])["state"], "submitted")
                self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

    def test_cli_executes_real_state_flow_with_documented_exit_codes(self):
        contract_path = self.base / "contract.json"
        result_path = self.base / "result.json"
        contract_path.write_text(json.dumps(self.contract()), encoding="utf-8")
        (self.root / "cli.txt").write_text("cli artifact", encoding="utf-8")
        result_path.write_text(json.dumps({"scope_version": "v1", "summary": "returned",
                                           "artifacts": [{"path": "cli.txt"}]}), encoding="utf-8")
        script = Path(__file__).with_name("workflow_runtime.py")

        def cli(*args):
            return subprocess.run([sys.executable, str(script), "--state", self.state, *args],
                                  capture_output=True, text=True)

        self.assertEqual(cli("submit", "--contract", str(contract_path)).returncode, 0)
        claim = cli("claim", "--actor", "worker-1")
        self.assertEqual(claim.returncode, 0, claim.stderr)
        token = json.loads(claim.stdout)["claim_token"]
        self.assertEqual(cli("start", "--task-id", "A", "--actor", "worker-1", f"--token={token}").returncode, 0)
        self.assertEqual(cli("result", "--task-id", "A", "--actor", "worker-1", f"--token={token}",
                             "--result-file", str(result_path)).returncode, 0)
        self.assertEqual(cli("accept", "--task-id", "A", "--actor", "owner-1", "--decision", "accepted").returncode, 0)
        self.assertEqual(json.loads(cli("pending").stdout), [])
        self.assertEqual(cli("accept", "--task-id", "A", "--actor", "worker-1", "--decision", "spoof").returncode, 2)


    def test_successful_board_reconciliation_coalesces_older_subset_only_after_confirmation(self):
        for task_id in ("A", "B"):
            self.wf.submit(self.contract(task_id))
        old = self._board_snapshot("reconcile-subset-old", task_ids=["A"])
        current = self._board_snapshot("reconcile-subset-new", task_ids=["A", "B"])
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        unknown = self.wf.reconcile_board_publish(current["handoff_id"], "owner-1", "unknown",
                                                  {"synthetic": True}, "publication not confirmed")
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

        confirmed_old = self._board_snapshot("reconcile-confirmed-old", task_ids=["A"])
        confirmed = self._board_snapshot("reconcile-confirmed-new", task_ids=["A", "B"])
        self.wf.reserve_board_publish(confirmed["handoff_id"], "publisher")
        result = self.wf.reconcile_board_publish(confirmed["handoff_id"], "owner-1", "submitted",
                                                 {"synthetic": True}, "publication confirmed")
        self.assertFalse(result["idempotent"])
        self.assertEqual(self._board_handoff_by_id(confirmed_old["handoff_id"])["state"], "superseded")

    def test_newer_complete_snapshot_coalesces_older_true_subset(self):
        for task_id in ("A", "B"):
            self.wf.submit(self.contract(task_id))
        already_submitted = self._board_snapshot("subset-already-submitted", task_ids=["A"])
        self.wf.reserve_board_publish(already_submitted["handoff_id"], "publisher")
        self.wf.record_board_publish(already_submitted["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        old_subset = self._board_snapshot("subset-old", task_ids=["A"])
        newer_complete = self._board_snapshot("subset-new", task_ids=["A", "B"])
        self.wf.reserve_board_publish(newer_complete["handoff_id"], "publisher")
        self.wf.record_board_publish(newer_complete["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(old_subset["handoff_id"])["state"], "superseded")
        self.assertEqual(self._board_handoff_by_id(newer_complete["handoff_id"])["state"], "submitted")
        self.assertEqual(self._board_handoff_by_id(already_submitted["handoff_id"])["state"], "submitted")
        self.assertEqual(self._board_handoff_by_id(old_subset["handoff_id"])["payload"], old_subset["payload"])

    def test_recipient_mismatch_does_not_supersede_older_pending_snapshot(self):
        self.wf.submit(self.contract("A"))
        old = self._board_snapshot("recipient-old", task_ids=["A"])
        current = self._board_snapshot("recipient-current", task_ids=["A"])
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE workflow_handoffs SET recipient=? WHERE handoff_id=?",
                       ("different-synthetic-recipient", current["handoff_id"]))
            db.commit()
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(current["handoff_id"])["state"], "submitted")
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

    def test_idempotent_submitted_record_rechecks_subset_without_republishing_or_duplicate_events(self):
        for task_id in ("A", "B"):
            self.wf.submit(self.contract(task_id))
        old = self._board_snapshot("idempotent-adoption-old", task_ids=["A"])
        current = self._board_snapshot("idempotent-adoption-current", task_ids=["A", "B"])
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        self.wf._supersede_pending_board_snapshots = lambda *args: None
        receipt = {"synthetic": "confirmed once"}
        self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        del self.wf._supersede_pending_board_snapshots
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

        replay = self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        self.assertTrue(replay["idempotent"])
        self.assertTrue(replay["coalescing_rechecked"])
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "superseded")
        self.assertEqual(self._board_handoff_by_id(current["handoff_id"])["receipt"], receipt)
        with closing(sqlite3.connect(self.state)) as db:
            count_after_first_recheck = db.execute(
                "SELECT COUNT(*) FROM workflow_events WHERE kind='board_handoff_superseded'"
            ).fetchone()[0]
        repeated = self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        self.assertTrue(repeated["idempotent"])
        self.assertTrue(repeated["coalescing_rechecked"])
        with closing(sqlite3.connect(self.state)) as db:
            count_after_repeat = db.execute(
                "SELECT COUNT(*) FROM workflow_events WHERE kind='board_handoff_superseded'"
            ).fetchone()[0]
        self.assertEqual(count_after_repeat, count_after_first_recheck)

    def test_idempotent_recheck_leaves_stale_success_and_higher_generation_pending(self):
        self.wf.submit(self.contract("A"))
        old = self._board_snapshot("idempotent-stale-old", task_ids=["A"])
        current = self._board_snapshot("idempotent-stale-current", task_ids=["A"])
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE tasks SET package_generation=2,scope_version='v2' WHERE task_id='A'")
            db.commit()
        receipt = {"synthetic": True}
        self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        replay = self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

        future = self._board_snapshot("idempotent-future-generation", task_ids=["A"])
        with closing(sqlite3.connect(self.state)) as db:
            payload = json.loads(db.execute("SELECT payload FROM workflow_handoffs WHERE handoff_id=?",
                                            (future["handoff_id"],)).fetchone()[0])
            payload["task_refs"][0]["generation"] = 3
            db.execute("UPDATE workflow_handoffs SET payload=? WHERE handoff_id=?",
                       (json.dumps(payload), future["handoff_id"]))
            db.commit()
        replay = self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", receipt)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(self._board_handoff_by_id(future["handoff_id"])["state"], "pending")

    def test_idempotent_non_successful_board_outcomes_do_not_coalesce(self):
        self.wf.submit(self.contract("A"))
        for outcome in ("failed", "unknown"):
            with self.subTest(outcome=outcome):
                old = self._board_snapshot("idempotent-" + outcome + "-old", task_ids=["A"])
                current = self._board_snapshot("idempotent-" + outcome + "-current", task_ids=["A"])
                self.wf.reserve_board_publish(current["handoff_id"], "publisher")
                receipt = {"outcome": outcome}
                self.wf.record_board_publish(current["handoff_id"], "publisher", outcome, receipt)
                replay = self.wf.record_board_publish(current["handoff_id"], "publisher", outcome, receipt)
                self.assertTrue(replay["idempotent"])
                self.assertFalse(replay["coalescing_rechecked"])
                self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

    def test_board_coalescing_requires_subset_not_superset_or_partial_overlap(self):
        for task_id in ("A", "B", "C"):
            self.wf.submit(self.contract(task_id))
        cases = [
            ("old-superset", ["A", "B"], ["A"]),
            ("partial-overlap", ["A", "B"], ["B", "C"]),
        ]
        for name, old_ids, new_ids in cases:
            with self.subTest(case=name):
                old = self._board_snapshot(name + "-old", task_ids=old_ids)
                current = self._board_snapshot(name + "-new", task_ids=new_ids)
                self.wf.reserve_board_publish(current["handoff_id"], "publisher")
                self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted",
                                             {"synthetic": True})
                self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

    def test_board_coalescing_accepts_new_generation_but_rejects_scope_or_generation_regression(self):
        self.wf.submit(self.contract("A"))
        old = self._board_snapshot("generation-old", task_ids=["A"])
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE tasks SET package_generation=2,scope_version='v2' WHERE task_id='A'")
            db.commit()
        current = self._board_snapshot("generation-new", task_ids=["A"])
        self.wf.reserve_board_publish(current["handoff_id"], "publisher")
        self.wf.record_board_publish(current["handoff_id"], "publisher", "submitted", {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "superseded")

        same_generation_old = self._board_snapshot("scope-old", task_ids=["A"])
        with closing(sqlite3.connect(self.state)) as db:
            payload = json.loads(db.execute("SELECT payload FROM workflow_handoffs WHERE handoff_id=?",
                                            (same_generation_old["handoff_id"],)).fetchone()[0])
            payload["task_refs"][0]["scope_version"] = "different-scope"
            db.execute("UPDATE workflow_handoffs SET payload=? WHERE handoff_id=?",
                       (json.dumps(payload), same_generation_old["handoff_id"]))
            db.commit()
        same_generation_new = self._board_snapshot("scope-new", task_ids=["A"])
        self.wf.reserve_board_publish(same_generation_new["handoff_id"], "publisher")
        self.wf.record_board_publish(same_generation_new["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(same_generation_old["handoff_id"])["state"], "pending")

        future_generation_old = self._board_snapshot("regression-old", task_ids=["A"])
        with closing(sqlite3.connect(self.state)) as db:
            payload = json.loads(db.execute("SELECT payload FROM workflow_handoffs WHERE handoff_id=?",
                                            (future_generation_old["handoff_id"],)).fetchone()[0])
            payload["task_refs"][0]["generation"] = 3
            db.execute("UPDATE workflow_handoffs SET payload=? WHERE handoff_id=?",
                       (json.dumps(payload), future_generation_old["handoff_id"]))
            db.commit()
        current_generation_new = self._board_snapshot("regression-new", task_ids=["A"])
        self.wf.reserve_board_publish(current_generation_new["handoff_id"], "publisher")
        self.wf.record_board_publish(current_generation_new["handoff_id"], "publisher", "submitted",
                                     {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(future_generation_old["handoff_id"])["state"], "pending")

    def test_board_coalescing_requires_replacement_refs_to_match_current_tasks(self):
        self.wf.submit(self.contract("A"))
        old = self._board_snapshot("live-old", task_ids=["A"])
        replacement = self._board_snapshot("live-new", task_ids=["A"])
        self.wf.reserve_board_publish(replacement["handoff_id"], "publisher")
        with closing(sqlite3.connect(self.state)) as db:
            db.execute("UPDATE tasks SET status='running' WHERE task_id='A'")
            db.commit()
        self.wf.record_board_publish(replacement["handoff_id"], "publisher", "submitted", {"synthetic": True})
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")

    def test_unsuccessful_replacement_does_not_coalesce_older_pending_snapshot(self):
        self.wf.submit(self.contract("A"))
        old = self._board_snapshot("success-required-old", task_ids=["A"])
        failed = self._board_snapshot("success-required-failed", task_ids=["A"])
        self.wf.reserve_board_publish(failed["handoff_id"], "publisher")
        self.wf.record_board_publish(failed["handoff_id"], "publisher", "failed", "offline")
        self.assertEqual(self._board_handoff_by_id(old["handoff_id"])["state"], "pending")
        self.assertEqual(self._board_handoff_by_id(failed["handoff_id"])["state"], "failed")


if __name__ == "__main__":
    unittest.main()
