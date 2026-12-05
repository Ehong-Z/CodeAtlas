import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from app.cli.codeatlas import main
from app.core.config import load_cli_settings
from app.agent.persistence import PersistenceError


class TerminalBuffer(io.StringIO):
    def isatty(self):
        return True


class TuiCliTests(unittest.TestCase):
    def test_store_close_failure_keeps_recovery_ids_in_stderr(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workspace=root/"workspace"
            workspace.mkdir()
            stdout,stderr,stdin=TerminalBuffer(),TerminalBuffer(),TerminalBuffer()
            def fail_close():
                raise PersistenceError("close failed")
            with redirect_stdout(stdout),redirect_stderr(stderr),patch("app.cli.codeatlas.sys.stdin",stdin),patch("app.cli.codeatlas.SQLiteStore",return_value=SimpleNamespace(close=fail_close)),patch("app.tui.application.run_tui",return_value=({"status":"unknown","turns":1,"session_id":"chat-session","operation_session_id":"operation-session"},1)):
                code=main(["--workspace",str(workspace),"--state-dir",str(root/"state"),"--tui"])
            self.assertEqual(code,2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("persistence_error", stderr.getvalue())
            self.assertIn("session_id=chat-session", stderr.getvalue())
            self.assertIn("operation_session_id=operation-session", stderr.getvalue())
            self.assertEqual(len(stderr.getvalue().splitlines()), 1)

    def test_tui_persistence_default_respects_explicit_false(self):
        with tempfile.TemporaryDirectory() as directory:
            enabled = load_cli_settings({}, {}, cwd=directory, default_persist=True)
            disabled = load_cli_settings({}, {"CODEATLAS_PERSIST": "false"}, cwd=directory, default_persist=True)
            self.assertIsNotNone(enabled.state_dir)
            self.assertIsNone(disabled.state_dir)

    def test_default_tty_routes_to_tui_and_exits_silently(self):
        with tempfile.TemporaryDirectory() as directory:
            stdout, stderr, stdin = TerminalBuffer(), TerminalBuffer(), TerminalBuffer()
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.tui.application.run_tui", return_value=({"status": "incomplete", "turns": 0}, 0)) as run:
                code = main(["--workspace", directory, "--no-persist"])
            self.assertEqual(code, 0)
            self.assertTrue(run.called)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")

    def test_explicit_tui_exit_results(self):
        cases = [
            ({"status": "completed", "turns": 1}, 0, ""),
            ({"status": "cancelled", "error": {"code": "cancelled"}}, 1, ""),
            ({"status": "unknown", "session_id": "pending-session"}, 1, "pending-session"),
            ({"status": "error", "error": {"code": "initialization_failed"}}, 2, "initialization_failed"),
        ]
        for payload, expected_code, diagnostic in cases:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as directory:
                stdout, stderr, stdin = TerminalBuffer(), TerminalBuffer(), TerminalBuffer()
                with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.tui.application.run_tui", return_value=(payload, expected_code)):
                    code = main(["--workspace", directory, "--tui", "--no-persist"])
                self.assertEqual(code, expected_code)
                self.assertEqual(stdout.getvalue(), "")
                if diagnostic:
                    self.assertIn(diagnostic, stderr.getvalue())
                    self.assertEqual(len(stderr.getvalue().splitlines()), 1)
                else:
                    self.assertEqual(stderr.getvalue(), "")

    def test_tui_interrupt_and_eof_exit_without_json(self):
        for interruption in (KeyboardInterrupt, EOFError):
            with self.subTest(interruption=interruption), tempfile.TemporaryDirectory() as directory:
                stdout, stderr, stdin = TerminalBuffer(), TerminalBuffer(), TerminalBuffer()
                with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.tui.application.run_tui", side_effect=interruption):
                    code = main(["--workspace", directory, "--tui", "--no-persist"])
                self.assertEqual(code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), "")

    def test_explicit_tui_refuses_redirected_input(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", io.StringIO()):
            code = main(["--tui", "--no-persist"])
        record = json.loads(stdout.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(record["error"]["code"], "tui_requires_tty")

    def test_tui_configure_flag_opens_inline_settings_without_cli_wizard(self):
        with tempfile.TemporaryDirectory() as directory:
            stdout, stderr, stdin = TerminalBuffer(), TerminalBuffer(), TerminalBuffer()
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.cli.model_settings.ModelSettingsSession.configure") as wizard, patch("app.tui.application.run_tui", return_value=({"status": "incomplete", "turns": 0}, 0)) as run:
                code = main(["--workspace", directory, "--tui", "--configure-model", "--no-persist"])
            self.assertEqual(code, 0)
            wizard.assert_not_called()
            self.assertTrue(run.call_args.kwargs["configure_model"])
            self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
