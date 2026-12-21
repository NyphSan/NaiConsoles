import json
import tempfile
import unittest
from pathlib import Path

from heartbeat_policy import (
    DEFAULT_INTERVAL_SECONDS,
    HeartbeatPolicyError,
    choose_tick_action,
    load_policy,
    policy_path,
    save_policy,
)


class HeartbeatPolicyTests(unittest.TestCase):
    def test_default_is_disabled_and_uses_ten_minutes(self):
        with tempfile.TemporaryDirectory() as root:
            policy = load_policy(root)
            self.assertFalse(policy.enabled)
            self.assertEqual(policy.interval_seconds, DEFAULT_INTERVAL_SECONDS)
            self.assertEqual(choose_tick_action(policy, []), {"action": "disabled", "reason": "heartbeat_disabled"})

    def test_save_enable_and_interval_is_atomic_readable_config(self):
        with tempfile.TemporaryDirectory() as root:
            result = save_policy(root, enabled=True, interval_seconds=600, actor="test-owner")
            self.assertEqual(result["policy"]["interval_seconds"], 600)
            self.assertEqual(load_policy(root).to_dict()["enabled"], True)
            raw = json.loads(policy_path(root).read_text(encoding="utf-8"))
            self.assertEqual(raw["updated_by"], "test-owner")

    def test_interval_bounds_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(HeartbeatPolicyError):
                save_policy(root, interval_seconds=59)
            with self.assertRaises(HeartbeatPolicyError):
                save_policy(root, interval_seconds=86401)

    def test_all_board_tasks_have_priority(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [{"task_id": "A", "status": "submitted"}])
            self.assertEqual(result["action"], "board_tasks")
            self.assertEqual(result["task_ids"], ["A"])
            self.assertEqual(result["count"], 1)


    def test_unbound_rows_are_not_presented_as_executable(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "BOUND", "status": "submitted"},
                {"task_id": "ARCHIVED", "status": "submitted"},
            ], available_task_ids={"BOUND"})
            self.assertEqual(result["action"], "board_tasks")
            self.assertEqual(result["task_ids"], ["BOUND"])

    def test_empty_board_enters_optimization_review(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            self.assertEqual(choose_tick_action(load_policy(root), [])["action"], "optimization_review")

    def test_result_waiting_acceptance_does_not_block_executable_task(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "DONE", "status": "result"},
                {"task_id": "WORK", "status": "running"},
            ])
            self.assertEqual(result["action"], "board_tasks")
            self.assertEqual(result["task_ids"], ["WORK"])

    def test_only_result_tasks_go_to_optimization_review(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "DONE-1", "status": "result"},
                {"task_id": "DONE-2", "status": "result"},
            ])
            self.assertEqual(result, {
                "action": "optimization_review",
                "reason": "no_executable_board_task",
                "review_pending_count": 2,
            })

    def test_heartbeat_maintenance_card_is_never_selected_as_work(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "CTRL-HEARTBEAT-POLICY", "status": "running", "goal": "实现心跳设置"},
                {"task_id": "SCL-WORK", "status": "ready", "goal": "推进关卡交互"},
            ])
            self.assertEqual(result["action"], "board_tasks")
            self.assertEqual(result["task_ids"], ["SCL-WORK"])

    def test_multiple_roles_are_returned_together(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "ART", "status": "running"},
                {"task_id": "SCL", "status": "submitted"},
                {"task_id": "NAI", "status": "blocked"},
            ])
            self.assertEqual(result["action"], "board_tasks")
            self.assertEqual(result["task_ids"], ["ART", "SCL", "NAI"])
            self.assertEqual(result["count"], 3)

    def test_only_heartbeat_maintenance_card_enters_optimization(self):
        with tempfile.TemporaryDirectory() as root:
            save_policy(root, enabled=True, actor="test-owner")
            result = choose_tick_action(load_policy(root), [
                {"task_id": "CTRL-HEARTBEAT-POLICY", "status": "running", "goal": "实现心跳设置"},
            ])
            self.assertEqual(result["action"], "optimization_review")


if __name__ == "__main__":
    unittest.main()
