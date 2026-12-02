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


if __name__ == "__main__":
    unittest.main()
