from copy import deepcopy
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from app.core.recovery_budget import RecoveryBudget
from app.models.model import ModelError
from scripts.acceptance_host import AcceptanceHost
from tests import test_integration, test_recovery_budget

budget_ledger = test_recovery_budget.budget_ledger


class AcceptanceHostTests(unittest.TestCase):
    setUp = test_recovery_budget.RecoveryBudgetTests.setUp
    write = test_recovery_budget.RecoveryBudgetTests.write
    read = test_recovery_budget.RecoveryBudgetTests.read
    model = test_recovery_budget.RecoveryBudgetTests.model

    def host(self, approve=None):
        directory = self.base / "acceptance"
        directory.mkdir(exist_ok=True)
        return AcceptanceHost(self.root, directory, approve=approve or (lambda preview: True))

    def initial(self):
        ledger = budget_ledger()
        ledger["recovery_policy"]["source_runs"]["initial"] = "independent"
        self.write(ledger)

    def test_original_and_recovery_share_run_cap_without_double_counting(self):
        self.initial()
        model = self.model()
        wrapped = self.host().original_model(model, self.config, source_session_id="initial")
        self.assertEqual(len(self.read()["calls"]), 2)
        wrapped.complete([])
        recovery = RecoveryBudget(self.config, self.root)
        attempt = {"attempt_id": "recovery", "source_session_id": "initial"}
        task = deepcopy(self.task)
        task["role"]["budget"]["max_model_turns"] = 6
        recovery.preview(attempt, task)
        recovery(attempt, task)
        ledger = self.read()
        self.assertEqual(sum(Decimal(item["charged_usd"]) for item in ledger["calls"]), Decimal("1.12"))
        self.assertEqual(ledger["calls"][0], budget_ledger()["calls"][0])
        self.assertEqual(model.complete.call_count, 1)

    def test_old_run_and_denial_leave_ledger_unchanged(self):
        host = self.host()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            host.original_model(self.model(), self.config, source_session_id="source")
        self.assertEqual(self.path.read_bytes(), before)
        self.initial()
        (self.base / "denied").mkdir()
        host = AcceptanceHost(self.root, self.base / "denied", approve=lambda preview: False)
        before = self.path.read_bytes()
        with self.assertRaises(PermissionError):
            host.original_model(self.model(), self.config, source_session_id="initial")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_usage_blocks_response_and_retains_reservation(self):
        self.initial()
        wrapped = self.host().original_model(Mock(complete=Mock(return_value={})), self.config,
                                             source_session_id="initial")
        with self.assertRaises(ModelError):
            wrapped.complete([])
        self.assertTrue(self.read()["halted"])
        self.assertEqual(Decimal(self.read()["calls"][-1]["charged_usd"]), Decimal("0.54"))

    def test_network_error_cannot_implicitly_retry_reserved_attempt(self):
        self.initial()
        model = Mock(complete=Mock(side_effect=ModelError("network failure")))
        wrapped = self.host().original_model(model, self.config, source_session_id="initial")
        with self.assertRaises(ModelError):
            wrapped.complete([])
        with self.assertRaises(ModelError):
            wrapped.complete([])
        self.assertEqual(model.complete.call_count, 1)
        self.assertEqual(self.read()["calls"][-1]["requests"][0]["status"], "failed_cost_unknown")

    def test_duplicate_host_refuses_original_stage_replay(self):
        self.initial()
        host = self.host()
        host.original_model(self.model(), self.config, source_session_id="initial")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.host().original_model(self.model(), self.config, source_session_id="initial")
        self.assertEqual(before, self.path.read_bytes())

    def test_factory_shares_original_meter_and_leaves_recovery_for_its_own_meter(self):
        self.initial()
        conversation = SimpleNamespace(session_id="initial", recovery_attempt=None)
        original, second, recovered = self.model(), self.model(), self.model()
        raw_factory = Mock(side_effect=[original, second, recovered])
        factory = self.host().model_factory(raw_factory, self.config, conversation)
        wrapped = factory()
        other = factory()
        self.assertIsNot(other, wrapped)
        self.assertIsNot(wrapped, original)
        wrapped.complete([])
        other.complete([])
        self.assertEqual(original.complete.call_count, 1)
        self.assertEqual(second.complete.call_count, 1)
        self.assertEqual(len(self.read()["calls"][-1]["requests"]), 2)
        conversation.recovery_attempt = object()
        self.assertIs(factory(), recovered)
        self.assertEqual(raw_factory.call_count, 3)
        self.assertEqual(len(self.read()["calls"]), 2)

    def test_integration_and_rollback_persist_callbacks_and_inspect_without_replay(self):
        host = self.host()
        approved, validated, accepted = Mock(), Mock(), Mock()
        host.approve = approved

        def integrate(workspace, batch, **options):
            self.assertIs(options["validate"], validated)
            self.assertIs(options["accept_evidence"], accepted)
            self.assertIs(options["approve"], approved)
            options["on_state"]({"status": "validating"})
            self.assertEqual(json.loads(host._path("integration").read_text())["status"], "validating")
            options["on_state"]({"status": "completed", "candidate_commit": "candidate"})
            return {"status": "completed"}

        def rollback(workspace, integration, **options):
            self.assertEqual(integration["candidate_commit"], "candidate")
            self.assertIs(options["accept_record"], accepted)
            self.assertIs(options["validate"], validated)
            options["on_state"]({"status": "completed", "rollback_commit": "inverse"})
            return {"status": "completed"}

        with patch("scripts.acceptance_host.integrate_candidate", side_effect=integrate) as integrate_mock:
            host.integrate({}, writer_id="code", target=self.base / "integrated",
                           accept_evidence=accepted, validate=validated)
            with self.assertRaises(ValueError):
                host.integrate({}, writer_id="code", target=self.base / "again",
                               accept_evidence=accepted, validate=validated)
            integrate_mock.assert_called_once()
        with patch("scripts.acceptance_host.rollback_integration", side_effect=rollback) as rollback_mock:
            host.rollback(target=self.base / "inverse", accept_record=accepted, validate=validated)
            with patch("scripts.acceptance_host.inspect_rollback", return_value={"status": "applied"}) as inspect:
                self.assertEqual(host.inspect()["status"], "applied")
                self.assertEqual(inspect.call_args.args[1]["rollback_commit"], "inverse")
            with self.assertRaises(ValueError):
                host.rollback(target=self.base / "again", accept_record=accepted, validate=validated)
            rollback_mock.assert_called_once()

    def test_incomplete_integration_never_dispatches_rollback(self):
        host = self.host()
        host._save("integration", {"status": "preserved"})
        with patch("scripts.acceptance_host.rollback_integration") as rollback:
            with self.assertRaises(ValueError):
                host.rollback(target=self.base / "inverse", accept_record=Mock(), validate=Mock())
            rollback.assert_not_called()


class AcceptanceHostGitTests(unittest.TestCase):
    setUp = test_integration.IntegrationTests.setUp
    git = test_integration.IntegrationTests.git
    task = test_integration.IntegrationTests.task
    writer = test_integration.IntegrationTests.writer
    checkpoint = test_integration.IntegrationTests.checkpoint
    batch = test_integration.IntegrationTests.batch

    def test_real_git_integration_inverse_and_receipt_reconciliation(self):
        directory = self.base / "acceptance"
        directory.mkdir()
        approvals = []
        host = AcceptanceHost(self.root, directory,
                              approve=lambda preview: approvals.append(preview["action"]) or True)
        batch = self.batch()
        candidate = batch["tasks"]["one"]["candidate_commit"]
        accepted = []

        def evidence(task, record):
            accepted.append(task.task_id)
            return record == batch["tasks"][task.task_id]

        def validate_integrated(target, commit):
            return (commit == candidate and self.git("rev-parse", "HEAD", cwd=target).strip() == commit
                    and (target / "app/sample.py").read_bytes() == b"value = 2\n")

        integrated = host.integrate(batch, writer_id="one", target=self.base / "integrated",
                                    accept_evidence=evidence, validate=validate_integrated)
        self.assertEqual(integrated["status"], "completed")
        self.assertEqual(set(accepted), set(batch["tasks"]))

        def validate_inverse(target, commit):
            return (self.git("rev-parse", "HEAD", cwd=target).strip() == commit
                    and not self.git("diff", "--name-only", self.commit, commit).strip())

        rolled = host.rollback(target=self.base / "inverse", accept_record=lambda value: value == integrated,
                               validate=validate_inverse)
        self.assertEqual(rolled["status"], "completed")
        before = list(approvals)
        self.assertEqual(host.inspect()["status"], "applied")
        self.assertEqual(approvals, before)
        self.assertIn("integrate_candidate", approvals)
        self.assertIn("apply_rollback", approvals)
