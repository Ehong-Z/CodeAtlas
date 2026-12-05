import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.execution.snapshot import capture_snapshot
from app.agent.checkpoint import build_checkpoint


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state = root / "state"
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        self.persistence = importlib.import_module("app.agent.persistence")
        self.recovery = importlib.import_module("app.agent.recovery")
        self.store = self.persistence.SQLiteStore(self.state, workspace=self.workspace)
        self.addCleanup(self.store.close)
        self.session_id = "session-recovery"
        self.run_id = "run-recovery"
        self.policy_version = "phase4b-v1"
        self.store.create_session(
            session_id=self.session_id,
            run_id=self.run_id,
            workspace=str(self.workspace),
            policy_version=self.policy_version,
            task="private recovery task sentinel",
        )

    def snapshot_checkpoint(self, paths=("module.py",)):
        snapshot = capture_snapshot(self.workspace, list(paths))
        return snapshot, build_checkpoint(self.workspace, self.policy_version, snapshot=snapshot)

    def operation(self, *, operation_id="operation-recovery", status="proposed", snapshot=None, action="apply_patch"):
        if snapshot is None:
            snapshot, checkpoint = self.snapshot_checkpoint()
        else:
            checkpoint = build_checkpoint(self.workspace, self.policy_version, snapshot=snapshot)
        operation = {
            "operation_id": operation_id,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "workspace": str(self.workspace),
            "policy_version": self.policy_version,
            "actor": "test-user",
            "action": action,
            "arguments": {"request": {"changes": [{"path": "module.py", "content": "value = 2\n"}]}},
            "target_snapshot": snapshot.fingerprint,
            "status": "proposed",
            "created_at": 1.0,
            "ttl_seconds": 300,
        }
        self.store.transition_operation(self.session_id, operation, checkpoint=checkpoint, expected_status=None, event_type="operation_proposed")
        if status == "proposed":
            return operation, checkpoint, snapshot
        operation = {**operation, "status": "approved"}
        self.store.transition_operation(self.session_id, operation, checkpoint=checkpoint, expected_status="proposed", event_type="operation_approved")
        if status == "approved":
            return operation, checkpoint, snapshot
        operation = {**operation, "status": "executing"}
        self.store.transition_operation(self.session_id, operation, checkpoint=checkpoint, expected_status="approved", event_type="operation_executing")
        if status == "executing":
            return operation, checkpoint, snapshot
        receipt_status = "unknown" if status == "unknown" else status
        receipt = {"status": receipt_status, "snapshot_sha256": snapshot.fingerprint}
        operation = {**operation, "status": status}
        self.store.transition_operation(self.session_id, operation, checkpoint=checkpoint, receipt=receipt, expected_status="executing", event_type="operation_finished")
        return operation, checkpoint, snapshot

    def manager(self):
        return self.recovery.RecoveryManager(self.store)

    def test_inspect_returns_projected_evidence_without_private_payload(self):
        self.operation(status="approved")
        result = self.manager().inspect(self.session_id)
        self.assertEqual(result.get("status"), "ok")
        self.assertEqual(result.get("session_id"), self.session_id)
        self.assertEqual(result["operations"][0]["status"], "approved")
        self.assertNotIn("private recovery task sentinel", str(result))
        self.assertNotIn("value = 2", str(result))

    def test_approved_operation_is_invalidated_after_restart(self):
        self.operation(status="approved")
        result = self.manager().resume(self.session_id)
        self.assertIn(result.get("status"), {"denied", "expired", "awaiting_approval", "reconciled"})
        self.assertFalse(result.get("replayed", False))
        records = self.store.read_session(self.session_id)
        self.assertNotEqual(records["operations"][0]["status"], "approved")

    def test_executing_without_receipt_becomes_unknown_and_requires_reconciliation(self):
        self.operation(status="executing")
        result = self.manager().resume(self.session_id)
        self.assertIn(result.get("status"), {"unknown", "reconciliation_required"})
        self.assertTrue(result.get("requires_reconciliation", True))
        self.assertFalse(result.get("replayed", False))
        records = self.store.read_session(self.session_id)
        self.assertEqual(records["operations"][0]["status"], "unknown")
        self.assertEqual(records["receipts"][0]["status"], "unknown")

    def test_current_snapshot_change_blocks_resume_before_any_side_effect(self):
        self.operation(status="approved")
        self.target.write_text("value = 99\n", encoding="utf-8")
        result = self.manager().resume(self.session_id)
        self.assertIn(result.get("status"), {"denied", "conflict", "workspace_changed", "reconciled"})
        self.assertIn(result.get("error", {}).get("code"), {"workspace_changed", "snapshot_changed", "approval_expired", None})
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 99\n")

    def test_terminal_operation_is_reported_without_replay(self):
        self.operation(status="succeeded")
        before = self.target.read_bytes()
        result = self.manager().resume(self.session_id)
        self.assertIn(result.get("status"), {"ok", "succeeded", "completed", "reconciled"})
        self.assertFalse(result.get("replayed", False))
        self.assertEqual(self.target.read_bytes(), before)
        records = self.store.read_session(self.session_id)
        self.assertEqual(records["operations"][0]["status"], "succeeded")
        self.assertEqual(len(records["receipts"]), 1)

    def test_unknown_reconciliation_does_not_blindly_replay_patch(self):
        self.operation(status="executing")
        self.target.write_text("value = 2\n", encoding="utf-8")
        result = self.manager().reconcile(self.session_id, "operation-recovery")
        self.assertIn(result.get("status"), {"succeeded", "unknown", "reconciliation_required"})
        self.assertFalse(result.get("replayed", False))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")
        records = self.store.read_session(self.session_id)
        self.assertEqual(records["operations"][0]["status"], "succeeded" if result.get("status") == "succeeded" else "unknown")

    def test_directory_additions_are_detected_in_original_selection(self):
        source = self.workspace / "src"
        source.mkdir()
        (source / "main.py").write_text("initial", encoding="utf-8")
        snapshot, _ = self.snapshot_checkpoint(("src",))
        self.operation(status="approved", snapshot=snapshot)
        (source / "added.py").write_text("external", encoding="utf-8")
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["operations"][0]["workspace_check"], "changed")

    def test_nested_file_selection_does_not_scan_unselected_siblings(self):
        source = self.workspace / "src"
        source.mkdir()
        (source / "main.py").write_text("initial", encoding="utf-8")
        snapshot, _ = self.snapshot_checkpoint(("src/main.py",))
        self.operation(status="approved", snapshot=snapshot)
        (source / "sibling.py").write_text("external", encoding="utf-8")
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["operations"][0]["workspace_check"], "unchanged")

    def test_empty_directory_selection_is_recaptured(self):
        (self.workspace / "empty").mkdir()
        snapshot, _ = self.snapshot_checkpoint(("empty",))
        self.operation(status="approved", snapshot=snapshot)
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["operations"][0]["workspace_check"], "unchanged")

    def test_unknown_remains_unknown_on_every_resume_and_reconcile(self):
        self.operation(status="executing")
        self.manager().resume(self.session_id)
        for result in (self.manager().resume(self.session_id), self.manager().reconcile(self.session_id, "operation-recovery")):
            self.assertEqual(result["status"], "unknown")
            self.assertTrue(result["requires_reconciliation"])
            self.assertFalse(result["replayed"])
        self.assertEqual(len(self.store.read_session(self.session_id)["receipts"]), 1)

    def test_terminal_receipt_does_not_hide_later_worktree_changes(self):
        self.operation(status="succeeded")
        self.target.write_text("external", encoding="utf-8")
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["operations"][0]["status"], "succeeded")
        self.assertEqual(result["operations"][0]["workspace_check"], "changed")

    def test_deleted_target_is_unavailable_without_replay(self):
        self.operation(status="executing")
        self.target.unlink()
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["operations"][0]["workspace_check"], "unavailable")
        self.assertFalse(self.target.exists())

    def test_git_head_change_blocks_matching_file_snapshot(self):
        marker = self.workspace / ".git"
        marker.mkdir()
        (marker / "HEAD").write_text("a" * 40 + "\n", encoding="ascii")
        self.operation(status="approved")
        (marker / "HEAD").write_text("b" * 40 + "\n", encoding="ascii")
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["operations"][0]["workspace_check"], "changed")

    def test_unavailable_git_evidence_does_not_claim_unchanged(self):
        self.operation(status="approved")
        checkpoint = self.store.read_session(self.session_id)["checkpoints"][0]
        checkpoint["git_head_status"] = "unavailable"
        from app.agent.persistence import _encoded
        self.store._connection.execute("UPDATE checkpoints SET data=?", (_encoded(checkpoint),))
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["operations"][0]["workspace_check"], "unavailable")

    def test_recovery_store_never_rewrites_terminal_operation(self):
        _, checkpoint, _ = self.operation(status="cancelled")
        before = self.store.read_session(self.session_id)
        with self.assertRaises(self.persistence.PersistenceError):
            self.store.recover_operation(self.session_id, "operation-recovery", expected_status="cancelled", status="unknown", checkpoint=checkpoint, receipt={"status": "unknown"})
        self.assertEqual(self.store.read_session(self.session_id), before)

    def test_recovery_transaction_rolls_back_when_checkpoint_write_fails(self):
        self.operation(status="executing")
        before = self.store.read_session(self.session_id)
        with patch.object(self.store, "_write_checkpoint", side_effect=self.persistence.PersistenceError("private failure")):
            with self.assertRaises(self.persistence.PersistenceError):
                self.manager().resume(self.session_id)
        self.assertEqual(self.store.read_session(self.session_id), before)

    def test_legacy_checkpoint_without_scope_is_never_claimed_unchanged(self):
        _, checkpoint, _ = self.operation(status="approved")
        checkpoint.pop("selected_paths", None)
        from app.agent.persistence import _encoded
        self.store._connection.execute("UPDATE checkpoints SET data=?", (_encoded(checkpoint),))
        result = self.manager().resume(self.session_id)
        self.assertEqual(result["operations"][0]["workspace_check"], "unavailable")


if __name__ == "__main__":
    unittest.main()
