import copy
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError

from app.runtime.chat import ChatRunner
from app.harness.persistence import SQLiteStore
from app.runtime.conversation import ChatConversation
from app.runtime.messages import parse_response
from app.runtime.model import ModelError, ModelConfigurationError, OpenAICompatibleModel
from app.tools.registry import ReadOnlyToolRegistry
from tests.test_model_adapter import ResponseDouble, RaisingResponse


USER = [{"role": "user", "content": "hello"}]
REASONING = {"id": "rs_fixture", "type": "reasoning", "summary": [], "encrypted_content": "opaque-reasoning"}
CALL = {"type": "function_call", "id": "fc_fixture", "call_id": "call_fixture", "name": "read_file", "arguments": '{"path":"README.md"}', "status": "completed"}


def output_message(text="hello"):
    return {"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}


def response(output=None, **fields):
    return {"id": "resp_fixture", "object": "response", "status": "completed", "output": [output_message()] if output is None else output,
            "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}, **fields}


def sse(*events):
    return [line for event in events for line in (b"event: " + event["type"].encode() + b"\n", b"data: " + json.dumps(event).encode() + b"\n", b"\n")]


class ResponsesModelTests(unittest.TestCase):
    def adapter(self, response_double=None, **options):
        self.assertIsNotNone(importlib.util.find_spec("app.runtime.responses_model"), "Responses adapter must exist")
        cls = importlib.import_module("app.runtime.responses_model").OpenAIResponsesModel
        self.assertTrue(issubclass(cls, OpenAICompatibleModel))
        requests = []
        def opener(request, timeout):
            requests.append((request, timeout))
            return response_double or ResponseDouble(json.dumps(response()).encode())
        return cls("https://fixture.test/v1/responses", "fixture-model", opener=opener, api_key="", **options), requests

    def test_complete_normalizes_text_and_sends_stateless_typed_input(self):
        model, requests = self.adapter(reasoning_effort="low")
        result = parse_response(model.complete(USER, max_tokens=20))
        self.assertEqual(result["message"]["content"], "hello")
        self.assertEqual(result["usage"]["prompt_tokens"], 7)
        self.assertEqual(result["message"]["provider_state"]["protocol"], "openai_responses")
        payload = json.loads(requests[0][0].data)
        self.assertFalse(payload["store"])
        self.assertEqual(payload["reasoning"], {"effort": "low"})
        self.assertEqual(payload["input"], [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]}])
        self.assertEqual(payload["max_output_tokens"], 20)
        self.assertNotIn("messages", payload)
        self.assertNotIn("previous_response_id", payload)

    def test_tools_are_flattened_without_mutating_registry_schema(self):
        schema = {"name": "read_file", "description": "Read", "parameters": {"type": "object", "properties": {}}}
        original = copy.deepcopy(schema)
        for tool in (schema, {"type": "function", "function": schema}):
            with self.subTest(wrapped="function" in tool):
                model, requests = self.adapter()
                model.complete(USER, [tool])
                self.assertEqual(json.loads(requests[0][0].data)["tools"], [{"type": "function", **schema}])
        self.assertEqual(schema, original)

    def test_reasoning_and_call_items_replay_exactly_before_typed_tool_output(self):
        first = response([REASONING, CALL])
        model, requests = self.adapter(ResponseDouble(json.dumps(first).encode()))
        assistant = parse_response(model.complete(USER))["message"]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_fixture")
        history = [*USER, assistant, {"role": "tool", "tool_call_id": "call_fixture", "content": '{"status":"success"}'}]
        model.complete(history)
        payload = json.loads(requests[1][0].data)
        self.assertEqual(payload["input"][1:3], [REASONING, CALL])
        self.assertEqual(payload["input"][3], {"type": "function_call_output", "call_id": "call_fixture", "output": '{"status":"success"}'})
        self.assertEqual(sum(item.get("type") == "function_call" for item in payload["input"]), 1)

    def test_other_protocol_state_is_not_forwarded(self):
        history = [*USER, {"role": "assistant", "content": "past", "provider_state": {"protocol": "gemini", "data": {"parts": [{"thoughtSignature": "foreign-state"}]}}}, {"role": "user", "content": "next"}]
        model, requests = self.adapter()
        model.complete(history)
        self.assertNotIn("foreign-state", requests[0][0].data.decode())
        self.assertNotIn("provider_state", requests[0][0].data.decode())

    def test_streams_text_immediately_and_retains_terminal_state(self):
        wire = ResponseDouble(lines=sse(
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "he"},
            {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "llo"},
            {"type": "response.completed", "response": response()}))
        model, _ = self.adapter(wire)
        stream = model.stream(USER)
        self.assertEqual(next(stream), {"type": "delta", "text": "he"})
        self.assertFalse(wire.closed)
        tail = list(stream)
        self.assertEqual(tail[0], {"type": "delta", "text": "llo"})
        self.assertEqual(tail[-1]["provider_state"]["data"]["output"], [output_message()])
        self.assertEqual(tail[-1]["finish_reason"], "stop")
        self.assertTrue(wire.closed)

    def test_streamed_tool_fragments_use_compact_indices_and_no_duplicate_arguments(self):
        wire = ResponseDouble(lines=sse(
            {"type": "response.output_item.added", "output_index": 12, "item": {**CALL, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 12, "item_id": CALL["id"], "delta": '{"path":'},
            {"type": "response.function_call_arguments.delta", "output_index": 12, "item_id": CALL["id"], "delta": '"README.md"}'},
            {"type": "response.output_item.done", "output_index": 12, "item": CALL},
            {"type": "response.completed", "response": response([REASONING, CALL])}))
        model, _ = self.adapter(wire)
        events = list(model.stream(USER))
        calls = [event for event in events if event["type"] == "tool_call_delta"]
        self.assertEqual({event["index"] for event in calls}, {0})
        self.assertEqual("".join(event.get("function", {}).get("arguments", "") for event in calls), CALL["arguments"])
        self.assertEqual(events[-1]["finish_reason"], "tool_calls")
        self.assertEqual(events[-1]["provider_state"]["data"]["output"], [REASONING, CALL])
        self.assertNotIn("opaque-reasoning", json.dumps(events[:-1]))

    def test_terminal_only_stream_falls_back_to_complete_text_and_calls(self):
        for output in ([output_message()], [REASONING, CALL]):
            with self.subTest(tool=output[-1]["type"]):
                wire = ResponseDouble(lines=sse({"type": "response.completed", "response": response(output)}))
                model, _ = self.adapter(wire)
                events = list(model.stream(USER))
                self.assertIn(events[0]["type"], {"delta", "tool_call_delta"})
                self.assertEqual(events[-1]["type"], "done")

    def test_incomplete_text_is_truncated_and_partial_tools_never_execute(self):
        wire = ResponseDouble(json.dumps(response(status="incomplete", incomplete_details={"reason": "max_output_tokens"})).encode())
        model, _ = self.adapter(wire)
        self.assertEqual(parse_response(model.complete(USER))["finish_reason"], "length")
        wire = ResponseDouble(json.dumps(response([CALL], status="incomplete", incomplete_details={"reason": "max_output_tokens"})).encode())
        model, _ = self.adapter(wire)
        with self.assertRaises(ModelError):
            model.complete(USER)
        self.assertTrue(wire.closed)

    def test_malformed_output_and_streams_fail_and_close_without_provider_details(self):
        cases = [ResponseDouble(b"not-json"), ResponseDouble(json.dumps(response(output=[{"type": "unknown"}])).encode()),
                 ResponseDouble(lines=[b"data: private-not-json\n\n"]),
                 ResponseDouble(lines=sse({"type": "response.output_text.delta", "delta": 4})),
                 ResponseDouble(lines=sse({"type": "response.failed", "response": {"error": {"message": "private-provider-detail"}}})),
                 ResponseDouble(lines=sse({"type": "response.output_text.delta", "delta": "unfinished"}))]
        for index, wire in enumerate(cases):
            with self.subTest(index=index):
                model, _ = self.adapter(wire)
                with self.assertRaises(ModelError) as raised:
                    list(model.stream(USER)) if index >= 2 else model.complete(USER)
                self.assertNotIn("private", str(raised.exception))
                self.assertTrue(wire.closed)

    def test_timeouts_oversize_and_early_stream_close_release_response(self):
        for streaming in (False, True):
            wire = RaisingResponse()
            model, _ = self.adapter(wire)
            with self.assertRaises(ModelError) as raised:
                list(model.stream(USER)) if streaming else model.complete(USER)
            self.assertEqual(raised.exception.code, "timeout")
            self.assertTrue(wire.closed)
        for streaming in (False, True):
            wire = ResponseDouble(b"x" * (4 * 1024 * 1024 + 1), lines=[b"data: " + b"x" * (600 * 1024)])
            model, _ = self.adapter(wire)
            with self.assertRaises(ModelError) as raised:
                list(model.stream(USER)) if streaming else model.complete(USER)
            self.assertEqual(raised.exception.code, "response_too_large")
            self.assertTrue(wire.closed)
        wire = ResponseDouble(lines=sse({"type": "response.output_text.delta", "delta": "hello"}))
        model, _ = self.adapter(wire)
        stream = model.stream(USER)
        next(stream)
        stream.close()
        self.assertTrue(wire.closed)

    def test_oversized_provider_state_and_mismatched_stream_are_rejected(self):
        for streaming, payload in ((False, response([{**REASONING, "encrypted_content": "x" * (256 * 1024)}, output_message()])),
                                   (True, response())):
            wire = ResponseDouble(json.dumps(payload).encode(), lines=sse({"type": "response.output_text.delta", "delta": "wrong"}, {"type": "response.completed", "response": payload}))
            model, _ = self.adapter(wire)
            with self.assertRaises(ModelError):
                list(model.stream(USER)) if streaming else model.complete(USER)
            self.assertTrue(wire.closed)

    def test_real_runner_tool_round_and_reopened_sqlite_replay_opaque_state(self):
        model, _ = self.adapter()
        requests, wires = [], []
        outputs = [[REASONING, CALL], [output_message("read complete")], [output_message("resumed")]]
        def opener(request, timeout):
            requests.append(json.loads(request.data))
            wire = ResponseDouble(lines=sse({"type": "response.completed", "response": response(outputs.pop(0))}))
            wires.append(wire)
            return wire
        model._opener = opener
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "README.md").write_text("actual fixture text", encoding="utf-8")
            runner = ChatRunner(model=model, workspace=workspace, tool_registry=ReadOnlyToolRegistry(workspace))
            result = runner.ask("read the fixture")
            self.assertEqual(result.answer, "read complete")
            self.assertEqual(result.tool_calls, 1)
            self.assertEqual(result.model_calls, 2)
            self.assertIn(REASONING, requests[1]["input"])
            tool_output = next(item for item in requests[1]["input"] if item["type"] == "function_call_output")
            self.assertIn("actual fixture text", tool_output["output"])
            with SQLiteStore(root / "state", workspace=workspace) as store:
                conversation = ChatConversation(store=store, workspace=workspace)
                conversation.save(messages=runner.messages, turns=1)
                session_id = conversation.session_id
            with SQLiteStore(root / "state", workspace=workspace) as store:
                restored = ChatConversation(store=store, workspace=workspace, session_id=session_id)
                resumed = ChatRunner(model=model, workspace=workspace)
                resumed.restore_history(restored.messages)
                self.assertEqual(resumed.ask("continue").answer, "resumed")
            replayed = [item for item in requests[2]["input"] if item["type"] in {"reasoning", "function_call"}]
            self.assertEqual(replayed[0], REASONING)
            self.assertEqual({key: value for key, value in replayed[1].items() if key != "arguments"}, {key: value for key, value in CALL.items() if key != "arguments"})
            self.assertEqual(json.loads(replayed[1]["arguments"]), {"path": "README.md"})
            self.assertNotIn("opaque-reasoning", json.dumps(result.events))
            self.assertTrue(all(wire.closed for wire in wires))

    def test_invalid_settings_and_http_errors_remain_sanitized(self):
        for tools, tokens in (({}, None), ([{"type": "browser"}], None), ([{"name": "invalid"}], None), (None, True), (None, 0)):
            with self.subTest(tokens=tokens, tools=tools):
                model, requests = self.adapter()
                with self.assertRaises(ModelConfigurationError):
                    model.complete(USER, tools, max_tokens=tokens)
                self.assertEqual(requests, [])
        model, _ = self.adapter()
        def reject(request, timeout):
            raise HTTPError(request.full_url, 401, "fixture-private-credential", {}, None)
        model._opener = reject
        with self.assertRaises(ModelError) as raised:
            model.complete(USER)
        self.assertEqual(raised.exception.code, "authentication_error")
        self.assertNotIn("fixture-private-credential", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
