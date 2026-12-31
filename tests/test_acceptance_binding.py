from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app.core.config import CodeAtlasConfig
from app.agent.chat import create_chat_gate
from app.agent.conversation import ConversationError
from app.agent.tasks import TaskSpec
from app.execution.docker import DockerBackend
from scripts.acceptance_binding import BoundAcceptance, IMAGE
from scripts.prepare_acceptance import prepare, request_digest, request_document


class AcceptanceBindingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.request = request_document(self.base / "run", self.base / "worktrees")
        self.decision = {"source": "human_chat", "decision": "approve",
                         "request_sha256": request_digest(self.request)}
        self.config = CodeAtlasConfig(model_name="fixture", model_endpoint="http://localhost:9000",
            max_model_turns=24, max_tool_calls=32, max_output_chars=32000,
            recovery_budget_file=str(self.base / "ledger.json"))
        self.backend = DockerBackend(IMAGE)
        self.raw = Mock(side_effect=AssertionError("Preparation must not build or call a model"))

    def prepared(self):
        binding = prepare(self.request, self.decision, config=self.config, backend=self.backend, raw_factory=self.raw)
        bound = BoundAcceptance(Path(self.request["directory"]) / "main",
            Path(self.request["directory"]) / "host", config=self.config, backend=self.backend,
            raw_factory=self.raw, approve=lambda preview: True, session_id=binding["session_id"])
        self.addCleanup(bound.close)
        return binding, bound

    def test_prepare_binds_roles_and_version_without_execution(self):
        with patch.object(DockerBackend, "run_tests", side_effect=AssertionError("No Docker during prepare")):
            binding, bound = self.prepared()
        self.assertEqual(binding["status"], "awaiting_plan_approval")
        self.assertEqual(bound.conversation.plan.phase, "awaiting_approval")
        self.assertEqual(len(binding["tasks"]), 3)
        for task in binding["tasks"]:
            self.assertEqual(task["baseline_commit"], binding["baseline_commit"])
            self.assertEqual(task["plan_digest"], binding["digest"])
        self.assertEqual(binding["tasks"][0]["write_paths"], ["app/calculator.py"])
        self.assertEqual(binding["tasks"][1]["candidate_from"], "code")
        self.raw.assert_not_called()
        self.assertFalse(Path(self.config.recovery_budget_file).exists())
        with self.assertRaises(ValueError):
            bound.prepare({}, model_name=self.config.model_name)
        with self.assertRaises(ValueError):
            prepare(self.request, self.decision, config=self.config, backend=self.backend, raw_factory=self.raw)

    def test_approval_digest_and_fixture_drift_block_before_creation(self):
        bad = deepcopy(self.request)
        bad["files"]["app/calculator.py"] = "0" * 64
        for request, decision in ((self.request, {**self.decision, "decision": "deny"}), (bad, self.decision)):
            with self.assertRaises(PermissionError):
                prepare(request, decision, config=self.config, backend=self.backend, raw_factory=self.raw)
        self.assertFalse(Path(self.request["directory"]).exists())

    def test_validation_uses_gate_persists_receipt_and_denial_never_executes(self):
        binding, bound = self.prepared()
        target = Path(binding["tasks"][1]["workspace"])
        result = {"status": "succeeded", "tests_run": 4, "exit_code": 0, "cleanup_confirmed": True,
                  "output": "Ran 4 tests\nOK\n"}
        with patch.object(DockerBackend, "run_tests", return_value=result) as execute:
            self.assertTrue(bound.validate_candidate(target, binding["baseline_commit"]))
            execute.assert_called_once()
        receipt = json.loads(bound.host._path("integration-test").read_text())
        self.assertEqual(receipt["candidate_commit"], binding["baseline_commit"])
        self.assertEqual(receipt["result"]["tests_run"], 4)
        with patch.object(DockerBackend, "run_tests") as execute, self.assertRaises(ValueError):
            bound.validate_candidate(target, binding["baseline_commit"])
        execute.assert_not_called()

    def test_denied_validation_never_executes(self):
        binding, bound = self.prepared()
        target = Path(binding["tasks"][1]["workspace"])
        bound.commands.approve = lambda preview: False
        with patch.object(DockerBackend, "run_tests") as execute:
            self.assertFalse(bound.validate_candidate(target, binding["baseline_commit"]))
            execute.assert_not_called()

    def test_test_evidence_requires_linked_persistent_matching_receipt(self):
        binding, bound = self.prepared()
        task = TaskSpec.restore(binding["tasks"][1])
        record = {"status": "completed", "task": task.export()}
        persisted = {"task_batch": {"tasks": {task.task_id: record}}}
        with patch.object(bound.store, "conversation_state", return_value=persisted):
            with self.assertRaises(ConversationError):
                bound.accept_evidence(task, record)
        with bound.conversation.task_operation_store(task.workspace) as store:
            gate = create_chat_gate(task.workspace, bound.backend, actor="user", run_id="test", store=store)
            try:
                bound.conversation.link_task_operation_session(store, gate.approvals.session_id)
                operation = gate.propose_tests({"paths": ["app/calculator.py", "tests"],
                    "start_directory": "tests", "pattern": "test_calculator.py"})
                gate.preview(operation["operation_id"], emit=lambda preview: None)
                gate.confirm(operation["operation_id"])
                with patch.object(DockerBackend, "run_tests", return_value={"status": "succeeded",
                    "tests_run": 4, "exit_code": 0, "cleanup_confirmed": True, "output": "Ran 4 tests\nOK\n"}):
                    gate.execute(operation["operation_id"])
            finally:
                gate.close()
        with patch.object(bound.store, "conversation_state", return_value=persisted):
            self.assertTrue(bound.accept_evidence(task, record))
            self.assertFalse(bound.accept_evidence(task, {**record, "answer": "forged"}))

    def test_changed_tests_block_before_container_and_unknown_cleanup_is_rejected(self):
        binding, bound = self.prepared()
        target = Path(binding["tasks"][1]["workspace"])
        test = target / "tests/test_calculator.py"
        test.write_bytes(test.read_bytes() + b"\n")
        with patch.object(DockerBackend, "run_tests") as execute, self.assertRaises(ValueError):
            bound.validate_candidate(target, binding["baseline_commit"])
        execute.assert_not_called()
        self.assertFalse(bound._valid_result({"status": "succeeded", "tests_run": 4,
                                              "exit_code": 0, "cleanup_confirmed": False}, rollback=False))

    def test_rollback_expected_failures_are_not_functional_success(self):
        result = {"status": "failed", "exit_code": 1, "tests_run": 4, "cleanup_confirmed": True,
                  "error": {"code": "test_failed"}, "output": "Ran 4 tests\nFAILED (failures=3)\n"}
        self.assertTrue(BoundAcceptance._valid_result(result, rollback=True))
        self.assertFalse(BoundAcceptance._valid_result(result, rollback=False))
        self.assertFalse(BoundAcceptance._valid_result({**result, "output": "FAILED (failures=3, errors=1)"}, rollback=True))

    def test_backend_identity_cannot_be_downgraded(self):
        with self.assertRaises(ValueError):
            BoundAcceptance(self.base, self.base, config=self.config,
                backend=replace(self.backend, timeout_seconds=60), raw_factory=self.raw, approve=Mock())
