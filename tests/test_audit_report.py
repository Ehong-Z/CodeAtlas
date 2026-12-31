import unittest

from app.agent.audit_report import build_execution_report


class AuditReportTests(unittest.TestCase):
    def test_report_groups_events_without_inventing_results(self):
        report = build_execution_report([
            {"type": "approval_required", "data": {"status": "awaiting_approval"}},
            {"type": "process_finished", "data": {"status": "succeeded"}},
            {"type": "operation_finished", "data": {"status": "unknown"}},
        ])
        self.assertEqual(report["events"], 3)
        self.assertEqual(report["status_counts"]["unknown"], 1)
        self.assertTrue(report["audit_events_preserved"])

    def test_invalid_event_container_is_rejected(self):
        with self.assertRaises(ValueError):
            build_execution_report(None)


if __name__ == "__main__":
    unittest.main()
