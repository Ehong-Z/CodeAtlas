import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.execution.gate import ExecutionGate
from app.agent.spec import AgentSpec
from app.policy.authorization import AuthorizationContext
from app.agent.chat import ChatRunner
from app.agent.task_metrics import turn_metrics
from app.models.messages import checked_messages
from tests.fake_model import FakeModel
from app.models.model import ModelError
from app.tools.chat import ChatToolRegistry
from app.tools.filesystem import read_file
from app.tools.registry import ReadOnlyToolRegistry
from tests.test_coding_workflow import FixtureBackend


def response(content="回复", calls=None, reason="stop"):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": reason}]}


def call(name="read_file", arguments='{"path":"README.md"}'):
    return {"id": "call_one", "type": "function", "function": {"name": name, "arguments": arguments}}


class ChatRuntimeTests(unittest.TestCase):
    def test_scope_denial_stops_before_batched_writes_tests_and_next_model_call(self):
        attempts = [("read_file", {"path": "outside.py"}), ("list_files", {}),
                    ("search_text", {"query": "value"}), ("rules", {}), ("git_diff", {})]
        for name, arguments in attempts:
            with self.subTest(tool=name), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                target = workspace / "module.py"
                original = b"value = 1\n"
                target.write_bytes(original)
                backend = FixtureBackend([0])
                gate = ExecutionGate(AuthorizationContext("user", "scope-stop", str(workspace),
                    capabilities=frozenset({"apply_patch", "run_tests"})), backend)
                self.addCleanup(gate.close)
                registry = ChatToolRegistry(gate)
                patch_call = call("propose_patch", json.dumps({"changes": [{"path": "module.py",
                    "base_sha256": hashlib.sha256(original).hexdigest(), "content": "value = 2\n"}]}))
                patch_call["id"] = "patch_after_denial"
                test_call = call("run_tests", json.dumps({"paths": ["module.py"], "start_directory": "."}))
                test_call["id"] = "test_after_denial"
                first = response(None, [call(name, json.dumps(arguments)), patch_call, test_call], "tool_calls")
                first["usage"] = {"prompt_tokens": 17, "completion_tokens": 9}
                model = FakeModel([first, response("must not continue")])
                approvals = []
                runner = ChatRunner(model=model, workspace=workspace, tool_registry=registry,
                    approval_handler=lambda preview: approvals.append(preview) or True)
                with registry.restrict_tools({name, "propose_patch", "run_tests"},
                                             lambda tool, args: tool != name):
                    result = runner.ask("Inspect and fix")
                self.assertEqual((result.status, result.error_code), ("denied", "plan_scope_denied"))
                self.assertEqual((result.model_calls, result.tool_calls), (1, 1))
                self.assertEqual(len(model.requests), 1)
                self.assertEqual(approvals, [])
                self.assertEqual(backend.calls, 0)
                self.assertEqual(target.read_bytes(), original)
                self.assertEqual(gate.evidence(), [])
                replies = [json.loads(item["content"]) for item in runner.messages if item["role"] == "tool"]
                self.assertEqual(replies[0]["error"]["code"], "plan_scope_denied")
                self.assertEqual([item["status"] for item in replies[1:]], ["deferred", "deferred"])
                finished = [event for event in result.events if event["type"] == "tool_finished"]
                self.assertEqual(len(finished), 1)
                self.assertEqual(finished[0]["error_code"], "plan_scope_denied")
                self.assertEqual(turn_metrics(result)["input_tokens"], 17)
                self.assertEqual(turn_metrics(result)["output_tokens"], 9)
                self.assertEqual(result.events[-1]["error_code"], "plan_scope_denied")
                checked_messages(runner.messages)

    def test_transport_diagnostic_reaches_model_finished_without_private_text(self):
        class FailingModel:
            def complete(self, messages, tools=None):
                raise ModelError("network_error: private-secret", diagnostic={"phase": "open", "category": "dns"})

        result = ChatRunner(model=FailingModel(), workspace=".").ask("hello")
        event = next(event for event in result.events if event["type"] == "model_finished")
        self.assertEqual(event["transport_diagnostic"], {"phase": "open", "category": "dns"})
        self.assertEqual(result.error_code, "network_error")
        self.assertNotIn("private-secret", str(result.events))

    def test_large_tool_result_uses_remaining_budget_and_allows_final_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("x" * 4000, encoding="utf-8")
            model = FakeModel([response("reading", [call()], "tool_calls"), response("done")])
            runner = ChatRunner(model=model, workspace=workspace,
                                spec=AgentSpec(max_output_chars=1000),
                                tool_registry=ReadOnlyToolRegistry(workspace))
            result = runner.ask("read")
        self.assertEqual(result.answer, "done")
        self.assertLessEqual(result.output_chars, 1000)
        projected = json.loads(model.requests[1][-1]["content"])
        self.assertTrue(projected["truncated"])
        self.assertEqual(projected["status"], "ok")
        self.assertLess(len(model.requests[1][-1]["content"]), 500)
        checked_messages(runner.messages)

    def test_nonstream_output_budget_retains_usage_without_dispatching_tools(self):
        class NonStreamingModel(FakeModel):
            stream = None

        for usage, complete in (({"prompt_tokens": 23, "completion_tokens": 17}, True), (None, False)):
            with self.subTest(usage=usage):
                reply = response("rejected content", [call()], "tool_calls")
                if usage is not None:
                    reply["usage"] = usage
                model = NonStreamingModel([reply])
                runner = ChatRunner(model=model, workspace=".", spec=AgentSpec(max_output_chars=4))
                result = runner.ask("hello")
                self.assertEqual(result.status, "budget_exhausted")
                self.assertEqual(result.error_code, "output_budget_exhausted")
                self.assertEqual(result.tool_calls, 0)
                self.assertEqual(len(model.requests), 1)
                self.assertFalse(any(message["role"] == "assistant" for message in runner.messages))
                finished = [event for event in result.events if event["type"] == "model_finished"]
                self.assertEqual(len(finished), 1)
                metrics = turn_metrics(result)
                self.assertEqual(metrics["complete"], complete)
                self.assertEqual(metrics["input_tokens"], 23 if complete else 0)
                self.assertEqual(metrics["output_tokens"], 17 if complete else 0)
                checked_messages(runner.messages)

    def test_stream_output_budget_stops_and_closes_the_model(self):
        closed = []

        class StreamingModel:
            def stream(self, messages, tools=None):
                try:
                    yield {"type": "delta", "text": "too much output"}
                    raise AssertionError("output budget must stop iteration")
                finally:
                    closed.append(True)

        runner = ChatRunner(model=StreamingModel(), workspace=".", spec=AgentSpec(max_output_chars=4))
        result = runner.ask("hello")
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.error_code, "output_budget_exhausted")
        self.assertEqual(closed, [True])
        self.assertFalse(any(event["type"] == "model_delta" for event in result.events))

    def test_stream_cancellation_closes_without_delivering_another_delta(self):
        state = {"cancelled": False, "closed": False}

        class StreamingModel:
            def stream(self, messages, tools=None):
                try:
                    yield {"type": "delta", "text": "first"}
                    state["cancelled"] = True
                    yield {"type": "delta", "text": "must not appear"}
                    yield {"type": "done", "finish_reason": "stop"}
                finally:
                    state["closed"] = True

        runner = ChatRunner(model=StreamingModel(), workspace=".")
        result = runner.ask("hello", cancelled=lambda: state["cancelled"])
        self.assertEqual(result.status, "cancelled")
        self.assertTrue(state["closed"])
        self.assertNotIn("must not appear", str(result.events))

    def test_provider_errors_keep_a_stable_code_without_provider_text(self):
        class FailingModel:
            def complete(self, messages, tools=None):
                raise ModelError("authentication_error: confidential provider detail")

        result = ChatRunner(model=FailingModel(), workspace=".").ask("hello")
        self.assertEqual(result.error_code, "authentication_error")
        self.assertNotIn("confidential provider detail", str(result.events))

    def test_delta_is_delivered_before_stream_finishes(self):
        observed = []

        class StreamingModel:
            def stream(self, messages, tools=None):
                yield {"type": "delta", "text": "first"}
                self.assert_observed = any(event.get("type") == "model_delta" for event in observed)
                yield {"type": "delta", "text": "second"}
                yield {"type": "done", "finish_reason": "stop"}

        model = StreamingModel()
        runner = ChatRunner(model=model, workspace=".", on_event=observed.append)
        result = runner.ask("hello")
        self.assertTrue(model.assert_observed)
        self.assertEqual(result.answer, "firstsecond")

    def test_read_only_tool_result_is_paired_and_reaches_model(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("fixture", encoding="utf-8")
            model = FakeModel([response(None, [call()], "tool_calls"), response("读到了")])
            runner = ChatRunner(model=model, workspace=workspace, tool_registry=ReadOnlyToolRegistry(workspace))
            result = runner.ask("读取 README")
        self.assertEqual(result.answer, "读到了")
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(result.model_calls, 2)
        self.assertIn("fixture", model.requests[1][-1]["content"])
        checked_messages(runner.messages)

    def test_cancellation_during_file_read_stops_tool_and_restores_callback(self):
        state = {"cancelled": False}

        def interrupted_read(*arguments, **options):
            state["cancelled"] = True
            return read_file(*arguments, **options)

        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("must not be read", encoding="utf-8")
            registry = ReadOnlyToolRegistry(workspace)
            original_cancelled = registry.cancelled
            model = FakeModel([response(None, [call()], "tool_calls")])
            runner = ChatRunner(model=model, workspace=workspace, tool_registry=registry)
            with patch("app.tools.registry.read_file", side_effect=interrupted_read):
                result = runner.ask("读取 README", cancelled=lambda: state["cancelled"])
            self.assertIs(registry.cancelled, original_cancelled)
        finished = next(event for event in result.events if event["type"] == "tool_finished")
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(finished["status"], "cancelled")
        self.assertNotIn("must not be read", runner.messages[-1]["content"])
        checked_messages(runner.messages)

    def test_cancellation_during_approval_prevents_patch_and_tests(self):
        for tool_name in ("propose_patch", "run_tests"):
            with self.subTest(tool_name=tool_name), tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                target = workspace / "module.py"
                target.write_bytes(b"value = 1\n")
                (workspace / "tests").mkdir()
                (workspace / "tests" / "test_example.py").write_bytes(b"")
                backend = FixtureBackend([0])
                context = AuthorizationContext("user", "chat-cancellation", str(workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
                gate = ExecutionGate(context, backend)
                self.addCleanup(gate.close)
                registry = ChatToolRegistry(gate)
                original_registry_cancelled, original_gate_cancelled = registry.cancelled, gate.cancelled
                state = {"cancelled": False}

                def approve(preview):
                    state["cancelled"] = True
                    return True

                arguments = {"paths": ["module.py", "tests"]}
                if tool_name == "propose_patch":
                    arguments = {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}
                model = FakeModel([response(None, [call(tool_name, json.dumps(arguments))], "tool_calls"), response()])
                runner = ChatRunner(model=model, workspace=workspace, tool_registry=registry, approval_handler=approve)
                result = runner.ask("修改并测试", cancelled=lambda: state["cancelled"])
                self.assertEqual(result.status, "cancelled")
                self.assertEqual(result.error_code, "cancelled")
                self.assertEqual(target.read_bytes(), b"value = 1\n")
                self.assertEqual(backend.calls, 0)
                self.assertIs(registry.cancelled, original_registry_cancelled)
                self.assertIs(gate.cancelled, original_gate_cancelled)
                checked_messages(runner.messages)

    def test_tool_budget_preserves_valid_history(self):
        model = FakeModel([response(None, [call()], "tool_calls")])
        runner = ChatRunner(model=model, workspace=".", spec=AgentSpec(max_model_turns=1))
        result = runner.ask("读取")
        self.assertEqual(result.status, "budget_exhausted")
        checked_messages(runner.messages)

    def test_tool_events_include_safe_summary_and_timing(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("fixture", encoding="utf-8")
            model = FakeModel([response(None, [call()], "tool_calls"), response("done")])
            runner = ChatRunner(model=model, workspace=workspace, tool_registry=ReadOnlyToolRegistry(workspace))
            result = runner.ask("read")
        started = next(event for event in result.events if event["type"] == "tool_started")
        finished = next(event for event in result.events if event["type"] == "tool_finished")
        self.assertEqual(started["argument_keys"], ["path"])
        self.assertNotIn("fixture", started)
        self.assertIsInstance(finished["elapsed_ms"], float)
        self.assertGreaterEqual(finished["result_chars"], 1)


if __name__ == "__main__":
    unittest.main()
