from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from app.core.config import CodeAtlasConfig, ConfigurationError, load_cli_settings, load_codeatlas_config
from app.core.model_endpoints import normalize_model_endpoint, model_list_endpoint
from app.harness.persistence import SQLiteStore
from app.runtime.model_factory import model_adapter_type
from app.web.model_discovery import MAX_LIST_BYTES, ModelDiscoveryError, discover_models
from app.web.model_settings import ModelSettingsError, prepare_model_settings
from app.web.tasks import TaskManager, WebTaskError


KEY = "fixture-only-model-discovery-key"
BASE = "https://models.example.test/v1"


class EndpointTests(unittest.TestCase):
    def test_all_routes_and_protocol_switches(self):
        routes = {"openai_chat": "/chat/completions", "openai_responses": "/responses", "anthropic_messages": "/messages", "gemini": ""}
        for protocol, route in routes.items():
            for value in (BASE, BASE + "/", BASE + "/chat/completions", BASE + "/responses", BASE + "/messages", BASE + "/models/test:generateContent"):
                with self.subTest(protocol=protocol, value=value):
                    self.assertEqual(normalize_model_endpoint(value, protocol), BASE + route)
                    self.assertEqual(model_list_endpoint(value, protocol), BASE + "/models")

    def test_hosts_normalize_but_paths_preserve_case(self):
        self.assertEqual(normalize_model_endpoint("https://MODELS.example.test/V1"), "https://models.example.test/V1/chat/completions")
        self.assertEqual(normalize_model_endpoint("https://api.deepseek.com"), "https://api.deepseek.com/chat/completions")
        self.assertEqual(normalize_model_endpoint("https://models.example.test:443/v1"), BASE + "/chat/completions")
        self.assertEqual(normalize_model_endpoint("http://localhost:80/v1"), "http://localhost/v1/chat/completions")

    def test_unsafe_endpoints_rejected(self):
        invalid = ["https://user:key@example.test", "http://remote.example.test", "https://example.test/?key=a", "https://example.test/#key", "https://example.test/%2f", "https://example.test/a//b", "https://example.test/../v1", "https://example.test/\nv1", "https://example.test:99999", "https://[::1]extra/v1", "https://example.test\\v1", "https://example.test:/v1", "file:///v1", None, 1]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_model_endpoint(value)

    def test_protocol_configuration_env_file_and_cli(self):
        self.assertEqual(load_codeatlas_config({}).model_protocol, "openai_chat")
        for protocol in ("openai_chat", "openai_responses", "anthropic_messages", "gemini"):
            self.assertEqual(load_codeatlas_config({"CODEATLAS_MODEL_PROTOCOL": protocol}).model_protocol, protocol)
        with self.assertRaises(ConfigurationError):
            load_codeatlas_config({"CODEATLAS_MODEL_PROTOCOL": "unknown"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.toml"
            path.write_text('[codeatlas]\nmodel_protocol="gemini"\n', encoding="utf-8")
            settings = load_cli_settings({"model_protocol": "anthropic_messages"}, {"CODEATLAS_MODEL_PROTOCOL": "openai_responses"}, config_path=path, cwd=root)
            self.assertEqual(settings.config.model_protocol, "anthropic_messages")
            self.assertEqual(settings.sources["model_protocol"], "command_line")

    def test_protocol_and_normalized_endpoint_bind_credentials(self):
        config = CodeAtlasConfig(model_endpoint=BASE + "/chat/completions")
        candidate, key = prepare_model_settings(config, KEY, {"model_endpoint": BASE + "/"})
        self.assertEqual(key, KEY)
        candidate, key = prepare_model_settings(config, KEY, {"model_protocol": "openai_responses"})
        self.assertEqual(candidate.model_endpoint, BASE + "/responses")
        self.assertEqual(key, "")

    def test_native_reasoning_is_checked_before_saving_without_network(self):
        config = CodeAtlasConfig(model_endpoint=BASE + "/chat/completions")
        for protocol, model, effort in (("gemini", "gemini-2.5-flash", "ultra"), ("anthropic_messages", "claude-sonnet-4-6", "minimal")):
            with self.subTest(protocol=protocol), patch("urllib.request.OpenerDirector.open") as network, self.assertRaises(ModelSettingsError):
                prepare_model_settings(config, KEY, {"model_protocol": protocol, "model_name": model, "model_reasoning_effort": effort})
            network.assert_not_called()
        self.assertEqual(config.model_protocol, "openai_chat")

    def test_factory_dispatch_and_cli_protocol_flags(self):
        from app.cli.codeatlas import build_parser as cli_parser, build_chat_model
        from app.web.__main__ import build_parser as web_parser
        for protocol, expected in (("openai_chat", "OpenAICompatibleModel"), ("openai_responses", "OpenAIResponsesModel"), ("anthropic_messages", "AnthropicMessagesModel"), ("gemini", "GeminiModel")):
            self.assertEqual(model_adapter_type(protocol).__name__, expected)
            self.assertEqual(cli_parser().parse_args(["--model-protocol", protocol]).model_protocol, protocol)
            self.assertEqual(web_parser().parse_args(["--model-protocol", protocol]).model_protocol, protocol)
            self.assertEqual(type(build_chat_model(CodeAtlasConfig(model_endpoint=BASE, model_protocol=protocol))).__name__, expected)


class DiscoveryTests(unittest.TestCase):
    def request(self, protocol, document):
        captured = []
        response = io.BytesIO(document if isinstance(document, bytes) else json.dumps(document).encode())
        def opener(request, *, timeout):
            captured.append((request, timeout))
            return response
        result = discover_models(CodeAtlasConfig(model_endpoint=BASE, model_protocol=protocol), KEY, opener=opener)
        self.assertTrue(response.closed)
        return result, captured[0]

    def test_routes_auth_and_no_generation(self):
        for protocol in ("openai_chat", "openai_responses", "anthropic_messages", "gemini"):
            document = {"models": [{"name": "models/test", "displayName": "Test", "supportedGenerationMethods": ["generateContent"]}]} if protocol == "gemini" else {"data": [{"id": "test"}]}
            result, (request, timeout) = self.request(protocol, document)
            self.assertEqual(result["models"][0]["id"], "test")
            self.assertEqual(request.full_url, BASE + "/models")
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            self.assertLessEqual(timeout, 15)
            headers = {key.lower(): value for key, value in request.header_items()}
            if protocol == "anthropic_messages":
                self.assertEqual(headers["x-api-key"], KEY)
                self.assertEqual(headers["anthropic-version"], "2023-06-01")
                self.assertNotIn("authorization", headers)
            elif protocol == "gemini":
                self.assertEqual(headers["x-goog-api-key"], KEY)
                self.assertNotIn("authorization", headers)
            else:
                self.assertEqual(headers["authorization"], f"Bearer {KEY}")
            self.assertNotIn(KEY, request.full_url)
            self.assertNotIn(KEY, json.dumps(result))

    def test_dedupe_limits_and_pagination_notice(self):
        result, _ = self.request("openai_chat", {"data": [{"id": "one"}, {"id": "one"}] + [{"id": f"model-{index}"} for index in range(230)]})
        self.assertEqual(len(result["models"]), 200)
        self.assertTrue(result["truncated"])
        result, _ = self.request("anthropic_messages", {"data": [], "has_more": True})
        self.assertTrue(result["truncated"])

    def test_gemini_filters_embedding_and_removes_prefix(self):
        result, _ = self.request("gemini", {"models": [{"name": "models/embed", "supportedGenerationMethods": ["embedContent"]}, {"name": "models/chat", "supportedGenerationMethods": ["generateContent"]}], "nextPageToken": "next"})
        self.assertEqual(result, {"models": [{"id": "chat"}], "truncated": True})

    def test_malformed_oversized_or_echoed_key_is_safe(self):
        invalid = [b"not json", b"x" * (MAX_LIST_BYTES + 1), [], {}, {"data": {}}, {"data": [{}]}, {"data": [{"id": "bad\nmodel"}]}, {"data": [{"id": KEY}]}, {"data": [{"id": "model", "display_name": KEY}]}]
        for document in invalid:
            with self.subTest(shape=type(document).__name__), self.assertRaises(ModelDiscoveryError) as error:
                self.request("openai_chat", document)
            self.assertNotIn(KEY, str(error.exception))

    def test_http_errors_hide_provider_body(self):
        body = io.BytesIO(KEY.encode())
        def opener(request, **kwargs):
            raise HTTPError(request.full_url, 401, KEY, {}, body)
        with self.assertRaises(ModelDiscoveryError) as error:
            discover_models(CodeAtlasConfig(model_endpoint=BASE), KEY, opener=opener)
        self.assertEqual(error.exception.code, "authentication_error")
        self.assertNotIn(KEY, str(error.exception))
        self.assertTrue(body.closed)

    def test_body_read_timeout_remains_a_timeout_and_closes_response(self):
        class Slow(io.BytesIO):
            def read(self, size=-1):
                raise TimeoutError()
        response = Slow()
        with self.assertRaises(ModelDiscoveryError) as error:
            discover_models(CodeAtlasConfig(model_endpoint=BASE), KEY, opener=lambda *args, **kwargs: response)
        self.assertEqual(error.exception.code, "timeout")
        self.assertTrue(response.closed)

    def test_redirect_is_not_followed(self):
        requests = []
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/other")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        try:
            config = CodeAtlasConfig(model_endpoint=f"http://127.0.0.1:{server.server_port}/v1")
            with self.assertRaises(ModelDiscoveryError):
                discover_models(config, KEY)
            self.assertEqual(requests, ["/v1/models"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class ManagerDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        workspace = self.root / "workspace"
        workspace.mkdir()
        self.store = SQLiteStore(self.root / "state", workspace=workspace)
        self.manager = TaskManager(workspace, store=self.store, config=CodeAtlasConfig(model_endpoint=BASE + "/chat/completions"))
        self.manager.update_model_settings({"api_key": KEY})
        self.addCleanup(self.store.close)
        self.addCleanup(self.manager.close)

    def test_read_does_not_save_or_mutate_env_or_disk(self):
        original = self.manager.config
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        environment = dict(os.environ)
        with patch("app.web.tasks.discover_models", return_value={"models": [], "truncated": False}) as discover:
            self.manager.list_models({"model_endpoint": BASE + "/"})
            self.assertEqual(discover.call_args.args[1], KEY)
        self.assertIs(self.manager.config, original)
        self.assertEqual(self.manager._model_api_key, KEY)
        self.assertEqual(dict(os.environ), environment)
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)

    def test_cross_endpoint_and_protocol_never_reuse_key(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-env-key"}), patch("app.web.tasks.discover_models", return_value={"models": [], "truncated": False}) as discover:
            for payload in ({"model_endpoint": "https://other.example.test/v1"}, {"model_protocol": "openai_responses"}, {"clear_api_key": True}):
                self.manager.list_models(payload)
                self.assertEqual(discover.call_args.args[1], "")
            self.manager._model_api_key = None
            self.manager.list_models({"model_endpoint": BASE})
            self.assertEqual(discover.call_args.args[1], "fixture-env-key")
            self.manager.list_models({"model_protocol": "gemini"})
            self.assertEqual(discover.call_args.args[1], "")

    def test_active_closed_and_unknown_payload_refused(self):
        with patch("app.web.tasks.discover_models") as discover:
            with self.assertRaises(ModelSettingsError):
                self.manager.list_models({"model_name": "unexpected"})
            self.manager._active = "fixture"
            with self.assertRaises(WebTaskError):
                self.manager.list_models({})
            self.manager._active = None
            self.manager._closed = True
            with self.assertRaises(WebTaskError):
                self.manager.list_models({})
            self.manager._closed = False
            discover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
