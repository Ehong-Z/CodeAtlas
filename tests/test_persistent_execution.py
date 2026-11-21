import hashlib
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.policy.authorization import AuthorizationContext


class PersistentExecutionTests(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module("app.harness.persistence")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parent = Path(self.directory.name)
        self.workspace = self.parent / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        self.store = self.module.SQLiteStore(self.parent / "state", workspace=self.workspace)
        self.addCleanup(self.store.close)
        context = AuthorizationContext(actor="local-test", run_id=str(uuid4()), workspace=str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
        self.gate = ExecutionGate(context, UnavailableBackend(), store=self.store)
        self.addCleanup(self.gate.close)

    def propose(self):
        return self.gate.propose_patch({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 'private-patch-sentinel'\n"}]})["operation_id"]

    def approve(self, operation_id):
        self.gate.preview(operation_id, emit=lambda preview: None)
        self.gate.confirm(operation_id)

    def durable(self):
        return self.store.read_session(self.gate.approvals.session_id)

    def test_patch_lifecycle_and_actual_post_write_hash_survive_reopen(self):
        operation_id = self.propose()
        self.approve(operation_id)
        self.assertEqual(self.gate.execute(operation_id)["status"], "succeeded")
        session_id = self.gate.approvals.session_id
        self.store.close()
        with self.module.SQLiteStore(self.parent / "state", workspace=self.workspace) as reopened:
            records = reopened.read_session(session_id)
        self.assertEqual(records["operations"][0]["status"], "succeeded")
        self.assertEqual(len(records["receipts"]), 1)
        self.assertEqual(records["checkpoints"][-1]["files"][0]["sha256"], hashlib.sha256(self.target.read_bytes()).hexdigest())
        for target in (self.parent / "state").iterdir():
            if target.is_file():
                self.assertNotIn(b"private-patch-sentinel", target.read_bytes())

    def test_intent_commit_failure_prevents_side_effect_and_freezes_gate(self):
        operation_id = self.propose()
        self.approve(operation_id)
        with patch.object(self.store, "transition_operation", side_effect=self.module.PersistenceError("disk failed")):
            with self.assertRaises(self.module.PersistenceError):
                self.gate.execute(operation_id)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        self.assertEqual(self.durable()["operations"][0]["status"], "approved")
        with self.assertRaises(self.module.PersistenceError):
            self.gate.execute(operation_id)

    def test_receipt_commit_failure_keeps_executing_and_returns_unknown(self):
        operation_id = self.propose()
        self.approve(operation_id)
        transition = self.store.transition_operation

        def fail_terminal(session_id, operation, **kwargs):
            if operation["status"] == "succeeded":
                raise self.module.PersistenceError("disk failed")
            return transition(session_id, operation, **kwargs)

        with patch.object(self.store, "transition_operation", side_effect=fail_terminal):
            result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["error"]["code"], "persistence_error")
        self.assertIn("private-patch-sentinel", self.target.read_text(encoding="utf-8"))
        self.assertEqual(self.durable()["operations"][0]["status"], "executing")
        self.assertEqual(self.durable()["receipts"], [])
        self.assertEqual(self.gate.evidence()[0]["result"]["status"], "unknown")
        with self.assertRaises(self.module.PersistenceError):
            self.gate.execute(operation_id)

    def test_preview_or_confirmation_commit_failure_prevents_execution(self):
        operation_id = self.propose()
        self.gate.preview(operation_id, emit=lambda preview: None)
        with patch.object(self.store, "transition_operation", side_effect=self.module.PersistenceError("disk failed")):
            with self.assertRaises(self.module.PersistenceError):
                self.gate.confirm(operation_id)
        with self.assertRaises(self.module.PersistenceError):
            self.gate.execute(operation_id)
        self.assertEqual(self.durable()["operations"][0]["status"], "proposed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_denial_is_durable_without_write(self):
        operation_id = self.propose()
        self.gate.deny(operation_id)
        self.assertEqual(self.durable()["operations"][0]["status"], "cancelled")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_preview_commit_failure_freezes_before_any_confirmation(self):
        operation_id = self.propose()
        with patch.object(self.store, "transition_operation", side_effect=self.module.PersistenceError("disk failed")):
            with self.assertRaises(self.module.PersistenceError):
                self.gate.preview(operation_id, emit=lambda preview: None)
        with self.assertRaises(self.module.PersistenceError):
            self.gate.confirm(operation_id)
        self.assertEqual(self.durable()["operations"][0]["status"], "proposed")

    def test_intent_is_committed_before_backend_and_unavailable_receipt_persisted(self):
        (self.workspace / "tests").mkdir()
        proposal = self.gate.propose_tests({"paths": ["module.py", "tests"]})
        operation_id = proposal["operation_id"]
        self.approve(operation_id)

        def backend(snapshot, arguments, **kwargs):
            self.assertEqual(self.durable()["operations"][0]["status"], "executing")
            self.assertEqual(self.durable()["receipts"], [])
            return {"status": "unavailable", "cleanup_confirmed": False}

        with patch.object(self.gate.backend, "run_tests", side_effect=backend):
            result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.durable()["operations"][0]["status"], "failed")
        self.assertEqual(self.durable()["receipts"][0]["status"], "unavailable")

    def test_post_effect_capture_failure_preserves_receipt_with_unavailable_checkpoint(self):
        operation_id = self.propose()
        self.approve(operation_id)
        with patch.object(self.gate, "_post_checkpoint", return_value=self.gate._checkpoint(snapshot_status="unavailable")):
            result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.durable()["receipts"]), 1)
        self.assertEqual(self.durable()["checkpoints"][-1]["snapshot_status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
