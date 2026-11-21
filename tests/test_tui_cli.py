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
from app.harness.persistence import PersistenceError


class TerminalBuffer(io.StringIO):
    def isatty(self):
        return True


class TuiCliTests(unittest.TestCase):
    def test_store_close_failure_keeps_unknown_outcome_and_one_chat_record(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workspace=root/"workspace"
            workspace.mkdir()
            stdout,stderr,stdin=TerminalBuffer(),TerminalBuffer(),TerminalBuffer()
            def fail_close():
                raise PersistenceError("close failed")
            with redirect_stdout(stdout),redirect_stderr(stderr),patch("app.cli.codeatlas.sys.stdin",stdin),patch("app.cli.codeatlas.SQLiteStore",return_value=SimpleNamespace(close=fail_close)),patch("app.tui.application.run_tui",return_value=({"status":"unknown","turns":1,"session_id":"chat-session","operation_session_id":"operation-session"},1)):
                code=main(["--workspace",str(workspace),"--state-dir",str(root/"state"),"--tui"])
            records=[json.loads(line) for line in stdout.getvalue().splitlines()]
            self.assertEqual(code,2)
            self.assertEqual(len(records),1)
            self.assertEqual(records[0]["command"],"chat")
            self.assertEqual(records[0]["status"],"unknown")
            self.assertEqual(records[0]["operation_session_id"],"operation-session")
            self.assertEqual(records[0]["error"]["code"],"persistence_error")

    def test_tui_persistence_default_respects_explicit_false(self):
        with tempfile.TemporaryDirectory() as directory:
            enabled = load_cli_settings({}, {}, cwd=directory, default_persist=True)
            disabled = load_cli_settings({}, {"CODEATLAS_PERSIST": "false"}, cwd=directory, default_persist=True)
            self.assertIsNotNone(enabled.state_dir)
            self.assertIsNone(disabled.state_dir)

    def test_default_tty_routes_to_tui_and_writes_one_chat_terminal_record(self):
        with tempfile.TemporaryDirectory() as directory:
            stdout, stderr, stdin = TerminalBuffer(), TerminalBuffer(), TerminalBuffer()
            with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.tui.application.run_tui", return_value=({"status": "incomplete", "turns": 0}, 0)) as run:
                code = main(["--workspace", directory, "--no-persist"])
            self.assertEqual(code, 0)
            self.assertTrue(run.called)
            records = [json.loads(line) for line in stdout.getvalue().splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["command"], "chat")
            self.assertTrue(records[0]["terminal"])
            self.assertEqual(stderr.getvalue(), "")

    def test_explicit_tui_refuses_redirected_input(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", io.StringIO()):
            code = main(["--tui", "--no-persist"])
        record = json.loads(stdout.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(record["error"]["code"], "tui_requires_tty")


if __name__ == "__main__":
    unittest.main()
