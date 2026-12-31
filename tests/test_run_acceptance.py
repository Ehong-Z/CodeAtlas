from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.acceptance_host import OriginalRunBudget
from scripts.run_acceptance import reserve, wait_for_approval
from tests.test_recovery_budget import RecoveryBudgetTests, budget_ledger


class ReservationInstallationTests(unittest.TestCase):
    setUp = RecoveryBudgetTests.setUp
    write = RecoveryBudgetTests.write
    read = RecoveryBudgetTests.read

    def proposal(self):
        ledger = budget_ledger()
        policy = ledger.pop("recovery_policy")
        policy["source_runs"] = {"source": "independent"}
        self.write(ledger)
        proposed = deepcopy(ledger)
        proposed["recovery_policy"] = policy
        authority = OriginalRunBudget(self.config, self.root)
        authority._validate(proposed)
        entry = authority._reservation(proposed, self.attempt, self.task)
        proposal = {"ledger": str(self.path), "ledger_sha256": hashlib.sha256(self.path.read_bytes()).hexdigest(),
                    "policy": policy, "attempt": self.attempt, "task": self.task, "reservation": entry}
        decision = {"source": "human_chat", "approved": True, "proposal_sha256": hashlib.sha256(
            json.dumps(proposal, sort_keys=True, ensure_ascii=True).encode()).hexdigest()}
        return proposal, decision

    def test_atomic_install_preserves_history_and_refuses_replay(self):
        proposal, decision = self.proposal()
        old = self.read()
        reserve(self.config, proposal, decision)
        installed = self.read()
        self.assertEqual(installed["calls"][:-1], old["calls"])
        self.assertEqual(installed["calls"][-1], proposal["reservation"])
        for key in old.keys() - {"calls"}:
            self.assertEqual(installed[key], old[key])
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            reserve(self.config, proposal, decision)
        self.assertEqual(self.path.read_bytes(), before)

    def test_denial_and_ledger_drift_do_not_write(self):
        proposal, decision = self.proposal()
        before = self.path.read_bytes()
        with self.assertRaises(PermissionError):
            reserve(self.config, proposal, {**decision, "approved": False})
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_bytes(before + b"\n")
        with self.assertRaises(ValueError):
            reserve(self.config, proposal, decision)
        self.assertEqual(self.path.read_bytes(), before + b"\n")


class ApprovalOrderTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'operation.decision.json'
        self.request = self.path.with_suffix('.request.json')

    def reply(self, **changes):
        request = json.loads(self.request.read_text(encoding='utf-8'))
        decision = dict(operation_id='operation', challenge=request['challenge'],
                        source='human_chat', decision='approve', user_reply='批准此次操作')
        decision.update(changes)
        self.path.write_text(json.dumps(decision), encoding='utf-8')

    def test_preexisting_decision_is_rejected_without_creating_request(self):
        self.path.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Pre-existing'):
            wait_for_approval(self.path, 'operation')
        self.assertFalse(self.request.exists())

    def test_matching_reply_after_request_is_accepted(self):
        with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _: self.reply()):
            self.assertTrue(wait_for_approval(self.path, 'operation'))

    def test_denial_after_request_is_not_approval(self):
        with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _: self.reply(decision='deny')):
            self.assertFalse(wait_for_approval(self.path, 'operation'))

    def test_windows_sharing_violation_waits_for_writer_to_close(self):
        original_read = Path.read_text
        attempts = []

        def read(path, *args, **kwargs):
            if path == self.path and not attempts:
                attempts.append(path)
                error = PermissionError('Writer still holds the decision file')
                error.winerror = 32
                raise error
            return original_read(path, *args, **kwargs)

        with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _: self.reply()):
            with patch.object(Path, 'read_text', read):
                self.assertTrue(wait_for_approval(self.path, 'operation'))
        self.assertEqual(attempts, [self.path])

    def test_permission_denial_is_not_retried(self):
        original_read = Path.read_text

        def read(path, *args, **kwargs):
            if path == self.path:
                raise PermissionError('Access denied')
            return original_read(path, *args, **kwargs)

        with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _: self.reply()):
            with patch.object(Path, 'read_text', read):
                with self.assertRaises(PermissionError):
                    wait_for_approval(self.path, 'operation')

    def test_wrong_operation_challenge_source_and_missing_reply_are_rejected(self):
        for changes in ({'operation_id': 'other'}, {'challenge': 'old'},
                        {'source': 'model'}, {'user_reply': ''}, {'user_reply': None}):
            with self.subTest(changes=changes):
                self.path.unlink(missing_ok=True)
                self.request.unlink(missing_ok=True)
                with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _, changes=changes: self.reply(**changes)):
                    with self.assertRaisesRegex(ValueError, 'Invalid human'):
                        wait_for_approval(self.path, 'operation')

    def test_timeout_does_not_accept_a_late_reply(self):
        with patch('scripts.run_acceptance.time.monotonic', side_effect=[0, 0, 281]):
            with patch('scripts.run_acceptance.time.sleep', side_effect=lambda _: self.reply()):
                self.assertFalse(wait_for_approval(self.path, 'operation'))
        self.assertTrue(self.path.exists())

    def test_request_cannot_be_reused_after_timeout(self):
        with patch('scripts.run_acceptance.time.monotonic', side_effect=[0, 281]):
            self.assertFalse(wait_for_approval(self.path, 'operation'))
        with self.assertRaises(FileExistsError):
            wait_for_approval(self.path, 'operation')

    def test_invalid_deadlines_do_not_create_request(self):
        for timeout in (0, -1, 301, True, float('nan'), float('inf')):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                wait_for_approval(self.path, 'operation', timeout=timeout)
        self.assertFalse(self.request.exists())
