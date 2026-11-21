from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import UnavailableBackend


class Phase3CliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.target = self.root / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.plan = self.root / "patch.json"
        self.plan.write_text(json.dumps({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}), encoding="utf-8")

    def invoke(self, *, interactive=False, decision=None, extra=()):
        output = io.StringIO()
        output.isatty = lambda: interactive
        stderr = io.StringIO()
        stderr.isatty = lambda: interactive

        def answer(prompt):
            operation = json.loads(output.getvalue().splitlines()[-1])["operation"]
            return f"approve {operation['operation_id']}" if decision is True else "no"

        with redirect_stdout(output), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=interactive), patch("builtins.input", side_effect=answer):
            code = main(["--workspace", str(self.root), "--patch", str(self.plan), *extra])
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_noninteractive_patch_only_previews_and_exits_three(self):
        code, results = self.invoke()
        self.assertEqual(code, 3)
        self.assertEqual(results[0]["status"], "preview")
        self.assertIn("+value = 2", results[0]["diff"])
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_denial_does_not_write(self):
        code, results = self.invoke(interactive=True)
        self.assertEqual(code, 1)
        self.assertEqual(results[-1]["status"], "denied")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_approved_patch_without_tests_is_truthfully_incomplete(self):
        code, results = self.invoke(interactive=True, decision=True)
        self.assertEqual(code, 1)
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        self.assertFalse(results[-1]["is_complete"])
        self.assertIn("tests_not_executed", results[-1]["unverified"])

    def test_bad_or_unknown_plan_fields_are_rejected_without_write(self):
        self.plan.write_text('{"changes":[],"command":"unsafe"}', encoding="utf-8")
        code, results = self.invoke()
        self.assertEqual(code, 2)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    def test_git_diff_cli_handles_non_git_workspace(self):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--workspace", str(self.root), "--git-diff"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output.getvalue())["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
