import copy
import io
import json
import unittest
from urllib.error import HTTPError, URLError

from app.runtime.messages import checked_messages, parse_response
from app.runtime.model import ModelConfigurationError, ModelError
from app.runtime.native_models import AnthropicMessagesModel, GeminiModel


MESSAGES = [{"role": "system", "content": "Be helpful"}, {"role": "user", "content": "Read main.py"}]
TOOLS = [{"name": "read_file", "description": "Read source", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}}]
KEY = "fixture-native-key-882341"


class Response(io.BytesIO):
    pass


def anthropic(content=None, reason="end_turn"):
    return {"id": "msg_fixture", "type": "message", "role": "assistant", "model": "claude-sonnet-4-6", "content": content if content is not None else [{"type": "text", "text": "hello"}], "stop_reason": reason, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5}}


def gemini(parts=None, reason="STOP"):
    return {"candidates": [{"content": {"role": "model", "parts": parts if parts is not None else [{"text": "hello"}]}, "finishReason": reason, "index": 0}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}, "modelVersion": "gemini-3.1-pro-preview"}


def sse(events):
    return b"".join(("data: " + json.dumps(event) + "\n\n").encode() for event in events)


def anthropic_events(blocks, reason="end_turn"):
    events = [{"type": "message_start", "message": anthropic([], None)}]
    for index, (block, deltas) in enumerate(blocks):
        events.append({"type": "content_block_start", "index": index, "content_block": block})
        for delta in deltas:
            events.append({"type": "content_block_delta", "index": index, "delta": delta})
        events.append({"type": "content_block_stop", "index": index})
    events.extend([{"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 5}}, {"type": "message_stop"}])
    return events


class NativeModelsTests(unittest.TestCase):
    def adapter(self, cls, payload=None, *, raw=None, **options):
        response = Response(raw if raw is not None else json.dumps(payload).encode())
        captured = []

        def opener(request, timeout):
            captured.append((request, timeout))
            return response

        endpoint = "https://api.anthropic.com/v1/messages" if cls is AnthropicMessagesModel else "https://generativelanguage.googleapis.com/v1beta"
        name = "claude-sonnet-4-6" if cls is AnthropicMessagesModel else "gemini-3.1-pro-preview"
        model = cls(endpoint, name, api_key=KEY, opener=opener, **options)
        return model, response, captured

    def test_anthropic_complete_sends_native_messages_and_tools(self):
        original = copy.deepcopy(MESSAGES)
        model, response, requests = self.adapter(AnthropicMessagesModel, anthropic(), timeout_seconds=7)
        result = parse_response(model.complete(MESSAGES, TOOLS, max_tokens=1024))
        request, timeout = requests[0]
        body = json.loads(request.data)
        self.assertEqual(result["message"]["content"], "hello")
        self.assertEqual(request.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(request.get_header("X-api-key"), KEY)
        self.assertEqual(request.get_header("Anthropic-version"), "2023-06-01")
        self.assertEqual(body["system"], "Be helpful")
        self.assertEqual(body["messages"], [{"role": "user", "content": [{"type": "text", "text": "Read main.py"}]}])
        self.assertEqual(body["tools"][0]["input_schema"], TOOLS[0]["parameters"])
        self.assertEqual(body["max_tokens"], 1024)
        self.assertNotIn("thinking", body)
        self.assertEqual(timeout, 7)
        self.assertEqual(MESSAGES, original)
        self.assertTrue(response.closed)

    def test_gemini_complete_sends_native_system_tools_and_header_key(self):
        model, response, requests = self.adapter(GeminiModel, gemini())
        result = parse_response(model.complete(MESSAGES, TOOLS, max_tokens=1234))
        request = requests[0][0]
        body = json.loads(request.data)
        self.assertEqual(result["message"]["content"], "hello")
        self.assertEqual(request.full_url, "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-pro-preview:generateContent")
        self.assertEqual(request.get_header("X-goog-api-key"), KEY)
        self.assertNotIn(KEY, request.full_url)
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "Be helpful"}]})
        self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": "Read main.py"}]}])
        self.assertEqual(body["tools"][0]["functionDeclarations"][0]["name"], "read_file")
        self.assertEqual(body["generationConfig"], {"maxOutputTokens": 1234})
        self.assertTrue(response.closed)

    def test_anthropic_thinking_and_signature_round_trip_before_tool_result(self):
        blocks = [{"type": "thinking", "thinking": "hidden private reasoning", "signature": "sig_anthropic_1"}, {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "main.py"}}]
        model, _, _ = self.adapter(AnthropicMessagesModel, anthropic(blocks, "tool_use"))
        message = parse_response(model.complete(MESSAGES, TOOLS))["message"]
        self.assertIsNone(message["content"])
        self.assertEqual(message["provider_state"], {"protocol": "anthropic_messages", "data": {"content": blocks}})
        history = checked_messages([*MESSAGES, message, {"role": "tool", "tool_call_id": "toolu_1", "content": '{"text":"source"}'}])
        next_model, _, requests = self.adapter(AnthropicMessagesModel, anthropic())
        next_model.complete(history, TOOLS)
        sent = json.loads(requests[0][0].data)
        self.assertEqual(sent["messages"][1]["content"], blocks)
        self.assertEqual(sent["messages"][2], {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"text":"source"}'}]})

    def test_gemini_parallel_tools_preserve_part_order_and_signature(self):
        parts = [{"text": "hidden", "thought": True}, {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "sig_first"}, {"functionCall": {"name": "read_file", "args": {"path": "b.py"}}}]
        model, _, _ = self.adapter(GeminiModel, gemini(parts))
        message = parse_response(model.complete(MESSAGES, TOOLS))["message"]
        self.assertIsNone(message["content"])
        self.assertEqual(message["provider_state"], {"protocol": "gemini", "data": {"parts": parts}})
        results = [{"role": "tool", "tool_call_id": call["id"], "content": "source " + str(index)} for index, call in enumerate(message["tool_calls"])]
        history = checked_messages([*MESSAGES, message, *results])
        next_model, _, requests = self.adapter(GeminiModel, gemini())
        next_model.complete(history, TOOLS)
        body = json.loads(requests[0][0].data)
        self.assertEqual(body["contents"][1], {"role": "model", "parts": parts})
        self.assertEqual(body["contents"][2]["parts"], [{"functionResponse": {"name": "read_file", "response": {"result": "source 0"}}}, {"functionResponse": {"name": "read_file", "response": {"result": "source 1"}}}])

    def test_anthropic_stream_yields_text_incrementally(self):
        events = anthropic_events([({"type": "text", "text": ""}, [{"type": "text_delta", "text": "hel"}, {"type": "text_delta", "text": "lo"}])])
        model, response, requests = self.adapter(AnthropicMessagesModel, raw=sse(events))
        stream = model.stream(MESSAGES)
        self.assertEqual(next(stream), {"type": "delta", "text": "hel"})
        self.assertFalse(response.closed)
        rest = list(stream)
        self.assertEqual(rest[0], {"type": "delta", "text": "lo"})
        self.assertEqual(rest[-1]["finish_reason"], "stop")
        self.assertTrue(json.loads(requests[0][0].data)["stream"])
        self.assertTrue(response.closed)

    def test_anthropic_stream_accumulates_thinking_signature_and_json_fragments(self):
        blocks = [({"type": "thinking", "thinking": "", "signature": ""}, [{"type": "thinking_delta", "thinking": "hidden"}, {"type": "signature_delta", "signature": "sig_"}, {"type": "signature_delta", "signature": "fixture"}]), ({"type": "tool_use", "id": "toolu_stream", "name": "read_file", "input": {}}, [{"type": "input_json_delta", "partial_json": '{"path":'}, {"type": "input_json_delta", "partial_json": '"main.py"}'}])]
        model, response, _ = self.adapter(AnthropicMessagesModel, raw=sse(anthropic_events(blocks, "tool_use")))
        events = list(model.stream(MESSAGES, TOOLS))
        self.assertFalse(any(event["type"] == "delta" for event in events))
        self.assertEqual(events[0]["id"], "toolu_stream")
        self.assertEqual("".join(event.get("function", {}).get("arguments", "") for event in events), '{"path":"main.py"}')
        self.assertEqual(events[-1]["provider_state"]["data"]["content"][0], {"type": "thinking", "thinking": "hidden", "signature": "sig_fixture"})
        self.assertEqual(events[-1]["finish_reason"], "tool_calls")
        self.assertTrue(response.closed)

    def test_gemini_stream_keeps_thoughts_hidden_and_signatures_for_replay(self):
        chunks = [gemini([{"text": "hidden", "thought": True}], None), gemini([{"text": "hel"}], None), gemini([{"text": "lo"}, {"text": "", "thoughtSignature": "sig_tail"}])]
        model, response, requests = self.adapter(GeminiModel, raw=sse(chunks))
        stream = model.stream(MESSAGES)
        self.assertEqual(next(stream), {"type": "delta", "text": "hel"})
        self.assertFalse(response.closed)
        events = list(stream)
        self.assertEqual(events[0], {"type": "delta", "text": "lo"})
        self.assertEqual(events[-1]["finish_reason"], "stop")
        self.assertEqual(events[-1]["provider_state"]["data"]["parts"][-1], {"text": "", "thoughtSignature": "sig_tail"})
        self.assertTrue(requests[0][0].full_url.endswith(":streamGenerateContent?alt=sse"))
        self.assertTrue(response.closed)

    def test_gemini_stream_function_call_id_matches_complete_history_state(self):
        parts = [{"functionCall": {"id": "native_7", "name": "read_file", "args": {"path": "main.py"}}, "thoughtSignature": "sig_tool"}]
        model, _, _ = self.adapter(GeminiModel, raw=sse([gemini(parts)]))
        events = list(model.stream(MESSAGES, TOOLS))
        self.assertEqual(events[0]["id"], "native_7")
        self.assertEqual(events[0]["function"], {"name": "read_file", "arguments": '{"path":"main.py"}'})
        self.assertEqual(events[-1]["finish_reason"], "tool_calls")
        self.assertEqual(events[-1]["provider_state"]["data"]["parts"], parts)

    def test_other_protocol_provider_state_is_not_forwarded(self):
        foreign = {"role": "assistant", "content": "prior", "provider_state": {"protocol": "openai_responses", "data": {"private": "foreign-marker"}}}
        for cls, payload in ((AnthropicMessagesModel, anthropic()), (GeminiModel, gemini())):
            with self.subTest(protocol=cls.__name__):
                model, _, requests = self.adapter(cls, payload)
                model.complete([*MESSAGES, foreign, {"role": "user", "content": "continue"}])
                self.assertNotIn("foreign-marker", requests[0][0].data.decode())

    def test_native_reasoning_maps_supported_options_and_omits_defaults(self):
        model, _, requests = self.adapter(AnthropicMessagesModel, anthropic(), reasoning_effort="high")
        model.complete(MESSAGES)
        body = json.loads(requests[0][0].data)
        self.assertEqual(body["thinking"], {"type": "adaptive"})
        self.assertEqual(body["output_config"], {"effort": "high"})
        model, _, requests = self.adapter(AnthropicMessagesModel, anthropic(), reasoning_effort="none")
        model.complete(MESSAGES)
        self.assertEqual(json.loads(requests[0][0].data)["thinking"], {"type": "disabled"})
        model, _, requests = self.adapter(GeminiModel, gemini(), reasoning_effort="medium")
        model.complete(MESSAGES)
        self.assertEqual(json.loads(requests[0][0].data)["generationConfig"], {"thinkingConfig": {"thinkingLevel": "medium"}})

    def test_unsupported_reasoning_is_configuration_error_before_request(self):
        for cls, effort in ((AnthropicMessagesModel, "minimal"), (AnthropicMessagesModel, "ultra"), (GeminiModel, "none"), (GeminiModel, "xhigh"), (GeminiModel, "max")):
            with self.subTest(protocol=cls.__name__, effort=effort):
                with self.assertRaises(ModelConfigurationError):
                    model, _, _ = self.adapter(cls, anthropic() if cls is AnthropicMessagesModel else gemini(), reasoning_effort=effort)
                    model.complete(MESSAGES)

    def test_legacy_gemini_budget_mapping_and_unsupported_model(self):
        captures = []

        def opener(request, timeout):
            captures.append(json.loads(request.data))
            return Response(json.dumps(gemini()).encode())

        model = GeminiModel("https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash", reasoning_effort="none", api_key="", opener=opener)
        model.complete(MESSAGES)
        self.assertEqual(captures[0]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})
        with self.assertRaises(ModelConfigurationError):
            GeminiModel("https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-pro", reasoning_effort="none")
        with self.assertRaises(ModelConfigurationError):
            GeminiModel("https://generativelanguage.googleapis.com/v1beta", "unverified-model", reasoning_effort="high")

    def test_length_filter_and_abort_are_not_normal_success(self):
        cases = [(AnthropicMessagesModel, anthropic(reason="max_tokens"), "length"), (AnthropicMessagesModel, anthropic(reason="refusal"), "content_filter"), (AnthropicMessagesModel, anthropic(reason="pause_turn"), "aborted"), (GeminiModel, gemini(reason="MAX_TOKENS"), "length"), (GeminiModel, gemini(reason="SAFETY"), "content_filter"), (GeminiModel, gemini(reason="MALFORMED_FUNCTION_CALL"), "aborted")]
        for cls, payload, reason in cases:
            with self.subTest(reason=reason, cls=cls.__name__):
                model, response, _ = self.adapter(cls, payload)
                self.assertEqual(parse_response(model.complete(MESSAGES))["finish_reason"], reason)
                self.assertTrue(response.closed)

    def test_incomplete_or_malformed_stream_is_rejected_and_closed(self):
        cases = [(AnthropicMessagesModel, sse(anthropic_events([({"type": "text", "text": "hello"}, [])])[:-1])), (AnthropicMessagesModel, sse([{"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "unexpected"}}])), (GeminiModel, sse([gemini([{"text": "partial"}], None)])), (GeminiModel, b"data: not-json\n\n"), (GeminiModel, b"data: \xff\n\n")]
        for cls, raw in cases:
            with self.subTest(cls=cls.__name__, raw=raw[:30]):
                model, response, _ = self.adapter(cls, raw=raw)
                with self.assertRaises(ModelError):
                    list(model.stream(MESSAGES))
                self.assertTrue(response.closed)

    def test_stream_cancellation_closes_response(self):
        for cls, raw in ((AnthropicMessagesModel, sse(anthropic_events([({"type": "text", "text": ""}, [{"type": "text_delta", "text": "hello"}])]))), (GeminiModel, sse([gemini([{"text": "hello"}])]))):
            with self.subTest(cls=cls.__name__):
                model, response, _ = self.adapter(cls, raw=raw)
                stream = model.stream(MESSAGES)
                self.assertEqual(next(stream)["text"], "hello")
                stream.close()
                self.assertTrue(response.closed)

    def test_provider_errors_and_http_errors_never_echo_credentials(self):
        for cls, body in ((AnthropicMessagesModel, {"type": "error", "error": {"type": "overloaded_error", "message": KEY}}), (GeminiModel, {"error": {"code": 400, "message": KEY, "status": "INVALID_ARGUMENT"}})):
            with self.subTest(cls=cls.__name__):
                model, response, _ = self.adapter(cls, body)
                with self.assertRaises(ModelError) as raised:
                    model.complete(MESSAGES)
                self.assertNotIn(KEY, str(raised.exception))
                self.assertTrue(response.closed)
                for status, code in ((401, "authentication_error"), (429, "rate_limited"), (307, "provider_error")):
                    rejected = Response(KEY.encode())

                    def opener(request, timeout):
                        raise HTTPError(request.full_url, status, KEY, {}, rejected)

                    model._opener = opener
                    with self.assertRaises(ModelError) as raised:
                        list(model.stream(MESSAGES))
                    self.assertEqual(raised.exception.code, code)
                    self.assertNotIn(KEY, str(raised.exception))
                    self.assertTrue(rejected.closed)

    def test_json_sse_line_total_and_provider_state_limits(self):
        for cls in (AnthropicMessagesModel, GeminiModel):
            with self.subTest(cls=cls.__name__):
                for raw, method in ((b"x" * (4 * 1024 * 1024 + 1), "complete"), (b"data: " + b"x" * 65536, "stream"), ((b":" + b"x" * 60000 + b"\n") * 71, "stream")):
                    model, response, _ = self.adapter(cls, raw=raw)
                    with self.assertRaises(ModelError) as raised:
                        result = getattr(model, method)(MESSAGES)
                        if method == "stream":
                            list(result)
                    self.assertEqual(raised.exception.code, "response_too_large")
                    self.assertTrue(response.closed)
        model, response, _ = self.adapter(AnthropicMessagesModel, anthropic([{"type": "thinking", "thinking": "x" * (256 * 1024), "signature": "sig"}, {"type": "text", "text": "hello"}]))
        with self.assertRaises(ModelError):
            model.complete(MESSAGES)
        self.assertTrue(response.closed)

    def test_gemini_endpoint_model_is_encoded_as_one_segment(self):
        captures = []

        def opener(request, timeout):
            captures.append(request)
            return Response(json.dumps(gemini()).encode())

        model = GeminiModel("https://proxy.example.test/v1beta/", "custom/name?query", api_key="", opener=opener)
        model.complete(MESSAGES)
        self.assertEqual(captures[0].full_url, "https://proxy.example.test/v1beta/models/custom%2Fname%3Fquery:generateContent")
        self.assertIsNone(captures[0].get_header("X-goog-api-key"))

    def test_reasoning_rejects_models_and_levels_without_native_support(self):
        cases = [(AnthropicMessagesModel, "claude-haiku-4-5", "high"), (AnthropicMessagesModel, "claude-sonnet-4-5", "high"), (AnthropicMessagesModel, "claude-sonnet-4-6", "max"), (AnthropicMessagesModel, "claude-sonnet-4-6", "xhigh"), (AnthropicMessagesModel, "unverified-model", "high"), (GeminiModel, "gemini-2.5-unverified", "high"), (GeminiModel, "gemini-3-pro-preview", "medium"), (GeminiModel, "gemini-3.1-flash-lite-image", "low"), (GeminiModel, "gemini-3.8-flash", "minimal")]
        for cls, model_name, effort in cases:
            with self.subTest(cls=cls.__name__, model=model_name, effort=effort):
                with self.assertRaises(ModelConfigurationError):
                    cls("https://provider.example.test/v1", model_name, reasoning_effort=effort, api_key="")

    def test_gemini_final_usage_only_chunk_is_not_mistaken_for_another_answer(self):
        chunks = [gemini([{"text": "hello"}]), {"candidates": [], "usageMetadata": {"totalTokenCount": 21}}]
        model, response, _ = self.adapter(GeminiModel, raw=sse(chunks))
        events = list(model.stream(MESSAGES))
        self.assertEqual(events[-1]["usage"], {"totalTokenCount": 21})
        self.assertEqual(events[-1]["finish_reason"], "stop")
        self.assertTrue(response.closed)

    def test_malformed_native_response_shapes_have_safe_model_errors(self):
        cases = [(GeminiModel, {"error": KEY}), (GeminiModel, {"promptFeedback": KEY}), (GeminiModel, gemini([{"text": "public", "functionCall": {"name": "read_file", "args": {}}}]))]
        for cls, payload in cases:
            with self.subTest(payload=tuple(payload)):
                model, response, _ = self.adapter(cls, payload)
                with self.assertRaises(ModelError) as raised:
                    model.complete(MESSAGES)
                self.assertNotIn(KEY, str(raised.exception))
                self.assertTrue(response.closed)

    def test_json_nonfinite_duplicates_and_invalid_tool_arguments_are_rejected(self):
        for cls in (AnthropicMessagesModel, GeminiModel):
            for raw in (b'{"x":NaN}', b'{"x":1,"x":2}', b'{"x":1e999}', b'[]'):
                with self.subTest(cls=cls.__name__, raw=raw):
                    model, response, _ = self.adapter(cls, raw=raw)
                    with self.assertRaises(ModelError):
                        model.complete(MESSAGES)
                    self.assertTrue(response.closed)
        blocks = [({"type": "tool_use", "id": "toolu_bad", "name": "read_file", "input": {}}, [{"type": "input_json_delta", "partial_json": '{"path":"a","path":"b"}'}])]
        model, response, _ = self.adapter(AnthropicMessagesModel, raw=sse(anthropic_events(blocks, "tool_use")))
        with self.assertRaises(ModelError):
            list(model.stream(MESSAGES, TOOLS))
        self.assertTrue(response.closed)

    def test_truncated_tool_call_never_emits_successful_done(self):
        for cls, payload in ((AnthropicMessagesModel, anthropic([{"type": "tool_use", "id": "toolu_cut", "name": "read_file", "input": {}}], "max_tokens")), (GeminiModel, gemini([{"functionCall": {"name": "read_file", "args": {}}}], "MAX_TOKENS"))):
            with self.subTest(cls=cls.__name__):
                model, response, _ = self.adapter(cls, payload)
                with self.assertRaises(ModelError):
                    model.complete(MESSAGES, TOOLS)
                self.assertTrue(response.closed)

    def test_network_and_timeout_cleanup_distinguish_safe_codes(self):
        for cls in (AnthropicMessagesModel, GeminiModel):
            for failure, expected in ((URLError(KEY), "network_error"), (TimeoutError(KEY), "timeout")):
                with self.subTest(cls=cls.__name__, expected=expected):
                    model, _, _ = self.adapter(cls, {})

                    def opener(request, timeout):
                        raise failure

                    model._opener = opener
                    with self.assertRaises(ModelError) as raised:
                        model.complete(MESSAGES)
                    self.assertEqual(raised.exception.code, expected)
                    self.assertNotIn(KEY, str(raised.exception))

    def test_gemini_scalar_and_list_tool_results_are_wrapped_as_json_values(self):
        assistant = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]}
        for content, expected in (("[1,2]", [1, 2]), ("7", 7), ("true", True), ('"source"', "source"), ("null", None)):
            with self.subTest(content=content):
                model, _, requests = self.adapter(GeminiModel, gemini())
                model.complete([*MESSAGES, assistant, {"role": "tool", "tool_call_id": "call_1", "content": content}])
                result = json.loads(requests[0][0].data)["contents"][2]["parts"][0]["functionResponse"]["response"]
                self.assertEqual(result, {"result": expected})

    def test_anthropic_stream_empty_tool_input_is_still_json_object(self):
        model, _, _ = self.adapter(AnthropicMessagesModel, raw=sse(anthropic_events([({"type": "tool_use", "id": "toolu_empty", "name": "rules", "input": {}}, [])], "tool_use")))
        events = list(model.stream(MESSAGES))
        self.assertEqual("".join(event.get("function", {}).get("arguments", "") for event in events), "{}")

    def test_deep_native_state_is_rejected_with_model_error(self):
        nested = {}
        for unused in range(600):
            nested = {"nested": nested}
        for cls, payload in ((AnthropicMessagesModel, anthropic([{"type": "text", "text": "hello", "citations": nested}])), (GeminiModel, gemini([{"text": "hello", "untrusted": nested}]))):
            with self.subTest(cls=cls.__name__):
                model, response, _ = self.adapter(cls, payload)
                with self.assertRaises(ModelError):
                    model.complete(MESSAGES)
                self.assertTrue(response.closed)


if __name__ == "__main__":
    unittest.main()
