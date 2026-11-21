import importlib
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from app.core.observability import EventRecorder
from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.harness.runner import run_task
from app.harness.session import SessionRecord
from app.policy.authorization import AuthorizationContext
from app.runtime.model import FakeModel
from app.tools.controlled import ControlledToolRegistry


class PersistentRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module("app.harness.persistence")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.parent = Path(self.directory.name)
        self.workspace = self.parent / "workspace"
        self.workspace.mkdir()
        self.store = self.module.SQLiteStore(self.parent / "state", workspace=self.workspace)
        self.addCleanup(self.store.close)

    def model(self):
        return FakeModel([{"choices": [{"message": {"role": "assistant", "content": "private-model-sentinel"}, "finish_reason": "stop"}]}])

    def test_run_events_final_state_and_budget_survive_without_raw_text(self):
        result = run_task("private-task-sentinel", model=self.model(), store=self.store, workspace=self.workspace)
        self.assertEqual(result.status, "incomplete")
        records = self.store.read_session(result.session_id)
        self.assertEqual(records["session"]["status"], result.status)
        self.assertEqual(records["events"][-1]["type"], "run_finished")
        self.assertEqual(records["checkpoints"][-1]["budgets"]["model_calls"], 1)
        self.store.close()
        for target in (self.parent / "state").iterdir():
            if target.is_file():
                self.assertNotIn(b"private-task-sentinel", target.read_bytes())
                self.assertNotIn(b"private-model-sentinel", target.read_bytes())

    def test_recorder_failure_does_not_append_in_memory_success(self):
        self.store.create_session(session_id="session-1", run_id="run-1", workspace=str(self.workspace), policy_version="phase3-v1")
        recorder = EventRecorder("run-1", store=self.store, session_id="session-1")
        with patch.object(self.store, "append_event", side_effect=self.module.PersistenceError("write failure")):
            with self.assertRaises(self.module.PersistenceError):
                recorder.emit("run_started")
        self.assertEqual(recorder.events, [])

    def test_event_failure_stops_before_model_and_freezes_shared_gate(self):
        context = AuthorizationContext(actor="test", run_id=str(uuid4()), workspace=str(self.workspace))
        gate = ExecutionGate(context, UnavailableBackend(), store=self.store)
        self.addCleanup(gate.close)
        model = self.model()
        with patch.object(self.store, "append_event", side_effect=self.module.PersistenceError("write failure")), patch.object(model, "complete") as complete:
            result = run_task("private-task-sentinel", model=model, tool_registry=ControlledToolRegistry(gate))
        complete.assert_not_called()
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "persistence_error")
        self.assertFalse(result.is_complete)
        with self.assertRaises(self.module.PersistenceError):
            gate.begin_run()

    def test_cancellation_commits_once_and_failed_commit_has_no_success_event(self):
        session = SessionRecord(str(self.workspace), "task", store=self.store)
        before = len(self.store.read_session(session.session_id)["events"])
        with patch.object(self.store, "append_event", side_effect=AssertionError("cancel must commit once")):
            event = session.cancel("private-task-sentinel")
        self.assertEqual(event["type"], "session_cancelled")
        records = self.store.read_session(session.session_id)
        self.assertEqual(records["session"]["status"], "cancelled")
        self.assertEqual(len(records["events"]), before + 1)
        other = SessionRecord(str(self.workspace), "task", store=self.store)
        with patch.object(self.store, "update_session", side_effect=self.module.PersistenceError("write failure")):
            with self.assertRaises(self.module.PersistenceError):
                other.cancel()
        self.assertEqual(other.status, "created")
        self.assertEqual(other.events, [])

    def test_final_commit_failure_does_not_append_run_finished_success(self):
        with patch.object(self.store, "update_session", side_effect=self.module.PersistenceError("write failure")):
            result = run_task("task", model=self.model(), store=self.store, workspace=self.workspace)
        self.assertFalse(any(event["type"] == "run_finished" for event in result.events))

    def test_shared_gate_session_is_not_recreated(self):
        context = AuthorizationContext(actor="test", run_id=str(uuid4()), workspace=str(self.workspace))
        gate = ExecutionGate(context, UnavailableBackend(), store=self.store)
        self.addCleanup(gate.close)
        result = run_task("task", model=self.model(), tool_registry=ControlledToolRegistry(gate))
        self.assertEqual(result.session_id, gate.approvals.session_id)
        self.assertEqual(self.store.read_session(result.session_id)["session"]["status"], "incomplete")

    def test_final_commit_failure_cannot_report_completion(self):
        with patch.object(self.store, "update_session", side_effect=self.module.PersistenceError("write failure")):
            result = run_task("task", model=self.model(), store=self.store, workspace=self.workspace)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "persistence_error")
        self.assertFalse(result.is_complete)

    def test_session_messages_events_and_finish_use_same_store(self):
        session = SessionRecord(str(self.workspace), "private-task-sentinel", store=self.store)
        session.append_message("user", "private-model-sentinel")
        session.append_event("tool_started", tool_name="read_file")
        session.finish("incomplete")
        records = self.store.read_session(session.session_id)
        self.assertEqual(records["session"]["status"], "incomplete")
        self.assertGreaterEqual(len(records["events"]), 3)
        previous = len(session.events)
        with patch.object(self.store, "append_event", side_effect=self.module.PersistenceError("write failure")):
            with self.assertRaises(self.module.PersistenceError):
                session.append_event("tool_finished", status="ok")
        self.assertEqual(len(session.events), previous)

    def test_completed_report_requires_final_transaction(self):
        for fail_final in (False, True):
            with self.subTest(fail_final=fail_final):
                target = self.workspace / "module.py"
                target.write_bytes(b"value = 1\n")
                (self.workspace / "tests").mkdir(exist_ok=True)
                backend = UnavailableBackend()
                context = AuthorizationContext(actor="test", run_id=str(uuid4()), workspace=str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
                gate = ExecutionGate(context, backend, store=self.store)
                self.addCleanup(gate.close)

                def response(name, arguments, identifier):
                    message = {"role": "assistant", "content": None, "tool_calls": [{"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}
                    return {"choices": [{"message": message, "finish_reason": "tool_calls"}]}

                model = FakeModel([
                    response("propose_patch", {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}, "private-model-sentinel"),
                    response("run_tests", {"paths": ["module.py", "tests"]}, "test-call"),
                    {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]},
                ])
                final_failure = patch.object(self.store, "update_session", side_effect=self.module.PersistenceError("write failure")) if fail_final else nullcontext()
                with patch.object(backend, "identity", return_value={"name": "test-double"}), patch.object(backend, "run_tests", return_value={"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1}), final_failure:
                    result = run_task("change value", model=model, tool_registry=ControlledToolRegistry(gate), approval_handler=lambda preview: True)
                self.assertEqual(result.status, "failed" if fail_final else "completed")
                self.assertEqual(result.is_complete, not fail_final)
                records = self.store.read_session(result.session_id)
                self.assertEqual(len(records["receipts"]), 2)
                if not fail_final:
                    self.assertEqual(records["session"]["status"], "completed")
                    self.assertEqual(records["checkpoints"][-1]["budgets"]["tool_calls"], 2)


if __name__ == "__main__":
    unittest.main()
