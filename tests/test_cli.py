import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from app.cli.codeatlas import main


class CliTests(unittest.TestCase):
    def capture(self, *args, workspace=None):
        output = io.StringIO()
        with redirect_stdout(output):
            argv = list(args)
            if workspace is not None:
                argv = ["--workspace", str(workspace), *argv]
            code = main(argv)
        return code, json.loads(output.getvalue())

    def test_check_is_local_and_successful(self):
        code, payload = self.capture("--check")
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "ok")
        self.assertTrue(payload["tools_enabled"])
        self.assertFalse(payload["execution_enabled"])

    def test_read_command_returns_structured_result(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("small fixture\n", encoding="utf-8")
            code, payload = self.capture("--read", "README.md", workspace=workspace)
        self.assertEqual(code, 0)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["path"], "README.md")

    def test_sensitive_command_is_denied(self):
        code, payload = self.capture("--read", ".env")
        self.assertEqual(code, 1)
        self.assertEqual(payload["status"], "denied")

    def test_demo_is_not_a_product_entrypoint(self):
        code, payload = self.capture("--demo")
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "invalid_arguments")

    def test_invalid_workspace_is_argument_error(self):
        code, payload = self.capture("--check", "--workspace", "C:\\path-that-does-not-exist")
        self.assertEqual(code, 2)
        self.assertEqual(payload["status"], "invalid_configuration")

    def test_logs_requires_persistence(self):
        code, payload = self.capture("--logs", "missing-session")
        self.assertEqual(code, 2)
        self.assertEqual(payload["error"]["code"], "state_dir_required")


if __name__ == "__main__":
    unittest.main()
