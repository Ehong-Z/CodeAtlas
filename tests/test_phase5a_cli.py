from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import ExecutionBackend, UnavailableBackend
from app.agent.persistence import PersistenceError


class FixtureBackend(ExecutionBackend):
    def __init__(self, result):
        self.result = dict(result)
        self.calls = 0

    def identity(self):
        return {"name": "test-double", "network": "none"}

    def check(self):
        return {"status": "ready", "cleanup_confirmed": True}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        self.calls += 1
        return dict(self.result)


class Phase5aCliContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        tests = self.workspace / "tests"
        tests.mkdir()
        (tests / "test_smoke.py").write_text("def test_smoke():\n    assert True\n", encoding="utf-8")
        self.plan = self.root / "patch.json"
        self.plan.write_text(json.dumps({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}), encoding="utf-8")

    def invoke(self, *arguments, interactive=False, answer=None, backend=None, input_side_effect=None, state_dir=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        stderr.isatty = lambda: interactive
        cli = ["--workspace", str(self.workspace)]
        if state_dir is not None:
            cli += ["--state-dir", str(state_dir)]
        input_kwargs = {"return_value": answer or "no"} if input_side_effect is None else {"side_effect": input_side_effect}
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=backend or UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=interactive), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=interactive), patch("builtins.input", **input_kwargs):
            code = main([*cli, *arguments])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        return code, lines, stderr.getvalue()

    @staticmethod
    def approve_from_stdout(stdout):
        def answer(_prompt=""):
            preview = json.loads(stdout.getvalue().splitlines()[-1])
            operation = preview.get("operation") or {}
            operation_id = operation.get("operation_id") or preview.get("operation_id")
            return f"approve {operation_id}"
        return answer

    def make_persisted_proposal(self):
        state = self.root / "state"
        code, lines, _ = self.invoke("--patch", str(self.plan), state_dir=state)
        self.assertEqual(code, 3)
        return state, lines[-1]["session_id"], lines[-1]["operation_id"]

    def assert_envelope(self, payload):
        for key in ("schema_version", "contract", "command", "outcome", "event_type", "event", "event_id", "invocation_id", "sequence", "terminal", "timestamp", "cli_exit_code"):
            self.assertIn(key, payload)
        self.assertEqual(payload["schema_version"], "1")
        self.assertEqual(payload["contract"], "codeatlas-cli/v1")

    def test_check_freezes_capabilities_and_envelope(self):
        code, lines, _ = self.invoke("--check")
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 1)
        self.assert_envelope(lines[0])
        self.assertEqual(lines[0]["command"], "check")
        self.assertTrue(lines[0]["recovery_supported"])
        self.assertFalse(lines[0]["non_interactive"]["implicit_approval"])
        self.assertEqual(lines[0]["supported_commands"], ["check", "chat", "memory", "sessions", "logs", "list_files", "read_file", "search_text", "git_status", "git_diff", "rules", "backend_check", "run_tests", "patch", "inspect", "resume", "reconcile", "cleanup_container"])
        self.assertEqual(lines[-1]["cli_exit_code"], code)

    def test_noninteractive_patch_is_preview_only_and_jsonl(self):
        code, lines, stderr = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 3)
        self.assertEqual([line["event_type"] for line in lines], ["approval_preview", "result"])
        self.assertFalse(lines[0]["terminal"])
        self.assertIsNone(lines[0]["cli_exit_code"])
        self.assertTrue(lines[-1]["terminal"])
        self.assertEqual(lines[-1]["outcome"], "awaiting_approval")
        self.assertEqual(lines[-1]["cli_exit_code"], 3)
        self.assertEqual(lines[0]["invocation_id"], lines[-1]["invocation_id"])
        self.assertEqual([line["sequence"] for line in lines], [0, 1])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        self.assertEqual(stderr, "")

    def test_interactive_prompt_is_stderr_and_denial_is_distinct(self):
        code, lines, stderr = self.invoke("--patch", str(self.plan), interactive=True, answer="no")
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["outcome"], "denied")
        self.assertTrue(lines[-1]["terminal"])
        self.assertIn("approve", stderr)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_noninteractive_flag_is_preview_only_even_with_tty(self):
        backend = FixtureBackend({"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1})
        stdout = io.StringIO()
        stderr = io.StringIO()
        stderr.isatty = lambda: True
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=backend), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True), patch("app.cli.codeatlas.sys.stderr.isatty", return_value=True), patch("builtins.input", side_effect=AssertionError("non-interactive mode prompted")):
            code = main(["--workspace", str(self.workspace), "--non-interactive", "--patch", str(self.plan)])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(code, 3)
        self.assertEqual(lines[-1]["outcome"], "awaiting_approval")
        self.assertEqual(backend.calls, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_eof_cancellation_is_terminal_and_preserves_workspace(self):
        code, lines, _ = self.invoke("--patch", str(self.plan), interactive=True, input_side_effect=EOFError())
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "cancelled")
        self.assertEqual(lines[-1]["outcome"], "cancelled")
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_approved_patch_and_verified_tests_report_completion(self):
        backend = FixtureBackend({"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1, "output": "ok"})
        stdout = io.StringIO()
        stderr = io.StringIO()
        stderr.isatty = lambda: True

        def answer(_prompt=""):
            preview = json.loads(stdout.getvalue().splitlines()[-1])
            operation = preview.get("operation") or {}
            return f"approve {operation.get('operation_id') or preview.get('operation_id')}"

        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=backend), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True), patch("app.cli.codeatlas.sys.stderr.isatty", return_value=True), patch("builtins.input", side_effect=answer):
            code = main(["--workspace", str(self.workspace), "--patch", str(self.plan), "--verify-paths", "module.py", "tests"])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["status"], "completed")
        self.assertEqual(lines[-1]["outcome"], "completed")
        self.assertTrue(lines[-1]["is_complete"])
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")
        self.assertEqual([line["sequence"] for line in lines], list(range(len(lines))))

    def test_verify_denial_preserves_denied_terminal_outcome(self):
        backend = FixtureBackend({"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1})
        stdout = io.StringIO()
        stderr = io.StringIO()
        stderr.isatty = lambda: True
        answers = iter(("approve", "no"))

        def answer(_prompt=""):
            value = next(answers)
            preview = json.loads(stdout.getvalue().splitlines()[-1])
            operation = preview.get("operation") or {}
            return f"approve {operation.get('operation_id') or preview.get('operation_id')}" if value == "approve" else "no"

        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=backend), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True), patch("app.cli.codeatlas.sys.stderr.isatty", return_value=True), patch("builtins.input", side_effect=answer):
            code = main(["--workspace", str(self.workspace), "--patch", str(self.plan), "--verify-paths", "module.py", "tests"])
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "denied")
        self.assertEqual(lines[-1]["outcome"], "denied")
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertEqual(backend.calls, 0)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")

    def test_verify_backend_outcomes_remain_distinct(self):
        cases = (
            ({"status": "unavailable", "error": {"code": "isolation_unavailable"}}, 1, "backend_unavailable"),
            ({"status": "unknown", "error": {"code": "execution_outcome_unknown"}}, 1, "unknown"),
            ({"status": "failed", "error": {"code": "timeout"}}, 1, "budget_exhausted"),
        )
        for index, (result, expected_code, expected_outcome) in enumerate(cases):
            with self.subTest(result=result):
                self.workspace = self.root / f"workspace-{index}"
                self.workspace.mkdir()
                self.target = self.workspace / "module.py"
                (self.workspace / "tests").mkdir()
                self.target.write_text("value = 1\n", encoding="utf-8")
                self.plan.write_text(json.dumps({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}), encoding="utf-8")
                backend = FixtureBackend({**result, "exit_code": 1, "cleanup_confirmed": result["status"] != "unknown", "tests_run": 1})
                stdout = io.StringIO()
                stderr = io.StringIO()
                stderr.isatty = lambda: True

                def answer(_prompt=""):
                    preview = json.loads(stdout.getvalue().splitlines()[-1])
                    operation = preview.get("operation") or {}
                    return f"approve {operation.get('operation_id') or preview.get('operation_id')}"

                with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=backend), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=True), patch("app.cli.codeatlas.sys.stdout.isatty", return_value=True), patch("app.cli.codeatlas.sys.stderr.isatty", return_value=True), patch("builtins.input", side_effect=answer):
                    code = main(["--workspace", str(self.workspace), "--patch", str(self.plan), "--verify-paths", "module.py", "tests"])
                lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
                self.assertEqual(code, expected_code)
                self.assertEqual(lines[-1]["outcome"], expected_outcome)
                self.assertEqual(lines[-1]["cli_exit_code"], code)

    def test_invocations_have_isolated_ids_and_sequences(self):
        first_code, first, _ = self.invoke("--check")
        second_code, second, _ = self.invoke("--check")
        self.assertEqual((first_code, second_code), (0, 0))
        self.assertEqual(first[-1]["sequence"], 0)
        self.assertEqual(second[-1]["sequence"], 0)
        self.assertNotEqual(first[-1]["invocation_id"], second[-1]["invocation_id"])

    def test_close_failure_replaces_success_with_single_persistence_error(self):
        from app.agent.persistence import SQLiteStore
        state = self.root / "state"
        store = SQLiteStore(state, workspace=self.workspace)
        original_close = store.close

        def close_then_fail():
            original_close()
            raise PersistenceError("private close failure")

        with patch("app.cli.codeatlas.SQLiteStore", return_value=store), patch.object(store, "close", side_effect=close_then_fail):
            code, lines, _ = self.invoke("--sessions", state_dir=state)
        self.assertEqual(code, 2)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[-1]["status"], "error")
        self.assertEqual(lines[-1]["error"]["code"], "persistence_error")
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertNotIn("private close failure", json.dumps(lines))

    def test_subprocess_exit_code_matches_terminal_json(self):
        environment = os.environ.copy()
        environment.pop("CODEATLAS_SANDBOX_IMAGE_ID", None)
        process = subprocess.run([sys.executable, "-m", "app.cli.codeatlas", "--workspace", str(self.workspace), "--check"], cwd=Path(__file__).resolve().parents[1], env=environment, capture_output=True, text=True)
        self.assertEqual(process.returncode, 0)
        lines = [json.loads(line) for line in process.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[-1]["command"], "check")
        self.assertEqual(lines[-1]["cli_exit_code"], process.returncode)

    def test_reconcile_cancelled_unchanged_is_completed_outcome(self):
        state, session_id, operation_id = self.make_persisted_proposal()
        with patch("app.agent.recovery.RecoveryManager._workspace_check", return_value="unchanged"):
            self.invoke("--resume", session_id, state_dir=state)
            code, lines, _ = self.invoke("--reconcile", session_id, operation_id, state_dir=state)
        self.assertEqual(code, 0)
        self.assertEqual(lines[-1]["status"], "cancelled")
        self.assertEqual(lines[-1]["workspace_check"], "unchanged")
        self.assertEqual(lines[-1]["outcome"], "completed")
        self.assertEqual(lines[-1]["cli_exit_code"], code)

    def test_reconcile_cancelled_changed_is_conflict_outcome(self):
        state, session_id, operation_id = self.make_persisted_proposal()
        with patch("app.agent.recovery.RecoveryManager._workspace_check", return_value="changed"):
            self.invoke("--resume", session_id, state_dir=state)
            code, lines, _ = self.invoke("--reconcile", session_id, operation_id, state_dir=state)
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "cancelled")
        self.assertEqual(lines[-1]["workspace_check"], "changed")
        self.assertEqual(lines[-1]["outcome"], "conflict")
        self.assertEqual(lines[-1]["cli_exit_code"], code)

    def test_reconcile_cancelled_unavailable_is_incomplete_outcome(self):
        state, session_id, operation_id = self.make_persisted_proposal()
        with patch("app.agent.recovery.RecoveryManager._workspace_check", return_value="unavailable"):
            self.invoke("--resume", session_id, state_dir=state)
            code, lines, _ = self.invoke("--reconcile", session_id, operation_id, state_dir=state)
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "cancelled")
        self.assertEqual(lines[-1]["workspace_check"], "unavailable")
        self.assertEqual(lines[-1]["outcome"], "incomplete")
        self.assertEqual(lines[-1]["cli_exit_code"], code)

    def test_reconcile_executing_operation_is_unknown_without_replay(self):
        from app.agent.persistence import SQLiteStore
        state, session_id, operation_id = self.make_persisted_proposal()
        with SQLiteStore(state, workspace=self.workspace) as store:
            store._connection.execute("UPDATE operations SET status='executing' WHERE operation_id=?", (operation_id,))
            store._connection.commit()
        with patch("app.execution.gate.apply_prepared_patch", side_effect=AssertionError("reconcile replayed patch")):
            code, lines, _ = self.invoke("--reconcile", session_id, operation_id, state_dir=state)
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "unknown")
        self.assertTrue(lines[-1]["requires_reconciliation"])
        self.assertEqual(lines[-1]["outcome"], "unknown")
        self.assertFalse(lines[-1]["replayed"])
        self.assertEqual(lines[-1]["cli_exit_code"], code)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_backend_unavailable_has_explicit_outcome(self):
        code, lines, _ = self.invoke("--backend-check")
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["outcome"], "backend_unavailable")
        self.assertEqual(lines[-1]["status"], "unavailable")

    def test_invalid_modifier_is_structured_json(self):
        code, lines, _ = self.invoke("--verify-paths", "tests")
        self.assertEqual(code, 2)
        self.assertEqual(lines[-1]["outcome"], "invalid_arguments")
        self.assertEqual(lines[-1]["error"]["code"], "invalid_arguments")

    def test_recovery_without_state_dir_is_structured_json(self):
        code, lines, _ = self.invoke("--inspect", "missing-session")
        self.assertEqual(code, 2)
        self.assertEqual(lines[-1]["command"], "inspect")
        self.assertEqual(lines[-1]["error"]["code"], "state_dir_required")

    def test_readonly_unavailable_git_is_command_success(self):
        with patch("app.tools.registry.git_diff", return_value={"status": "unavailable", "error": {"code": "git_unavailable"}}):
            code, lines, _ = self.invoke("--git-diff")
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1]["status"], "unavailable")
        self.assertEqual(lines[-1]["outcome"], "incomplete")


if __name__ == "__main__":
    unittest.main()
