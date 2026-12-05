from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.agent.persistence import SQLiteStore
from app.agent.records import _payload
from app.core.workspace_recovery import WorkspaceRecoveryRegistry
from app.execution.backend import current_execution_context
from app.execution.gate import ExecutionGate
from app.policy.authorization import AuthorizationContext
from tests.test_execution_gate import RecordingBackend


class SandboxEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        (self.workspace / "tests").mkdir(parents=True)
        (self.workspace / "tests" / "test_example.py").write_text("fixture\n", encoding="utf-8")
        ownership = patch("app.core.workspace_lock.ownership_root", return_value=self.root / "locks")
        ownership.start()
        self.addCleanup(ownership.stop)
        self.backend = RecordingBackend()

    def approved_gate(self, store=None):
        gate = ExecutionGate(AuthorizationContext("user", "run", str(self.workspace)), self.backend, store=store)
        self.addCleanup(gate.close)
        operation = gate.propose_tests({"paths": ["tests"]})["operation_id"]
        gate.preview(operation, emit=lambda preview: None)
        gate.confirm(operation)
        return gate, operation

    def test_gate_records_container_identity_before_backend_crash(self):
        gate, operation = self.approved_gate()
        recorded = []

        def crash(snapshot, arguments, **options):
            context = current_execution_context()
            self.assertIsNotNone(context)
            self.assertEqual(context.operation_id, operation)
            self.assertEqual(WorkspaceRecoveryRegistry(self.workspace).pending()[0]["operation_id"], operation)
            resource = {
                "kind": "docker_container", "name": "codeatlas-" + "a" * 32,
                "container_id": None, "image": "sha256:" + "b" * 64,
                "labels": {"codeatlas.managed-by": "codeatlas", "codeatlas.owner": context.owner,
                           "codeatlas.operation": context.operation_id, "codeatlas.session": context.session_id},
            }
            context.record_resource(resource)
            resource["container_id"] = "c" * 64
            context.record_resource(resource)
            recorded.append(deepcopy(resource))
            raise OSError("controller disconnected")

        with patch.object(self.backend, "run_tests", side_effect=crash):
            result = gate.execute(operation)
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(current_execution_context())
        self.assertEqual(WorkspaceRecoveryRegistry(self.workspace).pending()[0]["resource"], recorded[0])
        self.assertEqual(len(recorded), 1)

    def test_durable_receipt_preserves_only_bounded_diagnosis_and_metrics(self):
        diagnosis = {"category": "oom", "oom_killed": True, "exit_code": 137,
                     "container_status": "exited", "state_error": False}
        metrics = {"containers_created": 1, "docker_commands": 8, "snapshot_bytes": 10240,
                   "duration_ms": 27.5, "work_ms": 20.0, "diagnostic_ms": 2.5, "cleanup_ms": 5.0}
        with SQLiteStore(self.root / "state", workspace=self.workspace) as store:
            gate, operation = self.approved_gate(store)
            response = {"status": "failed", "exit_code": 137, "cleanup_confirmed": True,
                        "diagnosis": {**diagnosis, "private": "do not persist"},
                        "metrics": {**metrics, "command": "do not persist"}}
            with patch.object(self.backend, "run_tests", return_value=response):
                self.assertEqual(gate.execute(operation)["status"], "failed")
            receipt = store.read_session(gate.approvals.session_id)["receipts"][0]
        self.assertEqual(receipt["diagnosis"], diagnosis)
        self.assertEqual(receipt["metrics"], metrics)

    def test_projection_rejects_boolean_counts_and_unbounded_diagnostic_values(self):
        result = _payload({
            "diagnosis": {"category": "private text", "oom_killed": 1, "exit_code": True,
                          "state_error": "raw daemon error", "container_status": "secret"},
            "metrics": {"containers_created": True, "docker_commands": -1, "snapshot_bytes": 0,
                        "duration_ms": -1, "cleanup_ms": True, "private": 12},
        })
        self.assertNotIn("diagnosis", result)
        self.assertEqual(result["metrics"], {"snapshot_bytes": 0})


if __name__ == "__main__":
    unittest.main()
