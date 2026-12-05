from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import UnavailableBackend


class Phase2CliTests(unittest.TestCase):
    def capture(self, arguments, *, interactive=False):
        output = io.StringIO()
        stderr = io.StringIO()
        stderr.isatty = lambda: interactive
        if interactive:
            output.isatty = lambda: True
        with redirect_stdout(output), redirect_stderr(stderr):
            code = main(arguments)
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_noninteractive_execution_request_only_previews(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            sentinel = root / "ran.txt"
            (root / "tests" / "test_run.py").write_text(f"open({str(sentinel)!r}, 'w').write('bad')", encoding="utf-8")
            with patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=False), patch("builtins.input") as prompt:
                code, results = self.capture(["--workspace", directory, "--run-tests", "tests"])
            self.assertEqual(code, 3)
            self.assertEqual(results[0]["status"], "preview")
            self.assertEqual(results[-1]["status"], "awaiting_approval")
            self.assertFalse(sentinel.exists())
            prompt.assert_not_called()

    def test_interactive_denial_never_executes(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "tests").mkdir()
            with patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True), patch("app.cli.codeatlas.sys.stderr.isatty", return_value=True), patch("builtins.input", return_value="yes"):
                code, results = self.capture(["--workspace", directory, "--run-tests", "tests"], interactive=True)
            self.assertEqual(code, 1)
            self.assertEqual(results[-1]["status"], "denied")

    def test_backend_check_reports_unavailable_without_fallback(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()):
            code, results = self.capture(["--workspace", directory, "--backend-check"])
        self.assertEqual(code, 1)
        self.assertEqual(results[0]["status"], "unavailable")
        self.assertFalse(results[0]["execution_enabled"])

    def test_no_auto_approval_argument_is_exposed(self):
        from app.cli.codeatlas import build_parser
        with redirect_stdout(io.StringIO()), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(["--run-tests", "tests", "--yes"])


if __name__ == "__main__":
    unittest.main()
