import hashlib
import unittest

from app.core.recovery_budget import _digest
from scripts.run_assessment_retry import reserve_approved_retry
from tests.test_recovery_budget import RecoveryBudgetTests


class RetryReservationTests(unittest.TestCase):
    setUp = RecoveryBudgetTests.setUp
    write = RecoveryBudgetTests.write
    read = RecoveryBudgetTests.read
    authority = RecoveryBudgetTests.authority

    def test_exact_approval_retains_history_and_prevents_replay(self):
        authority = self.authority()
        proposal = {"attempt": self.attempt, "task": self.task,
            "ledger_sha256": hashlib.sha256(self.path.read_bytes()).hexdigest(),
            "budget_preview": authority.preview(self.attempt, self.task)}
        decision = {"source": "human_chat", "approved": True, "proposal_sha256": _digest(proposal)}
        original = self.read()
        before = self.path.read_bytes()
        with self.assertRaises(PermissionError):
            reserve_approved_retry(authority, proposal, {**decision, "approved": False})
        self.assertEqual(before, self.path.read_bytes())
        reserve_approved_retry(authority, proposal, decision)
        self.assertEqual(self.read()["calls"][:-1], original["calls"])
        self.assertEqual(self.read()["calls"][-1]["reserve_usd"], "0.06")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            reserve_approved_retry(authority, proposal, decision)
        self.assertEqual(before, self.path.read_bytes())
