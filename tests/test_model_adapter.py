import json
import os
import math
import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from app.models.model import ModelAdapter, ModelConfigurationError, ModelError, OpenAICompatibleModel


def completion(text="hello"):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


class ResponseDouble:
    def __init__(self, body=b"", lines=()):
        self.body = body
        self.lines = list(lines)
        self.closed = False

    def read(self, limit=-1):
        return self.body if limit < 0 else self.body[:limit]

    def readline(self, limit=-1):
        if not self.lines:
            return b""
        line = self.lines.pop(0)
        if limit >= 0 and len(line) > limit:
            self.lines.insert(0, line[limit:])
            return line[:limit]
        return line

    def close(self):
        self.closed = True


class RaisingResponse(ResponseDouble):
    def read(self, limit=-1):
        raise TimeoutError("provider timed out")

    def readline(self, limit=-1):
        raise TimeoutError("provider timed out")


class ModelAdapterTests(unittest.TestCase):
    def test_transport_diagnostics_classify_without_private_exception_text(self):
        failures = ((socket.gaierror("private-secret"), "dns"),
                    (ssl.SSLCertVerificationError("private-secret"), "tls_certificate"),
                    (ssl.SSLError("private-secret"), "tls"),
                    (TimeoutError("private-secret"), "timeout"),
                    (ConnectionResetError("private-secret"), "connection_reset"),
                    (ConnectionRefusedError("private-secret"), "connection_refused"),
                    (URLError("private-secret"), "unknown"))
        for failure, category in failures:
            with self.subTest(category=category):
                actual = failure if isinstance(failure, URLError) else URLError(failure)

                def opener(request, timeout):
                    raise actual

                model = OpenAICompatibleModel("https://model.test", "demo", opener=opener)
                with self.assertRaises(ModelError) as raised:
                    model.complete([{"role": "user", "content": "hello"}])
                self.assertEqual(raised.exception.diagnostic, {"phase": "open", "category": category})
                self.assertNotIn("private-secret", str(raised.exception.diagnostic))
                self.assertEqual(raised.exception.code, "timeout" if category == "timeout" else "network_error")

    def test_read_diagnostics_preserve_codes_and_close_response(self):
        for stream, phase, code in ((False, "response_read", "network_error"), (True, "stream_read", "stream_interrupted")):
            with self.subTest(stream=stream):
                class ResetResponse(ResponseDouble):
                    def read(self, limit=-1):
                        raise ConnectionResetError("private-secret")

                    def readline(self, limit=-1):
                        raise ConnectionResetError("private-secret")

                response = ResetResponse()
                model = OpenAICompatibleModel("https://model.test", "demo", opener=lambda *args, **kwargs: response)
                with self.assertRaises(ModelError) as raised:
                    if stream:
                        list(model.stream([{"role": "user", "content": "hello"}]))
                    else:
                        model.complete([{"role": "user", "content": "hello"}])
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(raised.exception.diagnostic, {"phase": phase, "category": "connection_reset"})
                self.assertTrue(response.closed)

    def test_diagnostic_rejects_untrusted_fields(self):
        error = ModelError("network_error", diagnostic={"phase": "open", "category": "dns", "secret": "private"})
        self.assertIsNone(error.diagnostic)

    def test_registry_tools_are_wrapped_for_chat_completions_without_mutation(self):
        requests = []
        function = {"name": "read_file", "description": "Read one file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}}

        def opener(request, timeout):
            requests.append(json.loads(request.data))
            return ResponseDouble(json.dumps(completion()).encode())

        model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
        model.complete([{"role": "user", "content": "read"}], tools=[function])
        self.assertEqual(requests[0]["tools"], [{"type": "function", "function": {"name": "read_file", "description": "Read one file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}}}])
        self.assertNotIn("type", function)

    def test_wrapped_tools_keep_function_options(self):
        requests = []
        tool = {"type": "function", "function": {"name": "rules", "strict": True, "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}

        def opener(request, timeout):
            requests.append(json.loads(request.data))
            return ResponseDouble(json.dumps(completion()).encode())

        model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
        model.complete([{"role": "user", "content": "rules"}], tools=[tool])
        self.assertEqual(requests[0]["tools"], [tool])

    def test_provider_errors_have_stable_codes_without_provider_body(self):
        for status, expected in ((401, "authentication_error"), (403, "authentication_error"), (429, "rate_limited"), (408, "timeout"), (504, "timeout"), (500, "provider_error")):
            with self.subTest(status=status):
                response = ResponseDouble(b"provider-private-debug-sentinel")

                def opener(request, timeout):
                    raise HTTPError(request.full_url, status, "provider-private-reason", {}, response)

                model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
                with self.assertRaises(ModelError) as raised:
                    model.complete([{"role": "user", "content": "hello"}])
                self.assertEqual(getattr(raised.exception, "code", None), expected)
                self.assertNotIn("provider-private", str(raised.exception))
                self.assertTrue(response.closed)

    def test_network_timeout_and_connection_failure_have_distinct_safe_codes(self):
        for failure, expected in ((TimeoutError("private-timeout-detail"), "timeout"), (URLError(TimeoutError("private-timeout-detail")), "timeout"), (URLError("private-network-detail"), "network_error")):
            with self.subTest(expected=expected, failure=type(failure).__name__):
                def opener(request, timeout):
                    raise failure

                model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
                with self.assertRaises(ModelError) as raised:
                    model.complete([{"role": "user", "content": "hello"}])
                self.assertEqual(getattr(raised.exception, "code", None), expected)
                self.assertNotIn("private-", str(raised.exception))

    def test_legacy_model_error_construction_gets_a_stable_code(self):
        self.assertEqual(getattr(ModelError("rate_limited: old fixture"), "code", None), "rate_limited")
        self.assertEqual(getattr(ModelError("arbitrary old fixture"), "code", None), "model_error")

    def test_complete_posts_checked_messages_and_reads_payload(self):
        response = ResponseDouble(json.dumps(completion()).encode("utf-8"))
        requests = []

        def opener(request, timeout):
            requests.append((request, timeout))
            return response

        model = OpenAICompatibleModel("http://model.test/v1/chat/completions", "demo", timeout_seconds=4, opener=opener)
        result = model.complete([{"role": "user", "content": "hello"}], max_tokens=32)

        self.assertEqual(result["choices"][0]["message"]["content"], "hello")
        request, timeout = requests[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["model"], "demo")
        self.assertEqual(payload["max_tokens"], 32)
        self.assertEqual(timeout, 4)
        self.assertNotIn("Authorization", request.headers)
        self.assertTrue(response.closed)

    def test_api_key_is_read_from_environment_and_never_in_error(self):
        secret = "secret-test-key"
        requests = []

        def opener(request, timeout):
            requests.append(request)
            raise HTTPError(request.full_url, 401, "unauthorized", {}, ResponseDouble(b"bad " + secret.encode()))

        model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": secret}, clear=False):
            with self.assertRaises(ModelError) as raised:
                model.complete([{"role": "user", "content": "hello"}])
        self.assertIn("authentication_error", str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))
        self.assertTrue(requests[0].headers.get("Authorization", "").endswith(secret))

    def test_legacy_and_new_api_keys_are_both_redacted(self):
        new_secret = "fixture-new-key-123"
        old_secret = "fixture-old-key-456"

        def opener(request, timeout):
            raise HTTPError(
                request.full_url,
                500,
                "fixture",
                {},
                ResponseDouble(f"{new_secret} {old_secret}".encode()),
            )

        with patch.dict(
            os.environ,
            {"CODEATLAS_MODEL_API_KEY": new_secret, "CODING_MODEL_API_KEY": old_secret},
            clear=True,
        ):
            model = OpenAICompatibleModel("http://model.test", "demo", opener=opener)
            with self.assertRaises(ModelError) as raised:
                model.complete([{"role": "user", "content": "hello"}])
        self.assertNotIn(new_secret, str(raised.exception))
        self.assertNotIn(old_secret, str(raised.exception))

    def test_stream_normalizes_text_tool_calls_and_done(self):
        lines = [
            b'data: {"choices":[{"delta":{"content":"hel"},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"a\\"}"}}]},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n',
            b'data: [DONE]\n',
        ]
        response = ResponseDouble(lines=lines)
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        events = list(model.stream([{"role": "user", "content": "read"}]))

        self.assertEqual(events[0], {"type": "delta", "text": "hel"})
        self.assertEqual(events[1]["type"], "tool_call_delta")
        self.assertEqual(events[1]["id"], "call_1")
        self.assertEqual(events[2]["type"], "done")
        self.assertEqual(events[2]["finish_reason"], "tool_calls")
        self.assertTrue(response.closed)

    def test_adapter_protocol_and_invalid_response_are_explicit(self):
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: ResponseDouble(b"{}"))
        self.assertIsInstance(model, ModelAdapter)
        with self.assertRaises(ModelError):
            model.complete([{"role": "user", "content": "hello"}])

    def test_interrupted_stream_is_an_explicit_model_error(self):
        response = ResponseDouble(lines=[b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n'])
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        with self.assertRaises(ModelError) as raised:
            list(model.stream([{"role": "user", "content": "hello"}]))
        self.assertEqual(str(raised.exception), "stream_interrupted")
        self.assertEqual(getattr(raised.exception, "code", None), "stream_interrupted")

    def test_done_marker_without_valid_finish_reason_is_interrupted(self):
        for lines in ([b'data: [DONE]\n'], [b'data: {"choices":[{"delta":{"content":"partial"},"finish_reason":null}]}\n', b'data: [DONE]\n']):
            with self.subTest(lines=len(lines)):
                response = ResponseDouble(lines=lines)
                model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
                with self.assertRaises(ModelError) as raised:
                    list(model.stream([{"role": "user", "content": "hello"}]))
                self.assertEqual(getattr(raised.exception, "code", None), "stream_interrupted")
                self.assertTrue(response.closed)

    def test_non_string_finish_reason_is_a_safe_protocol_error(self):
        for reason in ([], {}, 7):
            with self.subTest(reason=reason):
                response = ResponseDouble(lines=[("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": reason}]}) + "\n").encode()])
                model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
                with self.assertRaises(ModelError) as raised:
                    list(model.stream([{"role": "user", "content": "hello"}]))
                self.assertEqual(raised.exception.code, "invalid_stream_chunk")
                self.assertTrue(response.closed)

    def test_stream_rejects_oversized_line_using_bounded_reads(self):
        class BoundedResponse(ResponseDouble):
            def readline(self, limit=-1):
                if limit <= 0:
                    raise AssertionError("SSE input must use a bounded readline")
                return super().readline(limit)

        response = BoundedResponse(lines=[b'data: {"choices":[{"delta":{"content":"' + b'x' * (1024 * 1024) + b'"},"finish_reason":"stop"}]}\n'])
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        with self.assertRaises(ModelError) as raised:
            list(model.stream([{"role": "user", "content": "hello"}]))
        self.assertEqual(getattr(raised.exception, "code", None), "response_too_large")
        self.assertTrue(response.closed)

    def test_configuration_rejects_non_finite_timeout_and_invalid_tools(self):
        with self.assertRaises(ModelConfigurationError):
            OpenAICompatibleModel("http://model.test", "demo", timeout_seconds=math.nan)
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: ResponseDouble())
        with self.assertRaises(ModelConfigurationError):
            model.complete([{"role": "user", "content": "hello"}], tools={})

    def test_response_timeout_maps_to_timeout_and_closes(self):
        response = RaisingResponse()
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        with self.assertRaises(ModelError) as raised:
            model.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(getattr(raised.exception, "code", None), "timeout")
        self.assertNotIn("provider timed out", str(raised.exception))
        self.assertTrue(response.closed)

    def test_text_sse_lines_and_invalid_finish_reason_are_handled(self):
        response = ResponseDouble(lines=[
            'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n',
        ])
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        self.assertEqual(list(model.stream([{"role": "user", "content": "hello"}])), [
            {"type": "delta", "text": "ok"},
            {"type": "done", "finish_reason": "stop", "usage": None},
        ])

        invalid = ResponseDouble(lines=[
            b'data: {"choices":[{"delta":{},"finish_reason":"bogus"}]}\n',
        ])
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: invalid)
        with self.assertRaises(ModelError) as raised:
            list(model.stream([{"role": "user", "content": "hello"}]))
        self.assertEqual(str(raised.exception), "invalid_stream_chunk")

    def test_usage_only_sse_chunk_is_preserved_until_done(self):
        response = ResponseDouble(lines=[
            b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n',
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}\n',
            b'data: [DONE]\n',
        ])
        model = OpenAICompatibleModel("http://model.test", "demo", opener=lambda request, timeout: response)
        events = list(model.stream([{"role": "user", "content": "hello"}]))
        self.assertEqual(events[-1], {"type": "done", "finish_reason": "stop", "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


if __name__ == "__main__":
    unittest.main()
