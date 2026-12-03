from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
WEB_BOARD = HERE.parent
sys.path.insert(0, str(WEB_BOARD))
import progress_store as store
import serve


class ProgressStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="fixture-", dir=HERE)
        self.root = Path(self.temp.name)
        self.progress = self.root / "progress"
        self.patches = [
            mock.patch.object(store, "ROOT", HERE / "fixtures"),
            mock.patch.object(store, "VAR_ROOT", self.root),
            mock.patch.object(store, "CONFIG_PATH", HERE / "fixtures" / "roles.json"),
            mock.patch.object(store, "PROGRESS_ROOT", self.progress),
            mock.patch.object(store, "REPORTS_ROOT", self.progress / "reports"),
            mock.patch.object(store, "STATE_PATH", self.progress / "current.json"),
            mock.patch.object(store, "LOCK_PATH", self.progress / ".store.lock"),
        ]
        for patcher in self.patches:
            patcher.start()
        self.addCleanup(self._cleanup)
        self.report = json.loads((HERE / "fixtures" / "progress-report.json").read_text(encoding="utf-8"))

    def _cleanup(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temp.cleanup()

    def test_missing_runtime_roles_default_to_empty(self):
        missing = self.root / "no-roles.json"
        with mock.patch.object(store, "CONFIG_PATH", missing):
            self.assertEqual(store.load_roles(), [])

    def test_submit_and_identical_report_are_idempotent(self):
        first = store.submit_report(self.report)
        second = store.submit_report(json.loads(json.dumps(self.report)))
        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["received_at"], second["received_at"])
        report_files = list((self.progress / "reports").glob("*.json"))
        self.assertEqual(len(report_files), 1)

    def test_same_report_id_with_changed_payload_conflicts(self):
        store.submit_report(self.report)
        changed = json.loads(json.dumps(self.report))
        changed["tasks"][0]["progress"] = "different payload"
        with self.assertRaises(store.ConflictError):
            store.submit_report(changed)

    def test_role_isolation_and_old_tasks_are_retained_as_stale(self):
        store.submit_report(self.report)
        next_report = dict(self.report, report_id="fixture-report-002", reported_at="2026-10-29T01:05:00+08:00", tasks=[] , coverage_note="当前无新的任务")
        store.submit_report(next_report)
        task = store.board_progress()["progress_cards"][0]["tasks"][0]
        self.assertEqual(task["id"], "DEMO-1")
        self.assertTrue(task["stale_in_latest_report"])
        self.assertEqual(task["report_id"], "fixture-report-001")
        self.assertEqual(task["reported_at"], "2026-10-29T01:00:00+08:00")
        second_role = dict(self.report, role="演示执行者", thread_id="demo-thread-b", report_id="fixture-report-003")
        store.submit_report(second_role)
        snapshot = store.board_progress()
        self.assertEqual(len(snapshot["progress_cards"]), 2)
        frame_task = next(row for card in snapshot["progress_cards"] for row in card["tasks"] if row["id"] == "DEMO-1")
        business_task = next(row for card in snapshot["progress_cards"] for row in card["tasks"] if row["role"] == "演示执行者")
        self.assertEqual(frame_task["role"], "演示协调员")
        self.assertFalse(business_task["stale_in_latest_report"])

    def test_board_review_updates_only_matched_card_and_preserves_role_coverage(self):
        source_report = json.loads(json.dumps(self.report))
        source_report["tasks"].append(dict(source_report["tasks"][0], id="DEMO-2", title="未复核的同岗卡", progress="保持原值"))
        original = store.submit_report(source_report)
        later = dict(self.report, report_id="fixture-report-002", reported_at="2026-10-29T01:05:00+08:00", tasks=[], coverage_note="岗位仍以原回报为准")
        store.submit_report(later)
        reviewed_task = dict(source_report["tasks"][0], progress="复核确认此卡证据仍有效", reviewed_report_id=original["report_id"])
        review = dict(self.report, source_class="board_review", report_id="fixture-review-001", reported_at="2026-10-29T01:10:00+08:00", coverage_note="本轮看板复核范围", tasks=[reviewed_task])

        first = store.submit_report(review)
        second = store.submit_report(json.loads(json.dumps(review)))
        snapshot = store.board_progress()
        card = next(task for task in snapshot["progress_cards"][0]["tasks"] if task["id"] == "DEMO-1")
        coverage = snapshot["role_coverage"][0]

        self.assertFalse(first["idempotent"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(coverage["report_id"], "fixture-report-002")
        self.assertEqual(coverage["coverage_note"], "岗位仍以原回报为准")
        self.assertEqual(card["source_class"], "board_review")
        self.assertEqual(card["report_id"], "fixture-review-001")
        self.assertEqual(card["reviewed_report_id"], "fixture-report-001")
        self.assertEqual(card["coverage_note"], "本轮看板复核范围")
        self.assertTrue(card["stale_in_latest_report"])
        untouched = next(task for task in snapshot["progress_cards"][0]["tasks"] if task["id"] == "DEMO-2")
        self.assertEqual(untouched["source_class"], "role_self_report")
        self.assertEqual(untouched["progress"], "保持原值")
        self.assertTrue(untouched["stale_in_latest_report"])

        with self.assertRaises(store.ConflictError):
            store.submit_report(dict(self.report, report_id="delayed-report", reported_at="2026-10-29T01:07:00+08:00"))
        current_role_report = dict(self.report, report_id="fixture-report-003", reported_at="2026-10-29T01:15:00+08:00")
        store.submit_report(current_role_report)
        restored = next(task for task in store.board_progress()["progress_cards"][0]["tasks"] if task["id"] == "DEMO-1")
        self.assertEqual(restored["source_class"], "role_self_report")
        self.assertEqual(restored["report_id"], "fixture-report-003")
        self.assertNotIn("reviewed_report_id", restored)

    def test_board_review_rejects_stale_report_binding_without_writing(self):
        store.submit_report(self.report)
        newer = dict(self.report, report_id="fixture-report-002", reported_at="2026-10-29T01:05:00+08:00")
        store.submit_report(newer)
        review = dict(self.report, source_class="board_review", report_id="fixture-review-stale", reported_at="2026-10-29T01:10:00+08:00", tasks=[dict(self.report["tasks"][0], reviewed_report_id="fixture-report-001")])

        with self.assertRaises(store.ConflictError):
            store.submit_report(review)
        self.assertFalse(store._report_path("fixture-review-stale").exists())
        latest_card = store.board_progress()["progress_cards"][0]["tasks"][0]
        self.assertEqual(latest_card["report_id"], "fixture-report-002")
        self.assertEqual(latest_card["source_class"], "role_self_report")

    def test_board_review_requires_reviewed_report_id(self):
        invalid = dict(self.report, source_class="board_review", tasks=[dict(self.report["tasks"][0])])
        with self.assertRaises(store.ValidationError):
            store.normalize_report(invalid)

    def test_bad_schema_duplicate_ids_and_empty_coverage_rejected(self):
        bad = dict(self.report, schema_version=2)
        with self.assertRaises(store.ValidationError):
            store.normalize_report(bad)
        duplicate = json.loads(json.dumps(self.report))
        duplicate["tasks"].append(dict(duplicate["tasks"][0]))
        with self.assertRaises(store.ValidationError):
            store.normalize_report(duplicate)
        empty_without_note = dict(self.report, tasks=[], coverage_note="")
        with self.assertRaises(store.ValidationError):
            store.normalize_report(empty_without_note)
        too_many = dict(self.report, tasks=[dict(self.report["tasks"][0]) for _ in range(501)])
        with self.assertRaises(store.ValidationError):
            store.normalize_report(too_many)

    def test_identity_boundary_and_oversize_payload(self):
        forged = dict(self.report, role="演示协调员", thread_id="someone-else")
        with self.assertRaises(store.IdentityError):
            store.submit_report(forged)
        with self.assertRaises(store.ValidationError):
            store.normalize_report(self.report, store.MAX_PAYLOAD_BYTES + 1)

    def test_older_report_is_rejected_and_timestamp_requires_timezone(self):
        store.submit_report(self.report)
        older = dict(self.report, report_id="fixture-report-older", reported_at="2026-10-29T00:59:00+08:00")
        with self.assertRaises(store.ConflictError):
            store.submit_report(older)
        self.assertEqual(len(list((self.progress / "reports").glob("*.json"))), 1)
        without_timezone = dict(self.report, reported_at="2026-10-29T01:01:00")
        with self.assertRaises(store.ValidationError):
            store.normalize_report(without_timezone)

    def test_acceptance_and_evidence_paths_are_preserved_as_role_text(self):
        normalized = store.normalize_report(self.report)
        task = normalized["tasks"][0]
        self.assertEqual(task["acceptance"]["state"], "未验收")
        self.assertEqual(task["acceptance"]["scope"], "本岗位报告的验收说明")
        self.assertEqual(task["evidence"][0]["path"], "../outside-fixture.txt")
        self.assertEqual(task["evidence"][0].get("source_class"), None)

    def test_http_path_guards_reject_traversal_and_private_store(self):
        fixtures = HERE / "fixtures"
        with mock.patch.object(serve, "ROOT", fixtures), mock.patch.object(serve, "ARTIFACTS", fixtures), mock.patch.object(serve, "PROGRESS_ROOT", fixtures / "progress"):
            with self.assertRaises(PermissionError):
                serve._resolve_static_target("/%2e%2e/test_progress_store.py")
            with self.assertRaises(PermissionError):
                serve._resolve_static_target("/var/board/progress/current.json")
            with self.assertRaises(PermissionError):
                serve._resolve_static_target("/config/roles.json")
            with self.assertRaises(ValueError):
                serve._resolve_evidence_path(str(HERE / "test_progress_store.py"))

    def test_explicit_inbox_import_uses_fixed_paths_and_isolates_each_role(self):
        inbox_root = self.root / "inbox"
        inbox_root.mkdir()
        roles = [
            {"role": "演示协调员", "thread_id": "demo-thread-a"},
            {"role": "演示执行者", "thread_id": "demo-thread-b"},
            {"role": "示例导入员", "thread_id": "demo-thread-c"},
            {"role": "示例审阅者", "thread_id": "demo-thread-d"},
            {"role": "../escape", "thread_id": "fixture-thread-e"},
        ]
        config_path = self.root / "roles.json"
        config_path.write_text(json.dumps(roles, ensure_ascii=False), encoding="utf-8")
        valid = dict(self.report, report_id="inbox-import-001")
        (inbox_root / "演示协调员.json").write_text("\ufeff" + json.dumps(valid, ensure_ascii=False), encoding="utf-8")
        mismatch = dict(self.report, role="演示执行者", thread_id="demo-thread-b", report_id="inbox-forged-role")
        (inbox_root / "示例导入员.json").write_text(json.dumps(mismatch, ensure_ascii=False), encoding="utf-8")
        (inbox_root / "示例审阅者.json").write_text("{malformed", encoding="utf-8")
        escaped = dict(self.report, role="../escape", thread_id="demo-thread-e", report_id="inbox-path-escape")
        (self.root / "escape.json").write_text(json.dumps(escaped, ensure_ascii=False), encoding="utf-8")

        with mock.patch.object(store, "ROOT", self.root), mock.patch.object(store, "VAR_ROOT", self.root), mock.patch.object(store, "CONFIG_PATH", config_path):
            first = store.import_inbox_reports()
            second = store.import_inbox_reports()

        states = [row["state"] for row in first["results"]]
        self.assertEqual(states, ["imported", "missing", "error", "error", "error"])
        self.assertEqual(first["counts"], {"imported": 1, "idempotent": 0, "missing": 1, "error": 3})
        self.assertIn("role/thread_id", first["results"][2]["error"])
        self.assertIn("valid UTF-8 JSON", first["results"][3]["error"])
        self.assertIn("outside inbox", first["results"][4]["error"])
        self.assertEqual(second["results"][0]["state"], "idempotent")
        self.assertEqual(second["counts"]["idempotent"], 1)
        self.assertEqual(len(list((self.progress / "reports").glob("*.json"))), 1)


class BoardInventoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="inventory-fixture-")
        self.root = Path(self.tmp.name)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.lock = self.root / ".lock"
        self.thread = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        self.role = "fixture-role"
        self.acceptance = {"state": "已验收", "scope": "fixture-scope-v1", "acceptor": "fixture-acceptor", "evidence": ["fixture-evidence"]}
        self.current_task = {"id": "FIXTURE-1", "title": "Synthetic accepted task", "state": "已完成", "acceptance": dict(self.acceptance), "progress": "结果已交付", "goal": "synthetic", "dependencies": [], "blocker": "", "next": "generic stale next", "evidence": [], "handoff": {"summary": "untrusted self-reported handoff", "task_ids": ["FORGED-ID"]}, "acceptance_review": {"report_id": "forged-self-report"}, "role": self.role, "thread_id": self.thread, "report_id": "current-report", "reported_at": "2026-12-04T00:00:00Z", "source_class": "role_self_report"}
        base_task = {key: value for key, value in self.current_task.items() if key not in ("role", "thread_id", "report_id", "reported_at", "source_class", "acceptance_review")}
        original_task = dict(base_task, acceptance={"state": "未验收", "scope": "fixture-scope-v0", "acceptor": "未知", "evidence": []})
        self.source = {"schema_version": 1, "role": self.role, "thread_id": self.thread, "report_id": "source-report", "reported_at": "2026-12-03T00:00:00Z", "coverage_note": "fixture", "tasks": [original_task]}
        reviewed_task = dict(base_task, handoff={"summary": "Continue the verified follow-up", "task_ids": ["FIXTURE-NEXT"]}, reviewed_report_id="source-report")
        self.review = {"schema_version": 1, "role": self.role, "thread_id": self.thread, "report_id": "review-report", "reported_at": "2026-12-03T01:00:00Z", "coverage_note": "fixture review", "source_class": "board_review", "tasks": [reviewed_task]}
        self.current_report = {"schema_version": 1, "role": self.role, "thread_id": self.thread, "report_id": "current-report", "reported_at": "2026-12-04T00:00:00Z", "coverage_note": "fixture current", "tasks": [base_task]}
        self.state = {
            "schema_version": 1,
            "reports": {
                "source-report": {"role": self.role, "thread_id": self.thread, "source_class": "role_self_report", "reported_at": "2026-12-03T00:00:00Z", "received_at": "2026-12-03T00:00:01Z"},
                "review-report": {"role": self.role, "thread_id": self.thread, "source_class": "board_review", "reported_at": "2026-12-03T01:00:00Z", "received_at": "2026-12-03T01:00:01Z"},
                "current-report": {"role": self.role, "thread_id": self.thread, "source_class": "role_self_report", "reported_at": "2026-12-04T00:00:00Z", "received_at": "2026-12-04T00:00:01Z"},
            },
            "role_latest": {self.thread + ":" + self.role: "current-report"},
            "tasks": {
                self.thread + ":FIXTURE-1": self.current_task,
                **{f"old-thread-{index}:FIXTURE-1": {"id": "FIXTURE-1", "role": self.role, "thread_id": f"old-thread-{index}"} for index in range(1, 6)},
                "old-thread-a:FIXTURE-HIST-A": {"id": "FIXTURE-HIST-A", "role": "old-role", "thread_id": "old-thread-a"},
                "old-thread-b:FIXTURE-HIST-B": {"id": "FIXTURE-HIST-B", "role": "old-role", "thread_id": "old-thread-b"},
            },
        }
        self._write_report(self.source)
        self._write_report(self.review)
        self._write_report(self.current_report)
        self.patches = [
            mock.patch.object(store, "PROGRESS_ROOT", self.root),
            mock.patch.object(store, "REPORTS_ROOT", self.reports),
            mock.patch.object(store, "LOCK_PATH", self.lock),
            mock.patch.object(store, "_read_state", side_effect=lambda: json.loads(json.dumps(self.state))),
            mock.patch.object(store, "_report_path", side_effect=lambda report_id: self.reports / (report_id + ".json")),
        ]
        for patcher in self.patches:
            patcher.start()
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        self.tmp.cleanup()

    def _write_report(self, report):
        (self.reports / (report["report_id"] + ".json")).write_text(json.dumps(report), encoding="utf-8")

    def test_current_review_handoff_survives_self_report_role_coverage(self):
        handoff = {"summary": "Accepted phase continues in explicit next task", "task_ids": ["FIXTURE-NEXT"]}
        self.review["tasks"][0]["handoff"] = handoff
        self._write_report(self.review)
        self.state["tasks"][self.thread + ":FIXTURE-1"] = dict(self.review["tasks"][0], role=self.role, thread_id=self.thread, report_id="review-report", source_class="board_review")
        result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
        self.assertEqual(result["progress_cards"][0]["source_class"], "role_self_report")
        self.assertEqual(result["progress_cards"][0]["tasks"][0]["handoff"], handoff)

    def test_inventory_separates_bound_tasks_old_identity_records_and_unreported_roles(self):
        roles = [{"role": self.role, "thread_id": self.thread}, {"role": "unreported", "thread_id": "fixture-unreported"}]
        result = store.board_progress(roles)
        self.assertEqual(result["inventory"]["bound_task_count"], 1)
        self.assertEqual(result["inventory"]["historical_unique_task_count"], 2)
        self.assertEqual(result["inventory"]["historical_record_count"], 7)
        self.assertEqual(result["inventory"]["duplicate_bound_record_count"], 5)
        self.assertEqual(result["inventory"]["total_known_task_count"], 3)
        self.assertEqual(len(result["role_coverage"]), 2)
        self.assertEqual(result["role_coverage"][1]["state"], "not_reported")
        self.assertTrue(all(row["history_read_only"] for row in result["historical_records"]))

    def test_server_derived_acceptance_review_survives_exact_same_scope_self_report(self):
        result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
        task = result["progress_cards"][0]["tasks"][0]
        self.assertEqual(task["source_class"], "role_self_report")
        self.assertEqual(task["acceptance_review"]["report_id"], "review-report")
        self.assertEqual(task["acceptance_review"]["state"], "已验收")
        self.assertEqual(task["acceptance_review"]["handoff"], {"summary": "Continue the verified follow-up", "task_ids": ["FIXTURE-NEXT"]})
        self.assertNotIn("handoff", task)

    def test_latest_matching_review_wins_over_later_different_scope_review(self):
        newer = json.loads(json.dumps(self.review))
        newer["report_id"] = "review-newer-other-scope"
        newer["reported_at"] = "2026-12-03T02:00:00Z"
        newer["tasks"][0]["acceptance"]["scope"] = "different-scope"
        self.state["reports"][newer["report_id"]] = {"role": self.role, "thread_id": self.thread, "source_class": "board_review", "reported_at": newer["reported_at"], "received_at": "2026-12-03T02:00:01Z"}
        self._write_report(newer)
        result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
        self.assertEqual(result["progress_cards"][0]["tasks"][0]["acceptance_review"]["report_id"], "review-report")

    def test_a_review_can_reference_another_valid_review(self):
        later = json.loads(json.dumps(self.review))
        later["report_id"] = "review-again"
        later["reported_at"] = "2026-12-03T02:00:00Z"
        later["tasks"][0]["reviewed_report_id"] = "review-report"
        self.state["reports"][later["report_id"]] = {"role": self.role, "thread_id": self.thread, "source_class": "board_review", "reported_at": later["reported_at"], "received_at": "2026-12-03T02:00:01Z"}
        self._write_report(later)
        result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
        self.assertEqual(result["progress_cards"][0]["tasks"][0]["acceptance_review"]["report_id"], "review-again")

    def test_self_report_proof_is_ignored_and_acceptance_change_invalidates_review(self):
        for field, value in (("state", "部分验收"), ("scope", "fixture-scope-v2"), ("acceptor", "other-acceptor"), ("evidence", ["other-evidence"])):
            with self.subTest(field=field):
                self.state["tasks"][self.thread + ":FIXTURE-1"]["acceptance"] = dict(self.acceptance, **{field: value})
                self.current_report["tasks"][0]["acceptance"] = dict(self.acceptance, **{field: value})
                self._write_report(self.current_report)
                result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
                task = result["progress_cards"][0]["tasks"][0]
                self.assertNotIn("acceptance_review", task)

    def test_review_identity_mismatch_is_rejected(self):
        self.review["thread_id"] = "some-other-thread"
        self._write_report(self.review)
        result = store.board_progress([{"role": self.role, "thread_id": self.thread}])
        self.assertNotIn("acceptance_review", result["progress_cards"][0]["tasks"][0])



if __name__ == "__main__":
    unittest.main()
