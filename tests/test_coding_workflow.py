import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from app.execution.backend import ExecutionBackend, UnavailableBackend
from app.execution.gate import ExecutionGate
from app.agent.runner import run_task
from app.agent.spec import AgentSpec
from app.policy.authorization import AuthorizationContext
from app.models.messages import checked_messages
from tests.fake_model import FakeModel
from app.tools.controlled import ControlledToolRegistry


class FixtureBackend(ExecutionBackend):
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def identity(self):
        return {"name": "test-double", "isolation": "fixture-only"}

    def check(self):
        return {"status": "ready", "cleanup_confirmed": True}

    def run_tests(self, snapshot, arguments, **options):
        self.calls += 1
        exit_code = self.outcomes.pop(0)
        return {"status": "succeeded" if exit_code == 0 else "failed", "exit_code": exit_code, "cleanup_confirmed": True, "tests_run": 1, "output": "test fixture result"}


def response(name=None, arguments=None, identifier="call"):
    message = {"role": "assistant", "content": "finished" if name is None else None}
    if name is not None:
        message["tool_calls"] = [{"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]
    return {"choices": [{"message": message, "finish_reason": "stop" if name is None else "tool_calls"}]}


class CodingWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "tests").mkdir()
        self.target = self.root / "module.py"
        self.target.write_bytes(b"value = 1\n")

    def registry(self, backend):
        gate = ExecutionGate(AuthorizationContext("user", "workflow-run", str(self.root), capabilities=frozenset({"apply_patch", "run_tests"})), backend)
        self.addCleanup(gate.close)
        return ControlledToolRegistry(gate)

    def patch(self, before, after, identifier):
        return response("propose_patch", {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(before.encode()).hexdigest(), "content": after}]}, identifier)

    def _testing_response(self, identifier):
        return response("run_tests", {"paths": ["module.py", "tests"]}, identifier)

    def test_trusted_approval_continues_and_completion_uses_test_evidence(self):
        backend = FixtureBackend([0])
        registry = self.registry(backend)
        previews = []
        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch"), self._testing_response("test"), response()])
        result = run_task("change value", model=model, tool_registry=registry, approval_handler=lambda preview: previews.append(preview) or True)
        self.assertTrue(result.is_complete)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.events[-1]["status"], "completed")
        self.assertEqual(result.model_calls, 3)
        self.assertEqual(len(previews), 2)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(result.completion_report["changed_files"], ["module.py"])
        checked_messages(result.messages)

    def test_failed_test_allows_one_new_approved_repair(self):
        backend = FixtureBackend([1, 0])
        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch"), self._testing_response("first-test"), self.patch("value = 2\n", "value = 3\n", "repair"), self._testing_response("second-test"), response()])
        result = run_task("repair fixture", model=model, tool_registry=self.registry(backend), approval_handler=lambda preview: True)
        self.assertTrue(result.is_complete)
        self.assertEqual(result.repair_attempts, 1)
        self.assertEqual(backend.calls, 2)

    def test_repair_budget_stops_before_extra_patch_is_proposed(self):
        backend = FixtureBackend([1])
        registry = self.registry(backend)
        model = FakeModel([self._testing_response("first-test"), self.patch("value = 1\n", "value = 2\n", "repair")])
        result = run_task("repair fixture", model=model, tool_registry=registry, spec=AgentSpec(max_repair_attempts=0), approval_handler=lambda preview: True)
        self.assertEqual(result.status, "repair_exhausted")
        self.assertFalse(result.is_complete)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        self.assertEqual(len(registry.gate.evidence()), 1)

    def test_consecutive_repair_patches_each_consume_budget(self):
        backend = FixtureBackend([1])
        registry = self.registry(backend)
        model = FakeModel([self._testing_response("failed-test"), self.patch("value = 1\n", "value = 2\n", "first-repair"), self.patch("value = 2\n", "value = 3\n", "extra-repair")])
        result = run_task("repair fixture", model=model, tool_registry=registry, spec=AgentSpec(max_repair_attempts=1), approval_handler=lambda preview: True)
        self.assertEqual(result.status, "repair_exhausted")
        self.assertFalse(result.is_complete)
        self.assertEqual(result.repair_attempts, 1)
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertEqual(len(registry.gate.evidence()), 2)

    def test_zero_test_run_cannot_reset_exhausted_repair_budget(self):
        class ZeroTestBackend(FixtureBackend):
            def run_tests(self, snapshot, arguments, **options):
                result = super().run_tests(snapshot, arguments, **options)
                if self.calls == 2:
                    result["tests_run"] = 0
                return result

        backend = ZeroTestBackend([1, 0])
        registry = self.registry(backend)
        model = FakeModel([self._testing_response("failed-test"), self.patch("value = 1\n", "value = 2\n", "first-repair"), self._testing_response("empty-test"), self.patch("value = 2\n", "value = 3\n", "extra-repair")])
        result = run_task("repair fixture", model=model, tool_registry=registry, spec=AgentSpec(max_repair_attempts=1), approval_handler=lambda preview: True)
        self.assertEqual(result.status, "repair_exhausted")
        self.assertEqual(result.repair_attempts, 1)
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")

    def test_denial_stops_without_reasking_or_writing(self):
        registry = self.registry(FixtureBackend([]))
        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch")])
        result = run_task("change value", model=model, tool_registry=registry, approval_handler=lambda preview: False)
        self.assertEqual(result.status, "denied")
        self.assertFalse(result.is_complete)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_unavailable_backend_stops_and_never_requests_repair(self):
        model = FakeModel([self._testing_response("test")])
        result = run_task("test fixture", model=model, tool_registry=self.registry(UnavailableBackend()), approval_handler=lambda preview: True)
        self.assertEqual(result.status, "unavailable")
        self.assertFalse(result.is_complete)
        self.assertEqual(result.repair_attempts, 0)

    def test_stop_without_actual_test_is_incomplete(self):
        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch"), response()])
        result = run_task("change value", model=model, tool_registry=self.registry(FixtureBackend([])), approval_handler=lambda preview: True)
        self.assertFalse(result.is_complete)
        self.assertTrue(result.completion_report["unverified"])

    def test_noninteractive_handler_leaves_proposal_pending(self):
        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch")])
        result = run_task("change value", model=model, tool_registry=self.registry(FixtureBackend([])), approval_handler=lambda preview: None)
        self.assertEqual(result.status, "awaiting_approval")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_handler_failure_never_executes(self):
        def fail(preview):
            raise OSError("display failed")

        model = FakeModel([self.patch("value = 1\n", "value = 2\n", "patch")])
        result = run_task("change value", model=model, tool_registry=self.registry(FixtureBackend([])), approval_handler=fail)
        self.assertFalse(result.is_complete)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")


if __name__ == "__main__":
    unittest.main()
