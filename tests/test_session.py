import json
from pathlib import Path
import tempfile
import unittest

from app.harness.session import SessionBudgetError, SessionError, SessionRecord


class SessionTests(unittest.TestCase):
    def test_snapshot_is_json_serializable_and_redacts_sensitive_text(self):
        with tempfile.TemporaryDirectory() as directory:
            session = SessionRecord(directory, "修复 API_KEY=secret-value 的问题", budget={"events": 4, "messages": 2, "output_chars": 100})
            session.append_message("user", "TOKEN=secret-value 请读取文件")
            session.append_event("run_started", output="password=hidden", path="src/main.py")
            snapshot = session.snapshot()
            json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
            serialized = json.dumps(snapshot, ensure_ascii=False)
            self.assertNotIn("secret-value", serialized)
            self.assertEqual(snapshot["workspace"], str(Path(directory).resolve()))
            self.assertEqual(snapshot["status"], "created")

    def test_budget_and_cancellation_are_observable(self):
        with tempfile.TemporaryDirectory() as directory:
            session = SessionRecord(directory, "task", budget={"events": 1, "messages": 1, "output_chars": 20})
            session.append_event("run_started")
            with self.assertRaises(SessionBudgetError):
                session.append_event("tool_started")
            self.assertEqual(session.status, "budget_exhausted")
            cancelled = session.cancel("user requested")
            self.assertEqual(session.status, "cancelled")
            self.assertEqual(cancelled["type"], "session_cancelled")

    def test_invalid_workspace_and_budget_are_rejected(self):
        with self.assertRaises(SessionError):
            SessionRecord("C:\\does-not-exist", "task")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SessionError):
                SessionRecord(directory, "task", budget={"events": 0})


if __name__ == "__main__":
    unittest.main()

