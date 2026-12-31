from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app.execution.backend import ExecutionBackend, UnavailableBackend
from app.execution.gate import ExecutionGate
from app.agent.runner import run_task
from app.agent.persistence import PersistenceError
from app.policy.approvals import ApprovalConflict
from app.policy.authorization import AuthorizationContext
from app.models.messages import checked_messages
from tests.fake_model import FakeModel
from app.tools.controlled import ControlledToolRegistry


class RecordingBackend(ExecutionBackend):
    def __init__(self):
        self.calls = []

    def identity(self):
        return {"name": "test-double", "network": "none"}

    def check(self):
        return {"status": "ready", "cleanup_confirmed": True}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        self.calls.append((snapshot.fingerprint, deepcopy(arguments)))
        return {"status": "succeeded", "exit_code": 0, "output": "fixture", "cleanup_confirmed": True}


class ExecutionGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "tests").mkdir()
        self.target = self.root / "tests" / "test_example.py"
        self.target.write_text("print('never run on host')", encoding="utf-8")
        self.backend = RecordingBackend()
        self.gate = ExecutionGate(AuthorizationContext("user", "run", str(self.root)), self.backend)
        self.arguments = {"paths": ["tests"]}

    def proposal(self):
        return self.gate.propose_tests(self.arguments)["operation_id"]

    def approve(self, operation_id):
        previews = []
        self.gate.preview(operation_id, emit=previews.append)
        self.gate.confirm(operation_id)
        return previews[0]

    def test_preview_and_denial_never_execute_or_change_source(self):
        before = self.target.read_bytes()
        operation_id = self.proposal()
        previews = []
        self.gate.preview(operation_id, emit=previews.append)
        self.gate.deny(operation_id)
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(previews[0]["manifest"]["files"][0]["path"], "tests/test_example.py")
        self.assertEqual(previews[0]["policy_decision"], self.gate.policy.decide("run_tests"))
        self.assertEqual(self.gate.propose_tests(self.arguments)["error"]["code"], "previously_denied")

    def test_execution_requires_preview_confirmation_and_single_use(self):
        operation_id = self.proposal()
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        with self.assertRaises(ApprovalConflict):
            self.gate.confirm(operation_id)
        self.approve(operation_id)
        result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(self.gate.approvals.inspect(operation_id)["status"], "succeeded")
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        self.assertEqual(len(self.backend.calls), 1)

    def test_source_changes_after_preview_or_after_confirmation_revoke_execution(self):
        for confirm_first in (False, True):
            with self.subTest(confirm_first=confirm_first):
                operation_id = self.proposal()
                self.gate.preview(operation_id, emit=lambda preview: None)
                if confirm_first:
                    self.gate.confirm(operation_id)
                self.target.write_text(self.target.read_text(encoding="utf-8") + "\nchanged", encoding="utf-8")
                with self.assertRaises(ApprovalConflict):
                    if confirm_first:
                        self.gate.execute(operation_id)
                    else:
                        self.gate.confirm(operation_id)
        self.assertEqual(self.backend.calls, [])

    def test_changed_backend_or_foreign_session_cannot_consume_approval(self):
        operation_id = self.proposal()
        self.approve(operation_id)
        other = ExecutionGate(AuthorizationContext("user", "run", str(self.root)), self.backend)
        with self.assertRaises(ApprovalConflict):
            other.execute(operation_id)
        self.backend.identity = lambda: {"name": "changed"}
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        self.assertEqual(self.backend.calls, [])

    def test_unavailable_backend_does_not_fallback_to_host(self):
        self.gate.backend = UnavailableBackend()
        operation_id = self.proposal()
        self.approve(operation_id)
        self.assertEqual(self.gate.execute(operation_id)["status"], "unavailable")
        self.assertEqual(self.gate.approvals.inspect(operation_id)["status"], "failed")
        self.assertEqual(self.backend.calls, [])

    def test_controlled_tool_boundary_mismatch_never_reaches_gate(self):
        registry = ControlledToolRegistry(self.gate)
        before = self.target.read_bytes()
        requests = {
            "run_tests": ("propose_tests", self.arguments),
            "propose_patch": ("propose_patch", {"changes": [{"path": "tests/test_example.py", "base_sha256": hashlib.sha256(before).hexdigest(), "content": "value = 2\n"}]}),
        }
        for name, (method, arguments) in requests.items():
            original = registry._specs[name]
            for field, value in (("execution_domain", "host_read_only"), ("approval", "none")):
                with self.subTest(tool=name, field=field), patch.object(self.gate, method) as operation:
                    registry._specs[name] = replace(original, **{field: value})
                    try:
                        result = registry.execute(name, arguments)
                    finally:
                        registry._specs[name] = original
                    self.assertEqual(result["error"]["code"], "execution_domain_denied")
                    operation.assert_not_called()
                    self.assertEqual(self.backend.calls, [])
                    self.assertEqual(self.target.read_bytes(), before)

    def test_backend_exception_records_unknown_and_prevents_retry(self):
        def fail(*arguments, **options):
            raise RuntimeError("outcome unavailable")

        self.backend.run_tests = fail
        operation_id = self.proposal()
        self.approve(operation_id)
        self.assertEqual(self.gate.execute(operation_id)["status"], "unknown")
        self.assertEqual(self.gate.approvals.inspect(operation_id)["status"], "unknown")
        with self.assertRaises(PersistenceError):
            self.gate.execute(operation_id)

    def test_test_execution_finishes_receipt_before_patch_can_write(self):
        self.gate = ExecutionGate(AuthorizationContext("user", "run", str(self.root), capabilities=frozenset({"run_tests", "apply_patch"})), self.backend)
        testing = self.proposal()
        self.approve(testing)
        original = self.target.read_bytes()
        patching = self.gate.propose_patch({"changes": [{"path": "tests/test_example.py", "base_sha256": hashlib.sha256(original).hexdigest(), "content": "print('updated fixture')"}]})["operation_id"]
        self.approve(patching)
        entered = threading.Event()
        release = threading.Event()
        patch_started = threading.Event()

        def wait_for_release(snapshot, arguments, **options):
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("fixture timed out")
            return {"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1}

        def apply_patch():
            patch_started.set()
            return self.gate.execute(patching)

        self.backend.run_tests = wait_for_release
        with ThreadPoolExecutor(max_workers=2) as executor:
            test_result = executor.submit(self.gate.execute, testing)
            try:
                self.assertTrue(entered.wait(timeout=5))
                patch_result = executor.submit(apply_patch)
                self.assertTrue(patch_started.wait(timeout=5))
                with self.assertRaises(TimeoutError):
                    patch_result.result(timeout=0.1)
                self.assertEqual(self.target.read_bytes(), original)
            finally:
                release.set()
            self.assertEqual(test_result.result(timeout=5)["status"], "succeeded")
            self.assertEqual(patch_result.result(timeout=5)["status"], "succeeded")
        self.assertEqual([record["action"] for record in self.gate.evidence()], ["run_tests", "apply_patch"])

    def test_model_can_only_propose_and_runner_pauses_with_paired_results(self):
        calls = [
            {"id": "one", "type": "function", "function": {"name": "run_tests", "arguments": json.dumps(self.arguments)}},
            {"id": "two", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"tests/test_example.py"}'}},
        ]
        model = FakeModel([{"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": calls}, "finish_reason": "tool_calls"}]}])
        result = run_task("run tests", model=model, tool_registry=ControlledToolRegistry(self.gate))
        self.assertEqual(result.run_id, self.gate.policy.context.run_id)
        self.assertTrue(all(event["run_id"] == result.run_id for event in result.events))
        self.assertEqual(result.status, "awaiting_approval")
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.tool_calls, 1)
        checked_messages(result.messages)
        self.assertEqual(self.backend.calls, [])
        registry = ControlledToolRegistry(self.gate)
        for forbidden in ("confirm", "approve", "execute", "apply_patch", "run_command"):
            self.assertEqual(registry.execute(forbidden, {})["status"], "denied")

    def test_preview_callback_failure_cannot_grant_permission(self):
        operation_id = self.proposal()
        def fail(preview):
            raise OSError("display failed")
        with self.assertRaises(OSError):
            self.gate.preview(operation_id, emit=fail)
        with self.assertRaises(ApprovalConflict):
            self.gate.confirm(operation_id)
        self.assertEqual(self.backend.calls, [])


if __name__ == "__main__":
    unittest.main()
