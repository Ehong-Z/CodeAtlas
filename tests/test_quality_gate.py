import unittest
from unittest.mock import patch

from scripts import quality_gate


class QualityGateTests(unittest.TestCase):
    def test_empty_suite_and_unexpected_skip_fail_gate(self):
        for skipped in ([], [(self, "unexpected skip")]):
            result = unittest.TestResult()
            result.testsRun = int(bool(skipped))
            result.skipped = skipped
            with patch.object(quality_gate.unittest.defaultTestLoader, "discover", return_value=unittest.TestSuite()), patch.object(quality_gate.unittest.TextTestRunner, "run", return_value=result):
                self.assertFalse(quality_gate.run_tests()["passed"])

    def test_only_known_docker_skip_is_allowed(self):
        result = unittest.TestResult()
        result.testsRun = 1
        test = unittest.FunctionTestCase(lambda: None)
        test.id = lambda: "tests." + sorted(quality_gate.EXPECTED_DOCKER_TESTS)[0]
        result.skipped = [(test, quality_gate.EXPECTED_DOCKER_SKIP_REASON)]
        with patch.object(quality_gate.unittest.defaultTestLoader, "discover", return_value=unittest.TestSuite()), patch.object(quality_gate.unittest.TextTestRunner, "run", return_value=result):
            self.assertTrue(quality_gate.run_tests()["passed"])
