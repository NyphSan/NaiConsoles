import pathlib
import tempfile
import unittest

from workflow_runtime import ContractError, Workflow


class WorkflowProposalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.artifact_root = self.root / "artifacts"
        self.artifact_root.mkdir()
        self.workflow = Workflow(self.root / "workflow.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def package(self, task_id="PROPOSAL-1"):
        return {
            "task_id": task_id,
            "scope_version": "v1",
            "worker": "thread:role-worker",
            "acceptor": "thread:owner",
            "dependencies": [],
            "artifact_root": str(self.artifact_root),
            "package_ref": str(self.artifact_root / "proposal.md"),
            "package_spec": {
                "goal": "修复岗位发现的 Bug",
                "inputs": ["现场日志"],
                "acceptance": ["原入口回归通过"],
                "write_bounds": ["src/"],
                "next_action": "复现并修复",
            },
        }

    def test_role_can_propose_but_proposal_is_not_executable(self):
        result = self.workflow.propose_package(
            self.package(), "thread:role-worker", "bug", "high", "proposal:1")
        self.assertEqual(result["status"], "proposed")
        self.assertEqual(self.workflow.list_tasks("ready"), [])
        self.assertEqual(self.workflow.list_proposals()[0]["proposal_id"], "proposal:1")

    def test_only_named_acceptor_can_promote(self):
        self.workflow.propose_package(self.package(), "thread:role-worker", proposal_id="proposal:2")
        with self.assertRaises(ContractError):
            self.workflow.promote_proposal("proposal:2", "thread:role-worker")
        promoted = self.workflow.promote_proposal("proposal:2", "thread:owner")
        self.assertEqual(promoted["status"], "submitted")
        self.assertEqual(self.workflow.list_tasks("ready")[0]["task_id"], "PROPOSAL-1")
        self.assertEqual(self.workflow.list_proposals("promoted")[0]["status"], "promoted")

    def test_reject_preserves_proposal_without_creating_task(self):
        self.workflow.propose_package(self.package("PROPOSAL-3"), "thread:role-worker", proposal_id="proposal:3")
        rejected = self.workflow.reject_proposal("proposal:3", "thread:owner", "与当前目标重复")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.workflow.list_tasks(), [])
        self.assertEqual(self.workflow.list_proposals("rejected")[0]["decision"]["reason"], "与当前目标重复")

    def test_proposal_is_idempotent_and_conflicts_are_rejected(self):
        package = self.package("PROPOSAL-4")
        first = self.workflow.propose_package(package, "thread:role-worker", proposal_id="proposal:4")
        second = self.workflow.propose_package(package, "thread:role-worker", proposal_id="proposal:4")
        self.assertTrue(second["idempotent"])
        package["package_spec"]["goal"] = "不同目标"
        with self.assertRaises(ContractError):
            self.workflow.propose_package(package, "thread:role-worker", proposal_id="proposal:4")


if __name__ == "__main__":
    unittest.main()
