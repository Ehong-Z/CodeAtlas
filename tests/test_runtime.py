import unittest
import tempfile
from pathlib import Path

from app.runtime.messages import ProtocolError, checked_messages, decode_arguments, parse_response
from app.runtime.model import FakeModel
from app.harness.runner import run_task
from app.harness.spec import AgentSpec
from app.tools.registry import ReadOnlyToolRegistry


def response(content="模型已结束", calls=None, reason="stop"):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": reason}]}


def call(call_id="call_1", name="read_file", arguments='{}'):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class ProtocolTests(unittest.TestCase):
    def test_rejects_duplicate_keys_and_non_finite_json(self):
        for raw in ('{"path":"a","path":"b"}', '{"value":NaN}', '[]', '{"value":1e999}'):
            with self.subTest(raw=raw), self.assertRaises(ProtocolError):
                decode_arguments(raw)

    def test_rejects_duplicate_call_ids_and_mismatched_finish_reason(self):
        for payload in (response(None, [call(), call()], "tool_calls"), response(None, [call()], "stop"), response("unknown", reason="unknown")):
            with self.subTest(payload=payload), self.assertRaises(ProtocolError):
                parse_response(payload)

    def test_tool_results_must_pair_with_all_calls(self):
        assistant = parse_response(response(None, [call()], "tool_calls"))["message"]
        with self.assertRaises(ProtocolError):
            checked_messages([{"role": "user", "content": "hello"}, assistant])
        history = [{"role": "user", "content": "hello"}, assistant,
                   {"role": "tool", "tool_call_id": "call_1", "content": "denied"}]
        self.assertEqual(checked_messages(history), history)
        with self.assertRaises(ProtocolError):
            checked_messages([*history, assistant])


class HarnessTests(unittest.TestCase):
    def test_stop_never_claims_goal_completed(self):
        result = run_task("修复测试", model=FakeModel([response()]))
        self.assertEqual(result.status, "incomplete")
        self.assertFalse(result.is_complete)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.events[-1]["type"], "run_finished")

    def test_stage0_denies_tools_and_passes_paired_result_back(self):
        model = FakeModel([response(None, [call()], "tool_calls"), response()])
        result = run_task("读取文件", model=model)
        self.assertEqual(result.tool_calls, 1)
        self.assertIn('"status": "denied"', model.requests[1][-1]["content"])
        self.assertEqual(result.status, "incomplete")

    def test_budget_stops_before_second_request(self):
        result = run_task("读取文件", model=FakeModel([response(None, [call()], "tool_calls")]),
                          spec=AgentSpec(max_model_turns=1))
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.model_calls, 1)

    def test_reused_ids_and_oversized_batches_fail_before_dispatch(self):
        model = FakeModel([response(None, [call()], "tool_calls"), response(None, [call()], "tool_calls")])
        self.assertEqual(run_task("读取", model=model).error_code, "protocol_error")
        batch = response(None, [call("one"), call("two")], "tool_calls")
        result = run_task("读取", model=FakeModel([batch]), spec=AgentSpec(max_tool_calls=1))
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(result.tool_calls, 0)

    def test_cancellation_and_model_error_are_explicit(self):
        model = FakeModel([])
        result = run_task("读取", model=model, cancelled=lambda: True)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(model.requests, [])
        result = run_task("读取", model=FakeModel([]))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error_code, "model_error")

    def test_cancellation_after_model_response_skips_tool_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("hello", encoding="utf-8")
            calls = {"count": 0}

            def cancelled():
                calls["count"] += 1
                return calls["count"] >= 2

            model = FakeModel([response(None, [call("call_1", "read_file", '{"path":"README.md"}')], "tool_calls")])
            result = run_task("读取", model=model, tool_registry=ReadOnlyToolRegistry(workspace), cancelled=cancelled)
            self.assertEqual(result.status, "cancelled")
            self.assertEqual(result.tool_calls, 0)
            self.assertFalse(any(event["type"] == "tool_started" for event in result.events))

    def test_running_tool_observes_host_cancellation_and_pairs_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            state = {"cancelled": False}

            class CancellingRegistry(ReadOnlyToolRegistry):
                def _dispatch(self, name, arguments):
                    state["cancelled"] = True
                    self._check_abort()

            model = FakeModel([response(None, [call("one", "list_files"), call("two", "list_files")], "tool_calls")])
            result = run_task("读取", model=model, tool_registry=CancellingRegistry(workspace), cancelled=lambda: state["cancelled"])
            self.assertEqual(result.status, "cancelled")
            self.assertEqual(result.tool_calls, 1)
            checked_messages(result.messages)
            tool_messages = [message for message in result.messages if message["role"] == "tool"]
            self.assertEqual(len(tool_messages), 2)
            self.assertTrue(all('"status": "cancelled"' in message["content"] for message in tool_messages))

    def test_tool_output_budget_stops_dispatch_and_preserves_protocol(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("bounded content", encoding="utf-8")
            model = FakeModel([response(None, [call("one", "read_file", '{"path":"README.md"}'), call("two", "list_files")], "tool_calls")])
            result = run_task("读取", model=model, spec=AgentSpec(max_output_chars=10), tool_registry=ReadOnlyToolRegistry(workspace))
            self.assertEqual(result.status, "budget_exhausted")
            self.assertEqual(result.error_code, "output_budget_exhausted")
            self.assertEqual(result.tool_calls, 1)
            self.assertEqual(result.model_calls, 1)
            checked_messages(result.messages)
            self.assertNotIn("bounded content", str(result.messages))

    def test_stage1_read_result_reaches_next_model_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "README.md").write_text("hello from workspace", encoding="utf-8")
            model = FakeModel([response(None, [call("one", "read_file", '{"path":"README.md"}')], "tool_calls"), response()])
            result = run_task("读取", model=model, tool_registry=ReadOnlyToolRegistry(workspace))
            self.assertEqual(result.status, "incomplete")
            self.assertEqual(result.tool_calls, 1)
            self.assertEqual(result.model_calls, 2)
            self.assertIn("hello from workspace", model.requests[1][-1]["content"])
            checked_messages(result.messages)

    def test_output_budget_is_shared_across_tool_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            class SmallRegistry(ReadOnlyToolRegistry):
                def _dispatch(self, name, arguments):
                    return {"status": "ok", "content": "hello"}

            model = FakeModel([response(None, [call("one", "list_files"), call("two", "list_files"), call("three", "list_files")], "tool_calls")])
            result = run_task("读取", model=model, spec=AgentSpec(max_output_chars=50), tool_registry=SmallRegistry(directory))
            self.assertEqual(result.status, "budget_exhausted")
            self.assertEqual(result.tool_calls, 2)
            self.assertEqual(result.model_calls, 1)
            checked_messages(result.messages)


if __name__ == "__main__":
    unittest.main()
