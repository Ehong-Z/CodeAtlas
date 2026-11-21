from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import UnavailableBackend


class Phase4bCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parent = Path(self.directory.name)
        self.workspace = self.parent / "workspace"
        self.workspace.mkdir()
        self.state = self.parent / "state"
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        self.plan = self.parent / "patch.json"
        self.private = "phase4b-private-patch-sentinel"
        self.plan.write_text(json.dumps({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": f"value = '{self.private}'\n"}]}), encoding="utf-8")

    def invoke(self, *arguments, with_state=True):
        output = io.StringIO()
        output.isatty = lambda: False
        cli = ["--workspace", str(self.workspace)]
        if with_state:
            cli += ["--state-dir", str(self.state)]
        with redirect_stdout(output), patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=False):
            code = main([*cli, *arguments])
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def proposal(self):
        code, results = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 3)
        return results[-1]["session_id"], results[-1]["operation_id"]

    def test_inspect_returns_only_persisted_projection_without_mutation(self):
        session_id, operation_id = self.proposal()
        before = (self.state / "state.sqlite3").read_bytes()
        code, results = self.invoke("--inspect", session_id)
        self.assertEqual(code, 0)
        result = results[-1]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["operations"][0]["operation_id"], operation_id)
        self.assertEqual(result["operations"][0]["status"], "proposed")
        self.assertNotIn(self.private, json.dumps(result))
        self.assertEqual((self.state / "state.sqlite3").read_bytes(), before)

    def test_resume_invalidates_proposal_and_never_applies_patch(self):
        session_id, operation_id = self.proposal()
        with patch("app.execution.gate.apply_prepared_patch", side_effect=AssertionError("recovery replayed a patch")):
            code, results = self.invoke("--resume", session_id)
        self.assertEqual(code, 0)
        result = results[-1]
        self.assertFalse(result["replayed"])
        self.assertFalse(result["requires_reconciliation"])
        self.assertEqual(result["operations"][0]["operation_id"], operation_id)
        self.assertFalse(result["operations"][0]["replayed"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        code, records = self.invoke("--inspect", session_id)
        self.assertEqual(code, 0)
        self.assertEqual(records[-1]["operations"][0]["status"], "cancelled")

    def test_recovery_commands_require_explicit_state_directory(self):
        for arguments in (("--inspect", "session"), ("--resume", "session"), ("--reconcile", "session", "operation")):
            with self.subTest(arguments=arguments):
                code, results = self.invoke(*arguments, with_state=False)
                self.assertEqual(code, 2)
                self.assertEqual(results[-1]["error"]["code"], "state_dir_required")
        self.assertFalse(self.state.exists())

    def test_reconcile_terminal_cancelled_operation_does_not_replay(self):
        session_id, operation_id = self.proposal()
        self.invoke("--resume", session_id)
        with patch("app.execution.gate.apply_prepared_patch", side_effect=AssertionError("recovery replayed a patch")):
            code, results = self.invoke("--reconcile", session_id, operation_id)
        self.assertEqual(code, 0)
        self.assertEqual(results[-1]["status"], "cancelled")
        self.assertFalse(results[-1]["replayed"])
        self.assertFalse(results[-1]["requires_reconciliation"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_check_declares_recovery_without_side_effect_replay(self):
        code, results = self.invoke("--check")
        self.assertEqual(code, 0)
        self.assertEqual(results[-1]["stage"], "5C")
        self.assertTrue(results[-1]["recovery_supported"])
        self.assertFalse(results[-1]["recovery_replays_side_effects"])


if __name__ == "__main__":
    unittest.main()
