import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from app.execution.gate import ExecutionGate
from app.harness.persistence import PersistenceError, SQLiteStore
from app.policy.authorization import AuthorizationContext
from app.runtime.conversation import ChatConversation
from app.web.tasks import TaskManager, WebTaskError
from tests.test_coding_workflow import FixtureBackend


class WebTaskTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.store = SQLiteStore(root / "state", workspace=self.workspace)
        self.addCleanup(self.store.close)
        self.manager = TaskManager(self.workspace, store=self.store, backend=FixtureBackend([]))
        self.addCleanup(self.manager.close)

    def wait_for(self, task_id, predicate=None):
        predicate = predicate or (lambda detail: not detail["active"])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            detail = self.manager.get_task(task_id)
            if predicate(detail):
                return detail
            time.sleep(0.01)
        self.fail("任务没有到达预期状态。")

    def proposal(self, request_id="patch"):
        return {"request_id": request_id, "mode": "tool", "prompt": "修改module", "tool_name": "propose_patch", "arguments": {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}}

    def create_proposal(self):
        task_id = self.manager.create_task(self.proposal())["task_id"]
        detail = self.wait_for(task_id, lambda item: item["pending_approval"] is not None)
        return task_id, {key: detail["pending_approval"][key] for key in ("operation_id", "snapshot_sha256")}

    def test_demo_stream_and_persistent_event_identity(self):
        with patch("app.web.tasks.OpenAICompatibleModel") as model:
            task = self.manager.create_task({"request_id": "demo", "prompt": "查看文件", "mode": "demo"})
            detail = self.wait_for(task["task_id"])
        model.assert_not_called()
        self.assertEqual(detail["status"], "incomplete")
        self.assertEqual(detail["approval_status"], "none")
        self.assertEqual(detail["report_status"], "blocked")
        events = detail["events"]
        self.assertTrue(any(event["event_type"] == "model_delta" for event in events))
        self.assertTrue(any(event.get("tool_name") == "list_files" for event in events))
        audit = self.store.read_session(task["task_id"])["events"]
        self.assertEqual([event["event_id"] for event in events], [event["event_id"] for event in audit])
        self.assertEqual([event["sequence"] for event in events], list(range(len(events))))
        self.assertEqual(self.manager.events(task["task_id"], 3), events[4:])
        self.assertEqual(self.manager.events(task["task_id"], len(events)), [])
        self.assertEqual(self.manager.inspect_session(task["task_id"])["session"]["session_id"], task["task_id"])
        self.assertEqual(self.manager.inspect_session(task["task_id"])["session"]["status"], detail["status"])

    def test_creation_and_continuation_are_idempotent_across_restart(self):
        payload = {"request_id": "once", "prompt": "查看文件", "mode": "demo"}
        task_id = self.manager.create_task(payload)["task_id"]
        self.wait_for(task_id)
        before = self.manager.events(task_id)
        self.manager.close()
        self.manager = TaskManager(self.workspace, store=self.store)
        self.addCleanup(self.manager.close)
        self.assertEqual(self.manager.create_task(payload)["task_id"], task_id)
        self.assertEqual(len(self.manager.events(task_id)), len(before))
        self.assertEqual([(event["type"], event["event_type"]) for event in self.manager.events(task_id)], [(event["type"], event["event_type"]) for event in before])
        with self.assertRaises(WebTaskError) as conflict:
            self.manager.create_task({**payload, "prompt": "不同消息"})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")
        continuation = {"request_id": "next", "prompt": "继续查看", "mode": "demo"}
        self.manager.continue_task(task_id, continuation)
        detail = self.wait_for(task_id)
        self.manager.continue_task(task_id, continuation)
        self.assertEqual(len(self.manager.get_task(task_id)["messages"]), len(detail["messages"]))
        self.assertEqual(self.manager.recover(task_id)["replayed"], False)

    def test_approval_denial_and_duplicate_rejection(self):
        task_id, approval = self.create_proposal()
        detail = self.manager.get_task(task_id)
        self.assertEqual((detail["status"], detail["report_status"], detail["approval_status"]), ("awaiting_approval", "waiting", "pending"))
        self.assertIn("+value = 2", detail["pending_approval"]["diff"])
        self.manager.approve(task_id, {**approval, "decision": "deny"})
        with self.assertRaises(WebTaskError):
            self.manager.approve(task_id, {**approval, "decision": "approve"})
        final = self.wait_for(task_id)
        self.assertEqual(final["status"], "denied")
        self.assertEqual(final["approval_status"], "denied")
        self.assertFalse(final["completion_report"]["is_complete"])
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_approval_binding_and_workspace_conflict(self):
        task_id, approval = self.create_proposal()
        with self.assertRaises(WebTaskError) as wrong_snapshot:
            self.manager.approve(task_id, {**approval, "snapshot_sha256": "0" * 64, "decision": "approve"})
        self.assertEqual(wrong_snapshot.exception.status_code, 409)
        self.target.write_bytes(b"external = 3\n")
        self.manager.approve(task_id, {**approval, "decision": "approve"})
        final = self.wait_for(task_id)
        self.assertEqual(final["status"], "conflict")
        self.assertEqual(final["approval_status"], "conflict")
        self.assertEqual(self.target.read_bytes(), b"external = 3\n")

    def test_approved_patch_preserves_report_separation(self):
        task_id, approval = self.create_proposal()
        self.manager.approve(task_id, {**approval, "decision": "approve"})
        final = self.wait_for(task_id)
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertEqual(final["approval_status"], "approved")
        self.assertEqual(final["report_status"], "blocked")
        self.assertFalse(final["completion_report"]["is_complete"])

    def test_unavailable_backend_cannot_apply_approved_patch(self):
        self.manager.close()
        self.manager = TaskManager(self.workspace, store=self.store)
        self.addCleanup(self.manager.close)
        task_id, approval = self.create_proposal()
        self.manager.approve(task_id, {**approval, "decision": "approve"})
        final = self.wait_for(task_id)
        self.assertEqual(final["status"], "backend_unavailable")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_expiry_cancel_and_workspace_serialization(self):
        self.manager.approval_timeout_seconds = 0.2
        task_id, approval = self.create_proposal()
        with self.assertRaises(WebTaskError) as busy:
            self.manager.create_task({"request_id": "busy", "prompt": "查看"})
        self.assertEqual(busy.exception.code, "workspace_busy")
        final = self.wait_for(task_id)
        self.assertEqual(final["approval_status"], "expired")
        self.assertEqual(final["error_code"], "approval_expired")
        with self.assertRaises(WebTaskError):
            self.manager.approve(task_id, {**approval, "decision": "approve"})
        self.manager.approval_timeout_seconds = 5
        task_id = self.manager.create_task(self.proposal("cancel"))["task_id"]
        self.wait_for(task_id, lambda detail: detail["pending_approval"] is not None)
        self.manager.cancel(task_id)
        final = self.wait_for(task_id)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["approval_status"], "cancelled")
        self.assertEqual(self.manager.inspect_session(task_id)["session"]["status"], "cancelled")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_restart_expires_persisted_approval_without_replay(self):
        self.manager.close()
        conversation = ChatConversation(store=self.store, workspace=self.workspace)
        context = AuthorizationContext(actor="local-web-user", run_id="interrupted-run", workspace=str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
        gate = ExecutionGate(context, FixtureBackend([]), store=self.store)
        conversation.link_operation_session(gate.approvals.session_id)
        operation = gate.propose_patch(self.proposal()["arguments"])
        self.store.append_event(conversation.session_id, "custom", payload={"web_mode": "tool", "web_status": "awaiting_approval", "web_approval_status": "pending"})
        gate.close()
        self.manager = TaskManager(self.workspace, store=self.store)
        self.addCleanup(self.manager.close)
        detail = self.manager.get_task(conversation.session_id)
        self.assertEqual(detail["status"], "interrupted")
        self.assertEqual(self.manager.inspect_session(conversation.session_id)["session"]["status"], detail["status"])
        self.assertEqual(next(session for session in self.manager.list_sessions() if session["session_id"] == conversation.session_id)["status"], detail["status"])
        self.assertEqual(detail["approval_status"], "expired")
        self.assertIsNone(detail["pending_approval"])
        self.assertEqual(self.store.read_session(operation["session_id"])["operations"][0]["status"], "cancelled")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_external_change_blocks_recovery_and_continuation(self):
        task_id = self.manager.create_task({"request_id": "original", "prompt": "查看"})["task_id"]
        self.wait_for(task_id)
        self.target.write_bytes(b"external = 4\n")
        for action in (lambda: self.manager.recover(task_id), lambda: self.manager.continue_task(task_id, {"request_id": "changed", "prompt": "继续"})):
            with self.assertRaises(WebTaskError) as conflict:
                action()
            self.assertEqual(conflict.exception.code, "workspace_changed")

    def test_invalid_payload_and_model_opt_in(self):
        for payload in ({"request_id": "a", "prompt": "ok", "workspace": "other"}, {"request_id": "a", "prompt": "ok", "mode": []}, {"request_id": "a", "prompt": "ok", "mode": "tool", "tool_name": "shell"}):
            with self.assertRaises(WebTaskError):
                self.manager.create_task(payload)
        with self.assertRaises(WebTaskError) as unavailable:
            self.manager.create_task({"request_id": "model", "prompt": "test", "mode": "model"})
        self.assertEqual(unavailable.exception.code, "model_not_configured")

    def test_secrets_do_not_enter_audit_or_history(self):
        task_id = self.manager.create_task({"request_id": "sensitive-request", "prompt": "api_key=secret-test-value 查看"})["task_id"]
        self.wait_for(task_id)
        serialized = json.dumps(self.manager.inspect_session(task_id), ensure_ascii=False)
        self.assertNotIn("secret-test-value", serialized)
        self.assertNotIn("sensitive-request", serialized)
        self.assertFalse(any("text" in event for event in self.store.read_session(task_id)["events"]))

    def test_failed_approval_audit_never_authorizes_execution(self):
        task_id, approval = self.create_proposal()
        append = self.store.append_event

        def unavailable(session_id, event_type, **options):
            if event_type == "approval_decided":
                raise PersistenceError("injected failure")
            return append(session_id, event_type, **options)

        with patch.object(self.store, "append_event", side_effect=unavailable):
            with self.assertRaises(PersistenceError):
                self.manager.approve(task_id, {**approval, "decision": "approve"})
        self.assertEqual(self.manager.get_task(task_id)["approval_status"], "pending")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        self.manager.cancel(task_id)
        self.wait_for(task_id)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_browser_expiry_respects_gate_operation_deadline(self):
        task_id, approval = self.create_proposal()
        pending = self.manager.get_task(task_id)["pending_approval"]
        operation = pending["operation"]
        gate_expires = time.time() - time.monotonic() + operation["created_at"] + operation["ttl_seconds"]
        self.assertLessEqual(pending["expires_at"], gate_expires + 0.01)
        self.assertAlmostEqual(pending["expires_at"], gate_expires, delta=0.02)
        self.manager.approve(task_id, {**approval, "decision": "deny"})
        self.wait_for(task_id)

    def test_close_wakes_approval_even_when_cancellation_audit_fails(self):
        task_id, approval = self.create_proposal()
        append = self.store.append_event

        def unavailable(session_id, event_type, **options):
            if event_type == "task_cancelled":
                raise PersistenceError("injected cancellation audit failure")
            return append(session_id, event_type, **options)

        with patch.object(self.store, "append_event", side_effect=unavailable):
            self.manager.close()
        self.assertFalse(self.manager.get_task(task_id)["active"])
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        with self.assertRaises(WebTaskError):
            self.manager.approve(task_id, {**approval, "decision": "approve"})

    def test_lost_receipt_requires_reconciliation_without_replay(self):
        transition = self.store.transition_operation

        def lose_receipt(session_id, operation, **options):
            if options.get("event_type") == "operation_finished":
                raise PersistenceError("injected receipt loss")
            return transition(session_id, operation, **options)

        with patch.object(self.store, "transition_operation", side_effect=lose_receipt):
            task_id, approval = self.create_proposal()
            self.manager.approve(task_id, {**approval, "decision": "approve"})
            final = self.wait_for(task_id)
        self.assertEqual(final["status"], "unknown")
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        with self.assertRaises(WebTaskError) as unknown:
            self.manager.recover(task_id)
        self.assertEqual(unknown.exception.code, "operation_outcome_unknown")
        records = self.store.read_session(task_id)
        linked = ChatConversation.linked_operation_sessions(records)[0]
        result = self.manager.reconcile(task_id, {"session_id": linked, "operation_id": approval["operation_id"]})
        self.assertTrue(result["requires_reconciliation"])
        self.assertFalse(result["replayed"])
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")

    def test_reconnect_reads_have_no_persistent_side_effects(self):
        task_id = self.manager.create_task({"request_id": "read", "prompt": "查看"})["task_id"]
        self.wait_for(task_id)
        before = self.store.read_session(task_id)
        self.manager.close()
        self.manager = TaskManager(self.workspace, store=self.store)
        self.addCleanup(self.manager.close)
        for unused in range(3):
            self.manager.get_task(task_id)
            self.manager.events(task_id, 0)
            self.manager.list_sessions()
            self.manager.inspect_session(task_id)
        self.assertEqual(self.store.read_session(task_id), before)


if __name__ == "__main__":
    unittest.main()
