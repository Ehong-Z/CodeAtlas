import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from app.execution.process import observe_processes, run_bounded_process
from app.agent.persistence import SQLiteStore
from app.agent.chat import ChatRunner
from tests.fake_model import FakeModel
from app.models.model import OpenAICompatibleModel
from tests.test_chat_runtime import call, response


class TelemetryTests(unittest.TestCase):
    def test_legacy_events_keep_their_original_shape(self):
        turn = ChatRunner(model=FakeModel([response("hello")]), workspace=".").ask("hi")
        self.assertEqual(turn.events[0], {"type": "model_started", "model_call": 1})
        self.assertFalse(any("turn_id" in event for event in turn.events))
        self.assertFalse(any(event["type"] == "model_sample" for event in turn.events))

    def test_observed_turns_have_stable_ids_spans_and_numeric_samples(self):
        observed = []
        model = FakeModel([response(None, [call()], "tool_calls"), response("hello"), response("again")])

        class Registry:
            def execute(self, name, arguments):
                return {"status": "ok", "value": "sample"}

        runner = ChatRunner(model=model, workspace=".", tool_registry=Registry(), on_detail=observed.append)
        first, second = runner.ask("hi"), runner.ask("next")
        self.assertNotEqual(first.turn_id, second.turn_id)
        self.assertTrue(all(event["turn_id"] == first.turn_id for event in first.events))
        model_span = next(event for event in first.events if event["type"] == "model_started")
        tool_span = next(event for event in first.events if event["type"] == "tool_started")
        self.assertEqual(tool_span["parent_span_id"], model_span["span_id"])
        self.assertEqual(tool_span["call_id"], "call_one")
        sample = next(event for event in first.events if event["type"] == "model_sample")
        self.assertEqual(sample["visible_chars"], 5)
        self.assertNotIn("text", sample)
        self.assertGreaterEqual(sample["duration_ms"], 0)
        self.assertTrue(sample["timestamp"].endswith("Z"))

    def test_details_are_redacted_bounded_and_not_copied_into_events(self):
        observed = []

        class Registry:
            def execute(self, name, arguments):
                return {"status": "ok", "nested": {"api_key": "RESULT-CREDENTIAL"}, "value": "x" * 20000}

        arguments = json.dumps({"path": "README.md", "token": "ARGUMENT-CREDENTIAL"})
        turn = ChatRunner(model=FakeModel([response(None, [call(arguments=arguments)], "tool_calls"), response()]), workspace=".", tool_registry=Registry(), on_detail=observed.append).ask("hi")
        details = [event for event in observed if event["type"] in {"tool_arguments", "tool_result"}]
        self.assertEqual(len(details), 2)
        self.assertTrue(all(event["call_id"] == "call_one" for event in details))
        self.assertNotIn("ARGUMENT-CREDENTIAL", json.dumps(details))
        self.assertNotIn("RESULT-CREDENTIAL", json.dumps(details))
        self.assertTrue(all(len(event["text"]) <= 8192 for event in details))
        self.assertTrue(details[-1]["truncated"])
        self.assertFalse(any(event["type"] == "tool_result" for event in turn.events))

    def test_approval_decision_is_emitted_before_execution_returns(self):
        observed = []

        class Registry:
            def execute(self, name, arguments):
                return {"status": "awaiting_approval", "operation_id": "operation-1"}

            def resolve_approval(self, operation_id, handler):
                self.decision = handler({"operation": {"operation_id": operation_id}})
                self.before_execution = [event["type"] for event in observed]
                return {"status": "succeeded", "operation_id": operation_id}

        registry = Registry()
        ChatRunner(model=FakeModel([response(None, [call("propose_patch", "{}")], "tool_calls"), response()]), workspace=".", tool_registry=registry, approval_handler=lambda preview: True, on_event=observed.append, on_detail=lambda event: None).ask("hi")
        self.assertIs(registry.decision, True)
        self.assertIn("approval_decided", registry.before_execution)
        self.assertNotIn("approval_resolved", registry.before_execution)

    def test_request_inspector_strips_credentials_path_and_query(self):
        model = OpenAICompatibleModel("https://user:password@example.com:8443/private/path?token=SECRET#fragment", "test-model")
        metadata = model.request_metadata()
        self.assertEqual(metadata, {"model": "test-model", "origin": "https://example.com:8443"})

    def test_process_observer_uses_real_pid_and_redacts_split_output(self):
        observed = []
        environment = {name: os.environ[name] for name in ("SystemRoot", "PATH", "TEMP", "TMP") if name in os.environ}
        result = run_bounded_process([sys.executable, "-u", "-c", "import sys,time; print('token=SPLIT',end='',flush=True); time.sleep(.05); print('CREDENTIAL end',flush=True)"], environment=environment, observer=observed.append, context={"turn_id": "turn-1", "call_id": "call-1"})
        self.assertEqual(result.output, b"token=SPLITCREDENTIAL end\r\n" if os.name == "nt" else b"token=SPLITCREDENTIAL end\n")
        started, finished = observed[0], observed[-1]
        self.assertEqual(started["type"], "process_started")
        self.assertGreater(started["pid"], 0)
        self.assertEqual(finished["pid"], started["pid"])
        self.assertEqual(finished["type"], "process_finished")
        self.assertEqual(finished["call_id"], "call-1")
        output = "".join(event.get("text", "") for event in observed)
        self.assertIn("<redacted>", output)
        self.assertNotIn("SPLIT", output)
        self.assertNotIn("CREDENTIAL", output)

    def test_observer_failure_does_not_break_process_or_chat(self):
        def broken(event):
            raise RuntimeError("observer unavailable")

        result = run_bounded_process([sys.executable, "-c", "print('hello')"], environment=dict(os.environ), observer=broken)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"hello", result.output)
        turn = ChatRunner(model=FakeModel([response()]), workspace=".", on_detail=broken).ask("hi")
        self.assertEqual(turn.status, "incomplete")

    def test_process_context_is_scoped_and_output_detail_has_its_own_bound(self):
        observed = []
        with observe_processes(observed.append, context={"turn_id": "turn-1", "span_id": "tool-1", "call_id": "call-1"}):
            result = run_bounded_process([sys.executable, "-c", "print('x' * 20000)"], environment=dict(os.environ))
        self.assertGreater(len(result.output), 20000)
        self.assertLessEqual(sum(len(event.get("text", "")) for event in observed), 8192)
        self.assertEqual(observed[0]["parent_span_id"], "tool-1")
        self.assertTrue(observed[0]["span_id"].startswith("process-"))
        self.assertTrue(observed[-1]["truncated"])
        other = []
        run_bounded_process([sys.executable, "-c", "pass"], environment=dict(os.environ), observer=other.append)
        self.assertNotIn("call_id", other[0])
        self.assertNotIn("turn_id", other[0])

    def test_process_observer_base_exception_cannot_escape_cleanup(self):
        def interrupted(event):
            raise KeyboardInterrupt()

        result = run_bounded_process([sys.executable, "-c", "import time; time.sleep(10)"], environment=dict(os.environ), timeout_seconds=.1, observer=interrupted)
        self.assertEqual(result.reason, "timeout")
        self.assertIsNotNone(result.returncode)

    def test_approval_wrapper_preserves_exact_decision_identity(self):
        decisions = []

        class Registry:
            def execute(self, name, arguments):
                return {"status": "awaiting_approval", "operation_id": "operation-1"}

            def resolve_approval(self, operation_id, handler):
                decisions.append(handler({}))
                return {"status": "awaiting_approval", "operation_id": operation_id}

        sentinel = "approve operation-1"
        observed = []
        ChatRunner(model=FakeModel([response(None, [call("propose_patch", "{}")], "tool_calls")]), workspace=".", tool_registry=Registry(), approval_handler=lambda preview: sentinel, on_event=observed.append, on_detail=lambda event: None).ask("hi")
        self.assertIs(decisions[0], sentinel)
        self.assertEqual(next(event for event in observed if event["type"] == "approval_decided")["decision"], "denied")

    def test_safe_numeric_telemetry_survives_sqlite_without_body_expansion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            with SQLiteStore(root / "state", workspace=workspace) as store:
                session = store.create_session(session_id="session-1", run_id="run-1", workspace=workspace, policy_version="test")
                store.append_event(session["session_id"], "model_sample", payload={"telemetry_version": 1, "turn_id": "turn-1", "span_id": "model-1", "parent_span_id": "turn-1", "duration_ms": 1.25, "visible_chars": 7, "delta_chars": 7, "remaining_output_chars": 100, "text": "DO-NOT-PERSIST"})
                event = store.read_session(session["session_id"])["events"][-1]
                self.assertEqual(event["turn_id"], "turn-1")
                self.assertEqual(event["visible_chars"], 7)
                self.assertEqual(event["duration_ms"], 1.25)
                self.assertNotIn("DO-NOT-PERSIST", json.dumps(event))


if __name__ == "__main__":
    unittest.main()
