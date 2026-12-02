"""Synthetic local workflow example. No model, thread, network or production access."""
from __future__ import annotations
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("naiconsoles_demo_runtime", root / "tools/workflow-runtime/workflow_runtime.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("workflow runtime is missing from the source bundle")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(prefix="naiconsoles-demo-") as directory:
        sandbox = Path(directory)
        artifact_root = sandbox / "artifacts"
        (artifact_root / "deliverables").mkdir(parents=True)
        workflow = module.Workflow(sandbox / "workflow.sqlite3")
        owner, worker, task = "demo-owner", "demo-worker", "DEMO-001"
        contract = {
            "task_id": task, "scope_version": "v1", "worker": worker, "acceptor": owner,
            "dependencies": [], "artifact_root": str(artifact_root),
            "package_ref": str(root / "docs/demo-package.md"),
            "package_spec": {
                "goal": "Create and read back one synthetic artifact", "inputs": ["docs/demo-package.md"],
                "acceptance": ["The synthetic text and its hash match the declared result"],
                "write_bounds": ["deliverables"], "next_action": "Claim, start and create the synthetic artifact"
            }
        }
        submitted = workflow.submit_package(contract, owner)
        claim = workflow.claim(worker, lease_seconds=60, task_id=task)
        if not claim.get("claimed"):
            raise RuntimeError("synthetic task was not claimable")
        token = claim["claim_token"]  # Kept in memory, never printed or published.
        started = workflow.start(task, worker, token)
        text = "synthetic workflow evidence\n"
        workflow.write_artifact(task, worker, token, "v1", claim["package_generation"], "deliverables/result.txt", text)
        workflow.progress(task, worker, token, "Created synthetic text", "deliverables/result.txt", "Report for owner readback")
        reported = workflow.result(task, worker, token, {"scope_version": "v1", "summary": "Synthetic artifact only", "artifacts": [{"path": "deliverables/result.txt"}]})
        original = artifact_root / "deliverables/result.txt"
        if original.read_text(encoding="utf-8") != text:
            raise RuntimeError("synthetic original-entry readback mismatch")
        digest = hashlib.sha256(original.read_bytes()).hexdigest()
        accepted = workflow.accept(task, owner, "Read the synthetic original and checked the declared text")
        print(json.dumps({"synthetic": True, "submitted": submitted["status"], "started": started["status"], "reported": reported["status"], "accepted": accepted["status"], "artifact_sha256": digest, "external_calls": False}))


if __name__ == "__main__":
    main()
