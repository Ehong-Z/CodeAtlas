import unittest

from app.agent.execution_rules import RepairState, controlled_stop


class ExecutionRulesTests(unittest.TestCase):
    def test_reported_test_failure_allows_repair_only_with_execution_evidence(self):
        result = {"status": "failed", "exit_code": 1, "cleanup_confirmed": True,
                  "tests_run": 1, "error": {"code": "test_failed"}}
        state = RepairState()
        self.assertFalse(state.observe("run_tests", result))
        self.assertTrue(state.pending)
        for changed in ({"cleanup_confirmed": False}, {"tests_run": 0},
                        {"tests_run": True}, {"exit_code": 0},
                        {"error": {"code": "timeout"}}):
            with self.subTest(changed=changed):
                state = RepairState()
                self.assertTrue(state.observe("run_tests", {**result, **changed}))
                self.assertFalse(state.pending)

    def test_repair_budget_counts_every_successful_patch_until_valid_tests(self):
        state = RepairState()
        state.observe("run_tests", {"status": "failed", "exit_code": 1, "cleanup_confirmed": True})
        state.observe("propose_patch", {"status": "succeeded"})
        self.assertTrue(state.exhausted("propose_patch", 1))
        for count in (0, True, None):
            state.observe("run_tests", {"status": "succeeded", "exit_code": 0,
                                        "cleanup_confirmed": True, "tests_run": count})
            self.assertTrue(state.pending)
        state.observe("run_tests", {"status": "succeeded", "exit_code": 0,
                                    "cleanup_confirmed": True, "tests_run": 1})
        self.assertFalse(state.pending)
        self.assertFalse(state.exhausted("propose_patch", 1))
        self.assertEqual(state.attempts, 1)

    def test_untrusted_test_failure_stops_without_entering_repair(self):
        for result in ({"status": "failed", "exit_code": 1, "cleanup_confirmed": False},
                       {"status": "failed", "exit_code": True, "cleanup_confirmed": True},
                       {"status": "failed", "exit_code": 1, "cleanup_confirmed": True,
                        "error": {"code": "unknown"}}):
            with self.subTest(result=result):
                state = RepairState()
                self.assertTrue(state.observe("run_tests", result))
                self.assertFalse(state.pending)

    def test_preserves_entrypoint_stop_mappings(self):
        for status, batch, chat in (("unavailable", "unavailable", "backend_unavailable"),
                                    ("error", "error", "failed"),
                                    ("awaiting_approval", None, "awaiting_approval"),
                                    ("timeout", "timeout", None),
                                    ("unknown", "unknown", "unknown")):
            result = {"status": status, "error": {"code": "sentinel"}}
            self.assertEqual(controlled_stop(result, chat=False), (batch, "sentinel" if batch else None))
            self.assertEqual(controlled_stop(result, chat=True), (chat, "sentinel" if chat else None))
