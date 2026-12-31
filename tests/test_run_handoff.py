import unittest
from unittest.mock import Mock

from app.models.model import ModelError
from scripts.run_handoff import assessment_model_factory
from tests.test_recovery_budget import RecoveryBudgetTests


class AssessmentModelTests(unittest.TestCase):
    setUp = RecoveryBudgetTests.setUp
    write = RecoveryBudgetTests.write
    read = RecoveryBudgetTests.read
    authority = RecoveryBudgetTests.authority
    reserve = RecoveryBudgetTests.reserve

    def test_distinct_models_share_meter_and_stop_after_unknown_cost(self):
        authority, _ = self.reserve()
        first = Mock(complete=Mock(side_effect=ModelError("timeout", code="timeout")))
        second = Mock()
        raw_factory = Mock(side_effect=[first, second])
        factory = assessment_model_factory(authority, raw_factory, self.attempt, self.task)
        review, test = factory(), factory()
        self.assertIsNot(review, test)
        with self.assertRaises(ModelError):
            review.complete([])
        with self.assertRaises(ModelError):
            test.complete([])
        first.complete.assert_called_once()
        second.complete.assert_not_called()
        self.assertEqual(len(self.read()["calls"][-1]["requests"]), 1)
        self.assertEqual(self.read()["calls"][-1]["requests"][0]["status"], "failed_cost_unknown")
