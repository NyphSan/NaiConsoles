import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
BOARD_ROOT = HERE.parent
sys.path.insert(0, str(BOARD_ROOT))

import board_task_recovery as recovery  # noqa: E402


def task_xml(*, multiple="IgnoreNew", restart=False, command=None):
    command = command or sys.executable
    restart_xml = (
        "<RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>"
        if restart else ""
    )
    return f'''<?xml version="1.0"?>
    <Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
      <Settings><MultipleInstancesPolicy>{multiple}</MultipleInstancesPolicy>{restart_xml}</Settings>
      <Actions><Exec><Command>{command}</Command>
        <Arguments>-X utf8 -B "{recovery.RUNNER_SCRIPT}"</Arguments>
        <WorkingDirectory>{recovery.BOARD_ROOT}</WorkingDirectory>
      </Exec></Actions>
    </Task>'''


class TaskContractTests(unittest.TestCase):
    def test_accepts_wrapper_action_ignore_new_and_scheduler_retry_disabled(self):
        result = recovery.validate_task_xml(task_xml())
        self.assertTrue(result["action_matches"])
        self.assertEqual("IgnoreNew", result["multiple_instances_policy"])
        self.assertEqual(
            {"configured": False, "interval": None, "count": None, "wrapper_owns_bounded_retries": True},
            result["restart_on_failure"],
        )

    def test_rejects_scheduler_retry_that_would_multiply_wrapper_budget(self):
        with self.assertRaises(recovery.RecoveryRefused):
            recovery.validate_task_xml(task_xml(restart=True))

    def test_rejects_wrong_wrapper_or_working_directory(self):
        wrong = task_xml().replace(str(recovery.BOARD_ROOT), str(recovery.BOARD_ROOT.parent))
        with self.assertRaises(recovery.RecoveryRefused):
            recovery.validate_task_xml(wrong)
        wrong = task_xml().replace(str(recovery.RUNNER_SCRIPT), str(recovery.BOARD_ROOT / "other.py"))
        with self.assertRaises(recovery.RecoveryRefused):
            recovery.validate_task_xml(wrong)

    def test_rejects_non_ignore_new_instance_policy(self):
        with self.assertRaises(recovery.RecoveryRefused):
            recovery.validate_task_xml(task_xml(multiple="Parallel"))

    def test_explicit_task_name_is_quoted_as_a_literal(self):
        self.assertEqual("'Demo Board'", recovery._ps_literal("Demo Board"))
        self.assertEqual("'Demo''Board'", recovery._ps_literal("Demo'Board"))


class RecoveryDecisionTests(unittest.TestCase):
    def test_start_only_when_task_ready_and_port_empty(self):
        self.assertEqual(
            "start_exact_task",
            recovery.classify_state(task_state="Ready", listeners=[], expected_process=False, http_ok=False),
        )

    def test_healthy_instance_is_never_restarted(self):
        self.assertEqual(
            "healthy_noop",
            recovery.classify_state(
                task_state="Running", listeners=[{"OwningProcess": 123}], expected_process=True, http_ok=True
            ),
        )

    def test_refuses_foreign_multiple_or_unhealthy_listener(self):
        listener = {"OwningProcess": 456}
        self.assertEqual(
            "refuse_foreign_listener",
            recovery.classify_state(task_state="Ready", listeners=[listener], expected_process=False, http_ok=True),
        )
        self.assertEqual(
            "refuse_multiple_listeners",
            recovery.classify_state(task_state="Ready", listeners=[listener, listener], expected_process=True, http_ok=True),
        )
        self.assertEqual(
            "refuse_unhealthy_expected_process",
            recovery.classify_state(task_state="Running", listeners=[listener], expected_process=True, http_ok=False),
        )

    def test_refuses_task_running_without_listener_and_unknown_state(self):
        self.assertEqual(
            "refuse_task_running_without_listener",
            recovery.classify_state(task_state="Running", listeners=[], expected_process=False, http_ok=False),
        )
        self.assertEqual(
            "refuse_task_not_ready",
            recovery.classify_state(task_state="Disabled", listeners=[], expected_process=False, http_ok=False),
        )


class RecoveryTransitionTests(unittest.TestCase):
    def test_explicit_start_waits_through_running_without_listener_then_returns_healthy(self):
        before = {"decision": "start_exact_task"}
        starting = {"decision": "refuse_task_running_without_listener"}
        healthy = {"decision": "healthy_noop"}
        with patch.object(recovery, "inspect", side_effect=[before, starting, healthy]), patch.object(
            recovery, "_powershell"
        ) as start_task, patch.object(recovery.time, "sleep"):
            result = recovery.recover(task_name="Demo Board Task")
        self.assertEqual("started_exact_task", result["action"])
        self.assertEqual(healthy, result["after"])
        start_task.assert_called_once()

    def test_explicit_start_times_out_without_restarting_or_killing(self):
        before = {"decision": "start_exact_task"}
        starting = {"decision": "refuse_task_running_without_listener"}
        clock = iter([0.0, 0.0, 1.0])
        with patch.object(recovery, "inspect", side_effect=[before, starting]), patch.object(
            recovery, "_powershell"
        ) as start_task, patch.object(recovery.time, "sleep"), patch.object(
            recovery.time, "monotonic", side_effect=lambda: next(clock)
        ):
            with self.assertRaises(recovery.RecoveryRefused):
                recovery.recover(task_name="Demo Board Task", timeout_seconds=1.0)
        start_task.assert_called_once()


if __name__ == "__main__":
    unittest.main()
