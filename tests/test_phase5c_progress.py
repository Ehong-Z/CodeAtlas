import io
import unittest

from app.cli.progress import ProgressRenderer, format_event


class ProgressRendererTests(unittest.TestCase):
    def test_non_tty_is_silent(self):
        stream = io.StringIO()
        renderer = ProgressRenderer(stream=stream, is_tty=False)

        rendered = renderer.render({"event_type": "result", "status": "ok"})

        self.assertEqual(rendered, "")
        self.assertEqual(stream.getvalue(), "")

    def test_approval_preview_shows_operation_and_paths(self):
        stream = io.StringIO()
        renderer = ProgressRenderer(stream=stream, is_tty=True)

        rendered = renderer.render(
            {
                "event_type": "approval_preview",
                "status": "preview",
                "operation": {"operation_id": "op-123", "kind": "apply_patch"},
                "workspace": "C:/work/project",
                "config": "C:/Users/user/.config/codeatlas/config.toml",
                "state": "C:/Users/user/.local/state/codeatlas/db",
                "diff_summary": {"files": 1, "added": 2, "removed": 1},
            }
        )

        self.assertIn("approval_preview", rendered)
        self.assertIn("op-123", rendered)
        self.assertIn("C:/work/project", rendered)
        self.assertIn("config=C:/Users/user/.config/codeatlas/config.toml", rendered)
        self.assertIn("state=C:/Users/user/.local/state/codeatlas/db", rendered)
        self.assertIn("files=1", rendered)
        self.assertEqual(stream.getvalue(), rendered + "\n")

    def test_result_shows_error_and_diff(self):
        rendered = format_event(
            {
                "event_type": "result",
                "outcome": "failed",
                "status": "error",
                "error": {"code": "docker_unavailable", "message": "Docker unavailable"},
                "diff": {"files": 2, "added_lines": 4, "removed_lines": 3},
            }
        )

        self.assertIn("result", rendered)
        self.assertIn("failed", rendered)
        self.assertIn("docker_unavailable", rendered)
        self.assertIn("Docker unavailable", rendered)
        self.assertIn("files=2", rendered)
        self.assertIn("added_lines=4", rendered)

    def test_terminal_result_shows_completion_context_and_next_step(self):
        rendered = format_event(
            {
                "event_type": "result",
                "outcome": "unknown",
                "status": "unknown",
                "cli_exit_code": 1,
                "is_complete": False,
                "changed_files": ["module.py"],
                "unverified": ["operation_outcome_unknown", "tests_not_executed"],
                "requires_reconciliation": True,
                "session_id": "session-1",
            }
        )

        self.assertIn("exit=1", rendered)
        self.assertIn("complete=false", rendered)
        self.assertIn("changed_files=1", rendered)
        self.assertIn("unverified=operation_outcome_unknown,tests_not_executed", rendered)
        self.assertIn("session=session-1", rendered)
        self.assertIn("next=reconcile", rendered)

    def test_unified_diff_keeps_lines_and_reports_statistics(self):
        rendered = format_event(
            {
                "event_type": "approval_preview",
                "operation": {"operation_id": "patch-1", "action": "apply_patch"},
                "diff": "--- a/module.py\n+++ b/module.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n",
            }
        )

        self.assertIn("files=1 added=1 removed=1", rendered)
        self.assertIn("\n-value = 1\n+value = 2", rendered)

    def test_unknown_events_do_not_render(self):
        stream = io.StringIO()
        renderer = ProgressRenderer(stream=stream, is_tty=True)

        self.assertEqual(renderer.render({"event_type": "unknown"}), "")
        self.assertEqual(stream.getvalue(), "")

    def test_control_characters_are_escaped(self):
        rendered = format_event(
            {
                "event_type": "result",
                "status": "denied\rreplace",
                "error": {"code": "unsafe", "message": "\x1b[2J\x07\x00"},
                "diff": "+\x1b[31mred\rline\n",
            }
        )

        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\r", rendered)
        self.assertNotIn("\x07", rendered)
        self.assertNotIn("\x00", rendered)
        self.assertIn("\\x1b", rendered)
        self.assertIn("\\r", rendered)

    def test_large_diff_is_bounded_and_marked_truncated(self):
        rendered = format_event(
            {
                "event_type": "approval_preview",
                "diff": "--- a/module.py\n+++ b/module.py\n" + "+" + "x" * 50000 + "\n" + "+more\n" * 100,
            }
        )

        self.assertLessEqual(len(rendered), 6000)
        self.assertIn("truncated", rendered)

    def test_stderr_failure_disables_renderer_without_raising(self):
        class BrokenStream(io.StringIO):
            def write(self, value):
                raise OSError("stderr closed")

        renderer = ProgressRenderer(stream=BrokenStream(), is_tty=True)

        self.assertEqual(renderer.render({"event_type": "result", "status": "ok"}), "")
        self.assertFalse(renderer.is_tty)
        self.assertEqual(renderer.render({"event_type": "result", "status": "ok"}), "")

    def test_chat_tool_event_shows_safe_summary(self):
        rendered = format_event(
            {
                "event_type": "chat_event",
                "type": "tool_finished",
                "tool_name": "read_file",
                "call_id": "call-1",
                "argument_keys": ["path"],
                "result_chars": 42,
                "elapsed_ms": 1.25,
            }
        )
        self.assertIn("event=tool_finished", rendered)
        self.assertIn("tool=read_file", rendered)
        self.assertIn("call=call-1", rendered)
        self.assertIn("args=path", rendered)
        self.assertIn("result_chars=42", rendered)
        self.assertIn("elapsed_ms=1.25", rendered)
        self.assertNotIn("fixture", rendered)


if __name__ == "__main__":
    unittest.main()
