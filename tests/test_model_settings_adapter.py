from contextlib import redirect_stderr, redirect_stdout
import inspect
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from app.cli import codeatlas as cli
from app.core.config import CodeAtlasConfig, ConfigurationError, load_cli_settings, load_codeatlas_config
from app.runtime.model import ModelConfigurationError, ModelError, OpenAICompatibleModel
from app.web import __main__ as web_entry


EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
MESSAGES = [{"role": "user", "content": "hello"}]


class LocalResponse:
    def __init__(self, *, stream=False):
        self.closed = False
        self.body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}).encode()
        self.lines = [b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n', b"data: [DONE]\n"] if stream else []

    def read(self, limit=-1):
        return self.body[:limit] if limit >= 0 else self.body

    def readline(self, limit=-1):
        return self.lines.pop(0) if self.lines else b""

    def close(self):
        self.closed = True


class ModelSettingsTests(unittest.TestCase):
    def configuration(self, **kwargs):
        self.assertIn("model_reasoning_effort", CodeAtlasConfig.__dataclass_fields__, "The model configuration must expose optional reasoning effort")
        return CodeAtlasConfig(**kwargs)

    def test_default_does_not_select_reasoning_effort(self):
        self.assertIsNone(getattr(load_codeatlas_config({}), "model_reasoning_effort", "missing"))

    def test_all_supported_efforts_load_from_environment(self):
        for effort in EFFORTS:
            with self.subTest(effort=effort):
                config = load_codeatlas_config({"CODEATLAS_MODEL_REASONING_EFFORT": f" {effort} "})
                self.assertEqual(getattr(config, "model_reasoning_effort", None), effort)

    def test_invalid_effort_is_rejected_without_echoing_value(self):
        for value in ("", " ", "unsupported-private-sentinel", 4, True):
            with self.subTest(value=value):
                with self.assertRaises(ConfigurationError) as raised:
                    load_codeatlas_config({"CODEATLAS_MODEL_REASONING_EFFORT": value})
                self.assertEqual(str(raised.exception), "CODEATLAS_MODEL_REASONING_EFFORT")

    def test_direct_config_accepts_supported_efforts_and_rejects_invalid_types(self):
        for effort in (None, *EFFORTS):
            with self.subTest(effort=effort):
                self.assertEqual(self.configuration(model_reasoning_effort=effort).model_reasoning_effort, effort)
        for effort in ("", "other", 3, True, []):
            with self.subTest(effort=effort), self.assertRaises(ConfigurationError):
                self.configuration(model_reasoning_effort=effort)

    def test_reasoning_effort_respects_cli_environment_and_toml_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_file = root / "agent.toml"
            config_file.write_text("[codeatlas]\nmodel_reasoning_effort = 'low'\n", encoding="utf-8")
            for overrides, environment, expected, source in (
                ({}, {}, "low", "config_file"),
                ({}, {"CODEATLAS_MODEL_REASONING_EFFORT": "high"}, "high", "environment"),
                ({"model_reasoning_effort": "none"}, {"CODEATLAS_MODEL_REASONING_EFFORT": "high"}, "none", "command_line"),
            ):
                with self.subTest(source=source):
                    try:
                        settings = load_cli_settings(overrides, environment, config_path=config_file, cwd=root)
                    except ConfigurationError as error:
                        self.fail(f"Reasoning effort was rejected by the configuration loader: {error}")
                    self.assertEqual(settings.config.model_reasoning_effort, expected)
                    self.assertEqual(settings.sources["model_reasoning_effort"], source)

    def test_new_environment_name_takes_precedence_over_legacy_alias(self):
        config = load_codeatlas_config({"CODING_MODEL_REASONING_EFFORT": "low"})
        self.assertEqual(getattr(config, "model_reasoning_effort", None), "low")
        config = load_codeatlas_config({"CODEATLAS_MODEL_REASONING_EFFORT": "none", "CODING_MODEL_REASONING_EFFORT": "high"})
        self.assertEqual(config.model_reasoning_effort, "none")

    def test_cli_passes_reasoning_effort_through_configuration_to_the_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_file = root / "agent.toml"
            config_file.write_text("[codeatlas]\nmodel_endpoint = 'https://model.test/chat/completions'\n", encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), patch.dict(os.environ, {"USERPROFILE": str(root)}, clear=True), patch.object(cli, "run_command", wraps=cli.run_command) as run:
                code = cli.main(["--check", "--workspace", str(root), "--config", str(config_file), "--model-reasoning-effort", "none"])
            self.assertEqual(code, 0, "The CLI must accept the optional reasoning effort setting")
            config = run.call_args.args[2]
            with patch("app.runtime.model.OpenAICompatibleModel") as adapter:
                cli.build_chat_model(config)
            self.assertEqual(adapter.call_args.kwargs.get("reasoning_effort"), "none")

    def test_cli_build_chat_model_forwards_default_as_none(self):
        config = CodeAtlasConfig(model_endpoint="https://model.test/chat/completions")
        with patch("app.runtime.model.OpenAICompatibleModel") as adapter:
            cli.build_chat_model(config)
        self.assertIn("reasoning_effort", adapter.call_args.kwargs)
        self.assertIsNone(adapter.call_args.kwargs["reasoning_effort"])

    def test_web_entry_passes_reasoning_effort_to_shared_configuration(self):
        with redirect_stderr(io.StringIO()), patch.object(web_entry, "load_cli_settings", side_effect=ConfigurationError("fixture")) as loader:
            try:
                code = web_entry.main(["--model-reasoning-effort", "none"])
            except SystemExit:
                self.fail("The Web entry point rejected --model-reasoning-effort")
        self.assertEqual(code, 2)
        self.assertEqual(loader.call_args.args[0]["model_reasoning_effort"], "none")


class ModelRequestSettingsTests(unittest.TestCase):
    def model(self, **kwargs):
        parameters = inspect.signature(OpenAICompatibleModel).parameters
        for name in ("reasoning_effort", "api_key"):
            self.assertIn(name, parameters, f"The model adapter must accept optional {name}")
        return OpenAICompatibleModel("https://model.test/chat/completions", "fixture-model", **kwargs)

    def request(self, *, stream=False, **kwargs):
        requests = []
        response = LocalResponse(stream=stream)

        def opener(request, timeout):
            requests.append(request)
            return response

        model = self.model(opener=opener, **kwargs)
        if stream:
            self.assertEqual(list(model.stream(MESSAGES))[-1]["finish_reason"], "stop")
        else:
            self.assertEqual(model.complete(MESSAGES)["choices"][0]["message"]["content"], "ok")
        self.assertTrue(response.closed)
        return model, requests[0], json.loads(requests[0].data)

    def test_explicit_effort_is_serialized_for_complete_and_stream(self):
        for stream in (False, True):
            for effort in EFFORTS:
                with self.subTest(stream=stream, effort=effort):
                    _, _, payload = self.request(stream=stream, reasoning_effort=effort, api_key="")
                    self.assertEqual(payload["reasoning_effort"], effort)
                    self.assertEqual(payload["stream"], stream)

    def test_omitted_effort_does_not_emit_provider_specific_request_field(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                _, _, payload = self.request(stream=stream, api_key="")
                self.assertNotIn("reasoning_effort", payload)

    def test_adapter_rejects_invalid_effort_without_echoing_value(self):
        for value in ("", "private-invalid-effort", True, [], 4):
            with self.subTest(value=value):
                with self.assertRaises(ModelConfigurationError) as raised:
                    self.model(reasoning_effort=value)
                self.assertNotIn("private-invalid-effort", str(raised.exception))

    def test_explicit_key_exclusively_overrides_environment_and_stays_out_of_body_and_repr(self):
        secret = "fixture-memory-secret"
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-environment-secret"}, clear=True):
            model, request, payload = self.request(api_key=secret)
        self.assertEqual(request.get_header("Authorization"), f"Bearer {secret}")
        self.assertNotIn(secret, json.dumps(payload))
        self.assertNotIn(secret, repr(model))
        self.assertNotIn("api_key", CodeAtlasConfig.__dataclass_fields__)

    def test_explicit_empty_key_disables_environment_authentication(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-environment-secret", "CODING_MODEL_API_KEY": "fixture-legacy-secret"}, clear=True):
            _, request, _ = self.request(api_key="")
        self.assertIsNone(request.get_header("Authorization"))

    def test_none_key_retains_current_legacy_and_custom_environment_support(self):
        for variable in ("CODEATLAS_MODEL_API_KEY", "CODING_MODEL_API_KEY", "FIXTURE_PROVIDER_KEY"):
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: "fixture-environment-secret"}, clear=True):
                options = {"api_key_env": variable} if variable == "FIXTURE_PROVIDER_KEY" else {}
                _, request, _ = self.request(api_key=None, **options)
                self.assertEqual(request.get_header("Authorization"), "Bearer fixture-environment-secret")

    def test_explicit_key_is_not_exposed_by_http_failures(self):
        secret = "fixture-memory-secret"

        def opener(request, timeout):
            raise HTTPError(request.full_url, 401, secret, {}, io.BytesIO(secret.encode()))

        model = self.model(api_key=secret, opener=opener)
        with self.assertRaises(ModelError) as raised:
            model.complete(MESSAGES)
        self.assertEqual(raised.exception.code, "authentication_error")
        self.assertNotIn(secret, str(raised.exception))
        self.assertNotIn(secret, repr(raised.exception))

    def test_invalid_explicit_key_is_rejected_without_echoing_value(self):
        for value in (4, False, "fixture-secret\r\nInjected: yes", "fixture-secret\x00", "fixture-secret\x7f", "fixture-secret\u4e2d"):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(ModelConfigurationError) as raised:
                    self.model(api_key=value)
                self.assertNotIn("fixture-secret", str(raised.exception))


class ModelRedirectSafetyTests(unittest.TestCase):
    def setUp(self):
        self.origin_requests = []
        self.destination_requests = []
        self.redirect_status = 302
        self.redirect_target = None
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def respond(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                destination = self.server is fixture.destination
                received = fixture.destination_requests if destination else fixture.origin_requests
                received.append({"method": self.command, "credential_received": self.headers.get("Authorization") == "Bearer fixture-redirect-secret"})
                if not destination and self.path == "/chat/completions" and fixture.redirect_status is not None:
                    self.send_response(fixture.redirect_status)
                    self.send_header("Location", fixture.redirect_target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                stream = self.headers.get("Accept") == "text/event-stream"
                response = LocalResponse(stream=stream)
                content = b"".join(response.lines) if stream else response.body
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = respond
            do_POST = respond

        self.destination = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.redirect_target = f"http://127.0.0.1:{self.destination.server_address[1]}/collect"
        self.endpoint = f"http://127.0.0.1:{self.origin.server_address[1]}/chat/completions"
        for server in (self.destination, self.origin):
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.addCleanup(self.close_server, server, thread)

    @staticmethod
    def close_server(server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    def invoke(self, *, stream=False):
        # Exercise the production opener against two real local origins. Only
        # proxy discovery is isolated; neither HTTP transport nor redirects are mocked.
        with patch("urllib.request.getproxies", return_value={}):
            model = OpenAICompatibleModel(self.endpoint, "fixture-model", api_key="fixture-redirect-secret", timeout_seconds=2)
        return list(model.stream(MESSAGES)) if stream else model.complete(MESSAGES)

    def test_default_opener_blocks_all_redirect_statuses_before_second_origin(self):
        for stream in (False, True):
            for status in (301, 302, 303, 307, 308):
                with self.subTest(stream=stream, status=status):
                    self.redirect_status = status
                    self.origin_requests.clear()
                    self.destination_requests.clear()
                    error = None
                    try:
                        self.invoke(stream=stream)
                    except ModelError as failure:
                        error = failure
                    self.assertEqual(self.destination_requests, [], "A redirected model request reached the second origin")
                    self.assertEqual(self.origin_requests, [{"method": "POST", "credential_received": True}])
                    self.assertIsNotNone(error, "A redirect must stop the model request")
                    self.assertEqual(error.code, "provider_error")
                    self.assertNotIn("fixture-redirect-secret", str(error))

    def test_default_opener_also_blocks_same_origin_redirects(self):
        self.redirect_target = f"http://127.0.0.1:{self.origin.server_address[1]}/redirected"
        error = None
        try:
            self.invoke()
        except ModelError as failure:
            error = failure
        self.assertEqual(len(self.origin_requests), 1, "The model transport must not follow any redirect")
        self.assertIsNotNone(error)
        self.assertEqual(error.code, "provider_error")

    def test_default_opener_keeps_direct_completion_and_streaming_working(self):
        self.redirect_status = None
        self.assertEqual(self.invoke()["choices"][0]["message"]["content"], "ok")
        self.assertEqual(self.invoke(stream=True)[-1]["finish_reason"], "stop")
        self.assertEqual(len(self.origin_requests), 2)
        self.assertEqual(self.destination_requests, [])


if __name__ == "__main__":
    unittest.main()
