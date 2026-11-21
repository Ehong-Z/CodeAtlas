from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import UnavailableBackend


class Phase4aCliTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parent = Path(self.directory.name)
        self.workspace = self.parent / "workspace"
        self.workspace.mkdir()
        self.state = self.parent / "state"
        self.target = self.workspace / "module.py"
        self.target.write_text("value = 1\n", encoding="utf-8")
        self.secret = "phase4a-private-body-SECRET"
        self.plan = self.parent / "patch.json"
        self.plan.write_text(json.dumps({"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(self.target.read_bytes()).hexdigest(), "content": f"value = '{self.secret}'\n"}]}), encoding="utf-8")

    def invoke(self, *arguments, interactive=False, approved=False, state=None):
        output = io.StringIO()
        output.isatty = lambda: interactive
        stderr = io.StringIO()
        stderr.isatty = lambda: interactive

        def answer(prompt):
            operation = json.loads(output.getvalue().splitlines()[-1])["operation"]
            return f"approve {operation['operation_id']}" if approved else "no"

        with redirect_stdout(output), redirect_stderr(stderr), patch("app.cli.codeatlas.configured_backend", return_value=UnavailableBackend()), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=interactive), patch("builtins.input", side_effect=answer):
            try:
                code = main(["--workspace", str(self.workspace), "--state-dir", str(state or self.state), *arguments])
            except SystemExit as error:
                self.fail(f"Persistent CLI arguments were rejected: {error}")
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def reopen(self, session_id):
        from app.harness.persistence import SQLiteStore
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            return store.read_session(session_id)

    def test_noninteractive_patch_persists_proposal_without_raw_patch(self):
        code, results = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 3)
        self.assertEqual(results[0]["status"], "preview")
        self.assertEqual(results[-1]["status"], "awaiting_approval")
        snapshot = self.reopen(results[-1]["session_id"])
        self.assertEqual(snapshot["session"]["status"], "awaiting_approval")
        self.assertEqual(len(snapshot["operations"]), 1)
        self.assertEqual(snapshot["operations"][0]["status"], "proposed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        self.assertNotIn(self.secret, json.dumps(snapshot))
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(self.secret.encode(), target.read_bytes())

    def test_readonly_command_persists_events_and_final_status(self):
        self.target.write_text(self.secret, encoding="utf-8")
        code, results = self.invoke("--read", "module.py")
        self.assertEqual(code, 0)
        self.assertIn(self.secret, json.dumps(results))
        snapshot = self.reopen(results[-1]["session_id"])
        self.assertEqual(snapshot["session"]["status"], "ok")
        self.assertIn("tool_started", [event["type"] for event in snapshot["events"]])
        self.assertIn("tool_finished", [event["type"] for event in snapshot["events"]])
        self.assertNotIn(self.secret, json.dumps(snapshot))

    def test_noninteractive_tests_persist_proposal_without_host_execution(self):
        tests = self.workspace / "tests"
        tests.mkdir()
        sentinel = self.parent / "host-executed"
        (tests / "test_sentinel.py").write_text(f"open({str(sentinel)!r}, 'w').write('executed')", encoding="utf-8")
        code, results = self.invoke("--run-tests", "tests")
        self.assertEqual(code, 3)
        self.assertEqual(results[-1]["status"], "awaiting_approval")
        snapshot = self.reopen(results[-1]["session_id"])
        self.assertEqual(snapshot["operations"][0]["status"], "proposed")
        self.assertEqual(snapshot["receipts"], [])
        self.assertFalse(sentinel.exists())

    def test_demo_persists_incomplete_session(self):
        code, results = self.invoke("--demo")
        self.assertEqual(code, 1)
        self.assertFalse(results[-1]["is_complete"])
        snapshot = self.reopen(results[-1]["session_id"])
        self.assertEqual(snapshot["session"]["status"], "incomplete")
        self.assertIn("run_finished", [event["type"] for event in snapshot["events"]])

    def test_state_directory_inside_workspace_is_rejected_without_creation(self):
        state = self.workspace / "state"
        code, results = self.invoke("--check", state=state)
        self.assertEqual(code, 2)
        self.assertEqual(results[-1]["status"], "error")
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertFalse(state.exists())

    def test_check_exposes_persistence_and_no_recovery_commands(self):
        code, results = self.invoke("--check")
        self.assertEqual(code, 0)
        self.assertEqual(results[-1]["stage"], "5C")
        self.assertTrue(results[-1]["persistence_enabled"])
        self.assertEqual(Path(results[-1]["state_database"]), self.state / "state.sqlite3")
        self.assertTrue(results[-1]["recovery_supported"])
        self.assertNotIn("session_id", results[-1])
        with closing(sqlite3.connect(self.state / "state.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_corrupt_database_reports_generic_json_and_preserves_workspace(self):
        self.state.mkdir()
        database = self.state / "state.sqlite3"
        database.write_bytes(b"broken database private failure detail")
        code, results = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 2)
        self.assertEqual(results[-1]["status"], "error")
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertNotIn("private failure detail", json.dumps(results))
        self.assertEqual(database.read_bytes(), b"broken database private failure detail")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_proposal_write_failure_closes_store_without_preview_or_patch(self):
        from app.harness.persistence import PersistenceError, SQLiteStore
        store = SQLiteStore(self.state, workspace=self.workspace)
        with patch("app.cli.codeatlas.SQLiteStore", return_value=store), patch.object(store, "transition_operation", side_effect=PersistenceError("private storage failure")), patch.object(store, "close", wraps=store.close) as close:
            code, results = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 2)
        self.assertEqual([result["status"] for result in results], ["error"])
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertNotIn("private storage failure", json.dumps(results))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        close.assert_called_once_with()

    def test_checkpoint_failure_reports_generic_error_without_retry_or_patch(self):
        with patch("app.cli.codeatlas.ExecutionGate.checkpoint", side_effect=ValueError("private checkpoint failure")):
            code, results = self.invoke("--patch", str(self.plan))
        self.assertEqual(code, 2)
        self.assertEqual(results[-1]["status"], "error")
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertNotIn("private checkpoint failure", json.dumps(results))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_executing_write_failure_never_applies_approved_patch(self):
        from app.harness.persistence import PersistenceError, SQLiteStore
        store = SQLiteStore(self.state, workspace=self.workspace)
        self.addCleanup(store.close)
        transition = store.transition_operation

        def fail_executing(session_id, operation, **arguments):
            if operation["status"] == "executing":
                raise PersistenceError("private execute failure")
            return transition(session_id, operation, **arguments)

        with patch("app.cli.codeatlas.SQLiteStore", return_value=store), patch.object(store, "transition_operation", side_effect=fail_executing):
            code, results = self.invoke("--patch", str(self.plan), interactive=True, approved=True)
        self.assertEqual(code, 2)
        self.assertEqual(results[-1]["status"], "error")
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertFalse(any(result["status"] == "succeeded" for result in results))
        self.assertNotIn("private execute failure", json.dumps(results))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_readonly_final_write_failure_cannot_report_success(self):
        from app.harness.persistence import PersistenceError, SQLiteStore
        store = SQLiteStore(self.state, workspace=self.workspace)
        self.addCleanup(store.close)
        with patch("app.cli.codeatlas.SQLiteStore", return_value=store), patch.object(store, "update_session", side_effect=PersistenceError("private final failure")):
            code, results = self.invoke("--read", "module.py")
        self.assertEqual(code, 2)
        self.assertEqual([result["status"] for result in results], ["error"])
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertNotIn("private final failure", json.dumps(results))

    def test_tests_proposal_write_failure_never_executes_or_reports_success(self):
        from app.harness.persistence import PersistenceError, SQLiteStore
        tests = self.workspace / "tests"
        tests.mkdir()
        sentinel = self.parent / "host-executed"
        (tests / "test_sentinel.py").write_text(f"open({str(sentinel)!r}, 'w').write('executed')", encoding="utf-8")
        store = SQLiteStore(self.state, workspace=self.workspace)
        self.addCleanup(store.close)
        with patch("app.cli.codeatlas.SQLiteStore", return_value=store), patch.object(store, "transition_operation", side_effect=PersistenceError("private test failure")):
            code, results = self.invoke("--run-tests", "tests", interactive=True, approved=True)
        self.assertEqual(code, 2)
        self.assertEqual([result["status"] for result in results], ["error"])
        self.assertEqual(results[-1]["error"]["code"], "persistence_error")
        self.assertFalse(sentinel.exists())


if __name__ == "__main__":
    unittest.main()
