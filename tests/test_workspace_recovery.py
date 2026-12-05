from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.core.workspace_recovery import WorkspaceRecoveryRegistry, WorkspaceRecoveryError
from app.execution.gate import ExecutionGate
from app.agent.persistence import SQLiteStore
from app.agent.recovery import RecoveryManager
from app.policy.authorization import AuthorizationContext
from tests.test_execution_gate import RecordingBackend


class WorkspaceRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        patcher = patch("app.core.workspace_lock.ownership_root", return_value=self.root / "locks")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.registry = WorkspaceRecoveryRegistry(self.workspace)

    def intent(self, state_dir=None):
        self.registry.record_intent("operation", state_dir=state_dir, session_id="session", backend_identity={"action": "run_tests", "name": "fixture"})

    def test_other_state_dir_observes_pending_operation(self):
        self.intent(self.root / "state-a")
        other = WorkspaceRecoveryRegistry(self.workspace)
        self.assertEqual(other.pending()[0]["operation_id"], "operation")
        with self.assertRaises(WorkspaceRecoveryError):
            other.ensure_clear()

    def test_lost_initialized_registry_does_not_mean_no_pending(self):
        from app.core.workspace_lock import workspace_control_directory
        self.intent()
        (workspace_control_directory(self.workspace) / "recovery.json").unlink()
        with self.assertRaises(WorkspaceRecoveryError):
            WorkspaceRecoveryRegistry(self.workspace).ensure_clear()

    def test_sqlite_receipt_with_conflicting_cleanup_fields_cannot_settle(self):
        import sqlite3
        from contextlib import closing
        with SQLiteStore(self.root / "state-a", workspace=self.workspace) as store:
            gate, _, operation = self.gate(store)
            with patch.object(gate.recovery_registry, "record_receipt", side_effect=WorkspaceRecoveryError("interrupted")):
                self.assertEqual(gate.execute(operation)["status"], "unknown")
            with closing(sqlite3.connect(store.state_directory / "state.sqlite3")) as connection:
                with connection:
                    row = connection.execute("SELECT data FROM receipts WHERE operation_id=?", (operation,)).fetchone()[0]
                    connection.execute("UPDATE receipts SET data=? WHERE operation_id=?", ('{"cleanup_confirmed":false,' + row[1:], operation))
            with self.assertRaises(WorkspaceRecoveryError):
                self.registry.reconcile(operation)

    def test_resume_waits_for_live_execution_receipt(self):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError
        import threading
        with SQLiteStore(self.root / "state-a", workspace=self.workspace) as store:
            gate, backend, operation = self.gate(store)
            entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
            def run(*args, **kwargs):
                entered.set()
                release.wait(5)
                return {"status": "succeeded", "cleanup_confirmed": True, "exit_code": 0}
            backend.run_tests = run
            def resume():
                attempted.set()
                return RecoveryManager(store).resume(gate.approvals.session_id)
            with ThreadPoolExecutor(max_workers=2) as executor:
                executing = executor.submit(gate.execute, operation)
                try:
                    self.assertTrue(entered.wait(3))
                    recovering = executor.submit(resume)
                    self.assertTrue(attempted.wait(3))
                    with self.assertRaises(TimeoutError):
                        recovering.result(timeout=0.1)
                finally:
                    release.set()
                self.assertEqual(executing.result(timeout=5)["status"], "succeeded")
                self.assertFalse(recovering.result(timeout=5)["requires_reconciliation"])

    def test_probe_unknown_blocks_a_different_state_directory(self):
        backend = RecordingBackend()
        def check():
            self.assertEqual(self.registry.pending()[0]["action"], "backend_check")
            return {"status": "unknown", "cleanup_confirmed": False}
        backend.check = check
        result = self.registry.check_backend(backend)
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["requires_reconciliation"])
        with self.assertRaises(WorkspaceRecoveryError):
            WorkspaceRecoveryRegistry(self.workspace).ensure_clear()

    def test_clean_probe_commits_receipt_before_clearing_intent(self):
        backend = RecordingBackend()
        backend.check = lambda: {"status": "ready", "cleanup_confirmed": True}
        self.assertEqual(self.registry.check_backend(backend)["status"], "ready")
        self.assertEqual(self.registry.pending(), [])
        self.assertEqual(len(list(self.registry._path().parent.glob("receipt-*.json"))), 1)

    def test_resume_in_another_store_reports_shared_unknown(self):
        self.intent(self.root / "state-a")
        with SQLiteStore(self.root / "state-b", workspace=self.workspace) as store:
            gate, _, _ = self.gate(store)
            result = RecoveryManager(store).resume(gate.approvals.session_id)
        self.assertTrue(result["requires_reconciliation"])
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(any(item["operation_id"] == "operation" and not item["replayed"] for item in result["operations"]))

    def test_intent_commit_failure_freezes_gate_without_backend_effects(self):
        from app.agent.persistence import PersistenceError
        gate, backend, operation = self.gate()
        with patch.object(gate.recovery_registry, "record_intent", side_effect=OSError("disk full")):
            with self.assertRaises(PersistenceError):
                gate.execute(operation)
        self.assertEqual(backend.calls, [])
        with self.assertRaises(PersistenceError):
            gate.propose_tests({"paths": ["tests"]})

    def test_missing_authoritative_store_blocks_execution(self):
        self.intent(self.root / "missing")
        with self.assertRaises(WorkspaceRecoveryError):
            self.registry.reconcile("operation")
        self.assertEqual(len(self.registry.pending()), 1)

    def test_crash_between_receipt_and_registry_update_requires_reconcile(self):
        self.intent()
        receipt = {"status": "succeeded", "result_sha256": "a" * 64, "cleanup_confirmed": True}
        self.registry.commit_memory_receipt("operation", receipt)
        restarted = WorkspaceRecoveryRegistry(self.workspace)
        with self.assertRaises(WorkspaceRecoveryError):
            restarted.ensure_clear()
        restarted.reconcile("operation")
        self.assertEqual(restarted.pending(), [])

    def test_memory_receipt_can_be_reconciled_from_another_store(self):
        self.intent()
        self.registry.commit_memory_receipt("operation", {"status": "succeeded", "result_sha256": "a" * 64, "cleanup_confirmed": True})
        with SQLiteStore(self.root / "other-state", workspace=self.workspace) as store:
            result = RecoveryManager(store).reconcile("session", "operation")
        self.assertFalse(result["replayed"])
        self.assertFalse(result["requires_reconciliation"])
        self.assertEqual(self.registry.pending(), [])

    def test_unknown_receipt_and_conflicting_intent_remain_pending(self):
        self.intent()
        with self.assertRaises(WorkspaceRecoveryError):
            self.intent()
        self.registry.commit_memory_receipt("operation", {"status": "unknown", "cleanup_confirmed": False})
        with self.assertRaises(WorkspaceRecoveryError):
            self.registry.record_receipt("operation", receipt_reference={})
        self.assertEqual(len(self.registry.pending()), 1)

    def gate(self, store=None):
        (self.workspace / "tests").mkdir(exist_ok=True)
        (self.workspace / "tests" / "test_fixture.py").write_text("pass\n", encoding="utf-8")
        backend = RecordingBackend()
        gate = ExecutionGate(AuthorizationContext("fixture", "run", str(self.workspace)), backend, store=store)
        self.addCleanup(gate.close)
        operation = gate.propose_tests({"paths": ["tests"]})["operation_id"]
        gate.preview(operation, emit=lambda value: None)
        gate.confirm(operation)
        return gate, backend, operation

    def test_durable_receipt_requires_explicit_cross_store_reconciliation(self):
        with SQLiteStore(self.root / "state-a", workspace=self.workspace) as store:
            gate, backend, operation = self.gate(store)
            with patch.object(gate.recovery_registry, "record_receipt", side_effect=WorkspaceRecoveryError("injected commit interruption")):
                result = gate.execute(operation)
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(len(backend.calls), 1)
            with SQLiteStore(self.root / "state-b", workspace=self.workspace) as other_store:
                other, other_backend, other_operation = self.gate(other_store)
                with self.assertRaises(WorkspaceRecoveryError):
                    other.execute(other_operation)
                self.assertEqual(other_backend.calls, [])
            result = RecoveryManager(store).reconcile(gate.approvals.session_id, operation)
            self.assertFalse(result["requires_reconciliation"])
            self.assertEqual(self.registry.pending(), [])

    def test_lost_authoritative_database_blocks_a_new_gate(self):
        store = SQLiteStore(self.root / "state-a", workspace=self.workspace)
        gate, backend, operation = self.gate(store)
        with patch.object(gate.recovery_registry, "record_receipt", side_effect=WorkspaceRecoveryError("injected interruption")):
            self.assertEqual(gate.execute(operation)["status"], "unknown")
        store.close()
        (self.root / "state-a" / "state.sqlite3").unlink()
        other, other_backend, other_operation = self.gate()
        with self.assertRaises(WorkspaceRecoveryError):
            other.execute(other_operation)
        self.assertEqual(other_backend.calls, [])
        self.assertEqual(len(backend.calls), 1)
        with self.assertRaises(WorkspaceRecoveryError):
            self.registry.reconcile(operation)

    def test_success_without_confirmed_cleanup_is_unknown_and_blocks_new_execution(self):
        gate, backend, operation = self.gate()
        backend.run_tests = lambda *args, **kwargs: {"status": "succeeded", "cleanup_confirmed": False}
        self.assertEqual(gate.execute(operation)["status"], "unknown")
        other, other_backend, other_operation = self.gate()
        with self.assertRaises(WorkspaceRecoveryError):
            other.execute(other_operation)
        self.assertEqual(other_backend.calls, [])

    def resource(self, *, operation_id="operation", session_id="session", container_id=None):
        return {"kind": "docker_container", "name": "codeatlas-" + "a" * 32, "container_id": container_id, "image": "sha256:" + "b" * 64, "labels": {"codeatlas.managed-by": "codeatlas", "codeatlas.owner": hashlib.sha256(self.registry.workspace.encode()).hexdigest(), "codeatlas.operation": operation_id, "codeatlas.session": session_id}}

    def orphan(self, *, container_id=None, present=True):
        backend = RecordingBackend()
        self.registry.record_intent("operation", state_dir=None, session_id="session", backend_identity={"action": "run_tests", "backend": backend.identity()})
        resource = self.resource(container_id=container_id)
        self.registry.record_resource("operation", resource)
        observed = {**resource, "container_id": container_id or "c" * 64} if present else resource
        backend.inspect_resource = Mock(return_value={"status": "present" if present else "absent", "resource": observed})
        backend.cleanup_resource = Mock(return_value={"status": "cleaned" if present else "absent", "cleanup_confirmed": True})
        return RecoveryManager(SimpleNamespace(workspace=self.workspace)), backend, resource

    def test_resource_identity_only_allows_first_full_container_id(self):
        self.intent()
        resource = self.resource()
        self.registry.record_resource("operation", resource)
        resource["container_id"] = "c" * 64
        self.registry.record_resource("operation", resource)
        for field, changed in (("container_id", None), ("container_id", "d" * 64), ("name", "codeatlas-" + "d" * 32), ("image", "sha256:" + "d" * 64), ("labels", {**resource["labels"], "codeatlas.owner": "d" * 64})):
            with self.subTest(field=field, changed=changed):
                with self.assertRaises(WorkspaceRecoveryError):
                    self.registry.record_resource("operation", {**resource, field: changed})
        self.assertEqual(self.registry.pending()[0]["resource"], resource)

    def test_resource_schema_rejects_unknown_fields_and_non_container_actions(self):
        self.intent()
        resource = self.resource()
        for changed in ({**resource, "extra": True}, {**resource, "container_id": "c" * 12}, {**resource, "labels": {**resource["labels"], "extra": "label"}}):
            with self.assertRaises(WorkspaceRecoveryError):
                self.registry.record_resource("operation", changed)
        self.registry.commit_memory_receipt("operation", {"status": "unavailable", "result_sha256": "a" * 64})
        self.registry.reconcile("operation")
        self.registry.record_intent("patch", state_dir=None, session_id="session", backend_identity={"action": "apply_patch"})
        with self.assertRaises(WorkspaceRecoveryError):
            self.registry.record_resource("patch", self.resource(operation_id="patch"))

    def test_probe_resource_is_registered_inside_execution_context(self):
        from app.execution.backend import current_execution_context
        backend = RecordingBackend()
        def check():
            context = current_execution_context()
            resource = self.resource(operation_id=context.operation_id, session_id=context.session_id)
            resource["name"] = "codeatlas-probe-" + "a" * 32
            context.record_resource(resource)
            return {"status": "unknown", "cleanup_confirmed": False}
        backend.check = check
        result = self.registry.check_backend(backend)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(self.registry.pending()[0]["resource"]["name"], "codeatlas-probe-" + "a" * 32)
        self.assertIsNone(current_execution_context())

    def test_cleanup_preview_has_no_delete_and_confirmation_binds_full_id(self):
        manager, backend, resource = self.orphan()
        preview = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(preview["status"], "cleanup_required")
        self.assertEqual(preview["resource"]["container_id"], "c" * 64)
        backend.cleanup_resource.assert_not_called()
        backend.inspect_resource.return_value = {"status": "present", "resource": {**resource, "container_id": "d" * 64}}
        result = manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(result["status"], "conflict")
        backend.cleanup_resource.assert_not_called()
        self.assertEqual(len(self.registry.pending()), 1)

    def test_cleanup_requires_confirmation_and_commits_unknown_abandonment(self):
        manager, backend, _ = self.orphan(container_id="c" * 64)
        preview = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, "incorrect")["status"], "conflict")
        backend.cleanup_resource.assert_not_called()
        result = manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual(result["outcome"], "unknown")
        self.assertFalse(result["requires_reconciliation"])
        self.assertFalse(result["replayed"])
        self.assertEqual(self.registry.pending(), [])
        self.assertEqual(self.registry.abandonment("operation")["outcome"], "unknown")
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, preview["confirmation"]), result)
        self.assertEqual(backend.cleanup_resource.call_count, 1)
        with self.assertRaises(WorkspaceRecoveryError):
            self.intent()

    def test_preview_persists_discovered_id_and_disappearance_requires_fresh_confirmation(self):
        manager, backend, resource = self.orphan()
        present = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(self.registry.pending()[0]["resource"]["container_id"], "c" * 64)
        backend.cleanup_resource.assert_not_called()
        backend.inspect_resource.return_value = {"status": "absent", "resource": {**resource, "container_id": "c" * 64}}
        backend.cleanup_resource.return_value = {"status": "absent", "cleanup_confirmed": True}
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, present["confirmation"])["status"], "conflict")
        backend.cleanup_resource.assert_not_called()
        absent = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(absent["status"], "cleanup_required")
        self.assertEqual(absent["resource_status"], "absent")
        self.assertNotEqual(absent["confirmation"], present["confirmation"])
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, absent["confirmation"])["status"], "abandoned")
        self.assertEqual(self.registry.pending(), [])

    def test_absent_container_still_requires_explicit_abandonment(self):
        manager, backend, _ = self.orphan(container_id="c" * 64, present=False)
        preview = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(preview["resource_status"], "absent")
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual(len(self.registry.pending()), 1)
        result = manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual(backend.cleanup_resource.call_count, 1)

    def test_absent_container_without_full_id_keeps_pending_until_identity_is_known(self):
        from app.core.workspace_recovery import cleanup_confirmation
        manager, backend, resource = self.orphan(present=False)
        preview = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(preview["status"], "unknown")
        self.assertEqual(preview["error"]["code"], "resource_identity_unconfirmed")
        self.assertNotIn("confirmation", preview)
        self.assertTrue(preview["requires_reconciliation"])
        self.assertEqual(len(self.registry.pending()), 1)
        result = manager.cleanup_orphan("session", "operation", backend, "unconfirmed")
        self.assertEqual(result["status"], "unknown")
        backend.cleanup_resource.assert_not_called()
        intent = self.registry.pending()[0]
        with self.assertRaises(WorkspaceRecoveryError):
            self.registry.record_abandonment("operation", resource=resource, resource_status="absent", confirmation=cleanup_confirmation(self.registry.workspace, intent, resource, "absent"))
        backend.inspect_resource.return_value = {"status": "present", "resource": {**resource, "container_id": "c" * 64}}
        backend.cleanup_resource.return_value = {"status": "cleaned", "cleanup_confirmed": True}
        identified = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(identified["status"], "cleanup_required")
        self.assertEqual(identified["resource"]["container_id"], "c" * 64)
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, identified["confirmation"])["status"], "abandoned")

    def test_cleanup_failure_keeps_original_pending_and_has_no_abandonment(self):
        manager, backend, _ = self.orphan()
        preview = manager.preview_cleanup("session", "operation", backend)
        backend.cleanup_resource.return_value = {"status": "unknown", "cleanup_confirmed": False}
        result = manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["requires_reconciliation"])
        self.assertEqual(len(self.registry.pending()), 1)
        self.assertIsNone(self.registry.abandonment("operation"))

    def test_cleanup_rejects_backend_drift_and_legacy_identity(self):
        manager, backend, _ = self.orphan()
        backend.identity = lambda: {"name": "changed"}
        result = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(result["status"], "conflict")
        backend.inspect_resource.assert_not_called()
        self.assertEqual(manager.preview_cleanup("wrong-session", "operation", backend)["status"], "conflict")

    def test_legacy_record_without_resource_cannot_invoke_backend_cleanup(self):
        self.intent()
        backend = RecordingBackend()
        backend.inspect_resource = Mock()
        result = RecoveryManager(SimpleNamespace(workspace=self.workspace)).preview_cleanup("session", "operation", backend)
        self.assertEqual(result["error"]["code"], "cleanup_identity_unavailable")
        backend.inspect_resource.assert_not_called()

    def test_abandonment_commit_interruption_reconciles_without_repeating_cleanup(self):
        manager, backend, _ = self.orphan()
        preview = manager.preview_cleanup("session", "operation", backend)
        with patch.object(WorkspaceRecoveryRegistry, "finish_abandonment", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(len(self.registry.pending()), 1)
        self.assertIsNotNone(self.registry.abandonment("operation"))
        preview = manager.preview_cleanup("session", "operation", backend)
        self.assertEqual(preview["next_action"], "reconcile")
        result = manager.reconcile("session", "operation")
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual(self.registry.pending(), [])
        self.assertEqual(backend.cleanup_resource.call_count, 1)

    def test_abandonment_write_failure_requires_new_confirmation_after_deletion(self):
        import app.core.workspace_recovery as recovery_module
        manager, backend, resource = self.orphan(container_id="c" * 64)
        preview = manager.preview_cleanup("session", "operation", backend)
        original_write = recovery_module._write_json
        def fail_audit(path, value):
            if path.name.startswith("abandonment-"):
                raise OSError("audit disk full")
            return original_write(path, value)
        with patch.object(recovery_module, "_write_json", side_effect=fail_audit):
            with self.assertRaises(OSError):
                manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])
        self.assertEqual(len(self.registry.pending()), 1)
        self.assertIsNone(self.registry.abandonment("operation"))
        backend.inspect_resource.return_value = {"status": "absent", "resource": resource}
        backend.cleanup_resource.return_value = {"status": "absent", "cleanup_confirmed": True}
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])["status"], "conflict")
        refreshed = manager.preview_cleanup("session", "operation", backend)
        result = manager.cleanup_orphan("session", "operation", backend, refreshed["confirmation"])
        self.assertEqual(result["status"], "abandoned")
        self.assertEqual(backend.cleanup_resource.call_count, 2)

    def test_hard_exit_releases_lock_and_preserves_exact_resource_for_confirmation(self):
        resource = self.resource(container_id="c" * 64)
        script = """import json, os, sys
from pathlib import Path
from unittest.mock import patch
from app.core.workspace_lock import workspace_write_scope
from app.core.workspace_recovery import WorkspaceRecoveryRegistry
root, workspace, resource = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
with patch('app.core.workspace_lock.ownership_root', return_value=root / 'locks'):
    with workspace_write_scope(workspace):
        registry = WorkspaceRecoveryRegistry(workspace)
        registry.record_intent('operation', state_dir=None, session_id='session', backend_identity={'action':'run_tests','backend':{'name':'test-double','network':'none'}})
        registry.record_resource('operation', resource)
        os._exit(23)
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.root), str(self.workspace), json.dumps(resource)], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(WorkspaceRecoveryRegistry(self.workspace).pending()[0]["resource"], resource)
        backend = RecordingBackend()
        backend.inspect_resource = Mock(return_value={"status": "present", "resource": resource})
        backend.cleanup_resource = Mock(return_value={"status": "cleaned", "cleanup_confirmed": True})
        manager = RecoveryManager(SimpleNamespace(workspace=self.workspace))
        preview = manager.preview_cleanup("session", "operation", backend)
        backend.cleanup_resource.assert_not_called()
        self.assertEqual(manager.cleanup_orphan("session", "operation", backend, preview["confirmation"])["status"], "abandoned")
        self.assertEqual(self.registry.pending(), [])

    def test_sqlite_cleanup_keeps_unknown_operation_and_resume_requires_new_approval(self):
        from app.execution.backend import current_execution_context
        with SQLiteStore(self.root / "state-a", workspace=self.workspace) as store:
            gate, backend, operation_id = self.gate(store)
            def run(*args, **kwargs):
                context = current_execution_context()
                resource = self.resource(operation_id=operation_id, session_id=gate.approvals.session_id, container_id="c" * 64)
                context.record_resource(resource)
                return {"status": "unknown", "cleanup_confirmed": False}
            backend.run_tests = run
            self.assertEqual(gate.execute(operation_id)["status"], "unknown")
            registered = deepcopy(self.registry.pending()[0]["resource"])
            backend.inspect_resource = Mock(return_value={"status": "present", "resource": registered})
            backend.cleanup_resource = Mock(return_value={"status": "cleaned", "cleanup_confirmed": True})
            manager = RecoveryManager(store)
            preview = manager.preview_cleanup(gate.approvals.session_id, operation_id, backend)
            result = manager.cleanup_orphan(gate.approvals.session_id, operation_id, backend, preview["confirmation"])
            self.assertEqual(result["outcome"], "unknown")
            records = store.read_session(gate.approvals.session_id)
            self.assertEqual(records["operations"][0]["status"], "unknown")
            self.assertEqual(records["receipts"][0]["status"], "unknown")
            resumed = manager.resume(gate.approvals.session_id)
            self.assertFalse(resumed["requires_reconciliation"])
            self.assertTrue(resumed["operations"][0]["abandoned"])
            self.assertEqual(len(backend.calls), 0)
