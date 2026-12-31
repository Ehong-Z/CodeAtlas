from copy import deepcopy
import hashlib
import unittest

from app.core.recovery_budget import _digest
from scripts.handoff_budget import bind_unused_hold
from tests.test_recovery_budget import RecoveryBudgetTests


class HandoffBudgetTests(unittest.TestCase):
    setUp = RecoveryBudgetTests.setUp
    write = RecoveryBudgetTests.write
    read = RecoveryBudgetTests.read
    authority = RecoveryBudgetTests.authority
    reserve = RecoveryBudgetTests.reserve

    def test_transfer_invalidates_old_task_preserves_amount_and_refuses_replay(self):
        authority, _ = self.reserve()
        proposal = {"session_id": "assessment", "plan_version": 1, "plan_digest": "a" * 64,
            "candidate_commit": "b" * 40, "reservation_attempt_id": self.attempt["attempt_id"],
            "ledger_sha256": hashlib.sha256(self.path.read_bytes()).hexdigest(),
            "reserve_usd": "0.06", "run_id": "original", "max_requests": 2}
        decision = {"source": "human_chat", "approved": True, "proposal_sha256": _digest(proposal)}
        task = deepcopy(self.task)
        task["assessment"] = {key: proposal[key] for key in
            ("session_id", "plan_version", "plan_digest", "candidate_commit")}
        before = self.path.read_bytes()
        with self.assertRaises(PermissionError):
            bind_unused_hold(authority, proposal, {}, self.attempt, self.task, task)
        self.assertEqual(before, self.path.read_bytes())
        bind_unused_hold(authority, proposal, decision, self.attempt, self.task, task)
        ledger = self.read()
        self.assertEqual(ledger["calls"][-1]["charged_usd"], "0.06")
        authority._entry(ledger, self.attempt, task)
        with self.assertRaises(ValueError):
            authority._entry(ledger, self.attempt, self.task)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            bind_unused_hold(authority, proposal, decision, self.attempt, self.task, task)
        self.assertEqual(before, self.path.read_bytes())
