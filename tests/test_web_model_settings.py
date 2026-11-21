from dataclasses import replace
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.harness.persistence import SQLiteStore
from app.web.server import create_server
from app.web.tasks import TaskManager, WebTaskError


ENDPOINT = "https://models.example.test/v1/chat/completions"
SECOND_ENDPOINT = "https://second.example.test/v1/chat/completions"
SYNTHETIC_KEY = "fixture-only-credential-742196"


class TextModel:
    def stream(self, messages, tools=None):
        yield {"type": "delta", "text": "已读取配置。"}
        yield {"type": "done", "finish_reason": "stop"}


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "state"
        self.store = SQLiteStore(self.state, workspace=self.workspace)
        self.manager = TaskManager(self.workspace, store=self.store)
        self.server = create_server(self.manager)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.addCleanup(self.stop)
        self.token = self.request("GET", "/api/bootstrap")[1]["csrf_token"]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.manager.close()
        self.store.close()

    def request(self, method, path="/api/model-settings", payload=None, *, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=5)
        outgoing = {}
        body = None
        if method == "POST":
            outgoing = {"Origin": self.origin, "X-CodeAtlas-CSRF": self.token, "Content-Type": "application/json"}
            body = json.dumps(payload if payload is not None else {}).encode("utf-8")
        for key, value in (headers or {}).items():
            if value is None:
                outgoing.pop(key, None)
            else:
                outgoing[key] = value
        try:
            connection.request(method, path, body=body, headers=outgoing)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def configure(self, **overrides):
        payload = {"model_endpoint": ENDPOINT, "model_name": "fixture-model", **overrides}
        status, settings = self.request("POST", payload=payload)
        self.assertEqual(status, 200, settings)
        return settings

    def finish(self, task_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = self.manager.get_task(task_id)
            if not task["active"]:
                return task
            time.sleep(0.005)
        self.fail("配置测试任务未结束。")

    def create_model_task(self, request_id="model", prompt="查看配置"):
        return self.manager.create_task({"request_id": request_id, "prompt": prompt, "mode": "model"})["task_id"]

    def test_get_reports_only_safe_configuration(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "", "CODING_MODEL_API_KEY": ""}):
            status, settings = self.request("GET")
        self.assertEqual(status, 200)
        self.assertEqual(settings, {"model_endpoint": "", "model_protocol": "openai_chat", "model_name": "codeatlas", "model_reasoning_effort": None, "api_key_configured": False, "api_key_source": "none", "credential_storage": "memory", "model_configured": False})
        self.assertNotIn("api_key", settings)
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def test_model_list_route_requires_guards_and_does_not_save(self):
        original = self.manager.config
        payload = {"model_endpoint": "https://models.example.test/v1", "model_protocol": "openai_responses", "api_key": SYNTHETIC_KEY}
        with patch("app.web.tasks.discover_models", return_value={"models": [{"id": "fixture"}], "truncated": False}) as discover:
            status, result = self.request("POST", "/api/model-settings/models", payload)
            self.assertEqual((status, result), (200, {"models": [{"id": "fixture"}], "truncated": False}))
            self.assertEqual(discover.call_args.args[0].model_endpoint, "https://models.example.test/v1/responses")
            self.assertEqual(discover.call_args.args[1], SYNTHETIC_KEY)
            for headers in ({"Origin": None}, {"X-CodeAtlas-CSRF": None}, {"Origin": "https://untrusted.example.test"}):
                self.assertEqual(self.request("POST", "/api/model-settings/models", payload, headers=headers)[0], 403)
            self.assertEqual(discover.call_count, 1)
        self.assertIs(self.manager.config, original)
        self.assertIsNone(self.manager._model_api_key)

    def test_model_list_errors_are_safe_and_actionable(self):
        from app.web.model_discovery import ModelDiscoveryError
        with patch("app.web.tasks.discover_models", side_effect=ModelDiscoveryError("authentication_error")):
            status, result = self.request("POST", "/api/model-settings/models", {"model_endpoint": ENDPOINT, "api_key": SYNTHETIC_KEY})
        self.assertEqual(status, 502)
        self.assertEqual(result["error"]["code"], "authentication_error")
        self.assertIn("手动", result["error"]["message"])
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(result))

    def test_save_is_memory_only_preserves_budgets_and_never_calls_model(self):
        self.manager.config = replace(self.manager.config, max_model_turns=3, max_tool_calls=5, max_output_chars=501, model_timeout_seconds=31)
        files_before = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with patch("app.web.tasks.OpenAICompatibleModel") as adapter, patch("urllib.request.urlopen") as network:
            settings = self.configure(model_reasoning_effort="high", api_key=SYNTHETIC_KEY)
        adapter.assert_not_called()
        network.assert_not_called()
        self.assertEqual((self.manager.config.max_model_turns, self.manager.config.max_tool_calls, self.manager.config.max_output_chars, self.manager.config.model_timeout_seconds), (3, 5, 501, 31))
        self.assertEqual((settings["model_name"], settings["model_reasoning_effort"], settings["api_key_source"], settings["api_key_configured"]), ("fixture-model", "high", "memory", True))
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(settings))
        self.assertEqual(self.store.list_sessions(), [])
        self.assertEqual({path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, files_before)
        self.assertTrue(self.request("GET", "/api/bootstrap")[1]["model_configured"])

    def test_environment_compatibility_and_explicit_empty_override(self):
        self.manager.config = replace(self.manager.config, model_endpoint=ENDPOINT)
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": SYNTHETIC_KEY}):
            settings = self.request("GET")[1]
            self.assertEqual(settings["api_key_source"], "environment")
            self.assertTrue(settings["api_key_configured"])
            self.assertNotIn(SYNTHETIC_KEY, json.dumps(settings))
            self.assertEqual(self.configure()["api_key_source"], "environment")
            self.assertEqual(self.configure(api_key="")["api_key_source"], "none")
            self.assertEqual(self.manager._model_api_key, "")

    def test_same_endpoint_preserves_key_and_switch_requires_new_key(self):
        self.configure(api_key=SYNTHETIC_KEY)
        self.assertEqual(self.configure(model_name="renamed")["api_key_source"], "memory")
        self.assertEqual(self.manager._model_api_key, SYNTHETIC_KEY)
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "unrelated-env-credential"}):
            switched = self.configure(model_endpoint=SECOND_ENDPOINT)
            self.assertEqual(switched["api_key_source"], "none")
            self.assertFalse(switched["api_key_configured"])
            with patch("app.web.tasks.OpenAICompatibleModel", return_value=TextModel()) as adapter:
                self.finish(self.create_model_task())
            self.assertEqual(adapter.call_args.kwargs["api_key"], "")
            self.assertEqual(adapter.call_args.args[0], SECOND_ENDPOINT)

    def test_initial_environment_key_is_not_forwarded_to_new_endpoint(self):
        self.manager.config = replace(self.manager.config, model_endpoint=ENDPOINT)
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": SYNTHETIC_KEY}):
            self.assertEqual(self.configure(model_endpoint=SECOND_ENDPOINT)["api_key_source"], "none")
            with patch("app.web.tasks.OpenAICompatibleModel", return_value=TextModel()) as adapter:
                self.finish(self.create_model_task())
            self.assertEqual(adapter.call_args.kwargs["api_key"], "")

    def test_clear_key_and_optional_effort(self):
        self.configure(api_key=SYNTHETIC_KEY, model_reasoning_effort="high")
        settings = self.configure(clear_api_key=True, model_reasoning_effort="")
        self.assertEqual(settings["api_key_source"], "none")
        self.assertIsNone(settings["model_reasoning_effort"])
        self.configure(api_key=SYNTHETIC_KEY)
        self.assertFalse(self.configure(clear_api_key=True)["api_key_configured"])
        self.assertFalse(self.configure(api_key="")["api_key_configured"])
        self.configure(model_reasoning_effort="high")
        self.assertIsNone(self.configure(model_reasoning_effort=None)["model_reasoning_effort"])

    def test_legacy_unsafe_endpoint_is_not_exposed_in_get_or_bootstrap(self):
        self.manager.config = replace(self.manager.config, model_endpoint=f"https://user:{SYNTHETIC_KEY}@models.example.test/v1/chat/completions")
        status, settings = self.request("GET")
        self.assertEqual(status, 200)
        self.assertEqual(settings["model_endpoint"], "")
        self.assertFalse(settings["model_configured"])
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(settings))
        self.assertFalse(self.request("GET", "/api/bootstrap")[1]["model_configured"])

    def test_memory_settings_leave_process_environment_unchanged(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-env-key"}):
            self.configure(api_key=SYNTHETIC_KEY)
            self.assertEqual(os.environ["CODEATLAS_MODEL_API_KEY"], "fixture-env-key")
            self.configure(clear_api_key=True)
            self.assertEqual(os.environ["CODEATLAS_MODEL_API_KEY"], "fixture-env-key")

    def test_invalid_settings_are_atomic_and_never_reflect_values(self):
        self.configure(api_key=SYNTHETIC_KEY)
        before = self.manager.config
        invalid = [
            {"model_endpoint": "http://remote.example.test/v1/chat/completions"},
            {"model_endpoint": "https://user:password@example.test/v1/chat/completions"},
            {"model_endpoint": f"https://models.example.test/v1/chat/completions?credential={SYNTHETIC_KEY}"},
            {"model_endpoint": "https://models.example.test/v1/chat/completions#fragment"},
            {"model_endpoint": "https://models.example.test:99999/v1/chat/completions"},
            {"model_endpoint": "https://models.example.test:/v1/chat/completions"},
            {"model_endpoint": "https://[::1]unexpected/v1/chat/completions"},
            {"model_endpoint": 'https://models.example.test/"unsafe"/chat/completions'},
            {"model_endpoint": "file:///v1/chat/completions"},
            {"model_endpoint": "https://models.example.test/../chat/completions"},
            {"model_endpoint": "https://models.example.test/\nchat/completions"},
            {"model_endpoint": None}, {"model_endpoint": 2},
            {"model_protocol": None}, {"model_protocol": []}, {"model_protocol": "unsupported"},
            {"model_name": ""}, {"model_name": "bad\nname"}, {"model_name": []},
            {"model_reasoning_effort": "unrecognized"}, {"model_reasoning_effort": []},
            {"api_key": None}, {"api_key": []}, {"api_key": "value\r\nheader"},
            {"clear_api_key": 1}, {"unknown": SYNTHETIC_KEY},
        ]
        for payload in invalid:
            with self.subTest(fields=tuple(payload)):
                status, result = self.request("POST", payload=payload)
                self.assertEqual(status, 400, result)
                self.assertNotIn(SYNTHETIC_KEY, json.dumps(result))
                self.assertEqual(self.manager.config, before)
                self.assertEqual(self.manager._model_api_key, SYNTHETIC_KEY)

    def test_local_loopback_http_models_are_allowed(self):
        for host in ("127.0.0.1", "localhost", "[::1]"):
            with self.subTest(host=host):
                endpoint = f"http://{host}:11434/v1/chat/completions"
                self.assertEqual(self.configure(model_endpoint=endpoint)["model_endpoint"], endpoint)

    def test_mutations_require_same_origin_and_csrf(self):
        guards = [
            {"Origin": None}, {"Origin": "https://untrusted.example.test"},
            {"X-CodeAtlas-CSRF": None}, {"X-CodeAtlas-CSRF": "incorrect"},
            {"Sec-Fetch-Site": "cross-site"},
        ]
        for headers in guards:
            with self.subTest(headers=headers):
                status, result = self.request("POST", payload={"model_endpoint": ENDPOINT}, headers=headers)
                self.assertEqual(status, 403, result)
        self.assertIsNone(self.manager.config.model_endpoint)
        self.assertEqual(self.store.list_sessions(), [])

    def test_running_task_blocks_atomic_update(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class WaitingModel:
            def stream(self, messages, tools=None):
                started.set()
                release.wait(timeout=5)
                yield {"type": "delta", "text": "结束"}
                yield {"type": "done", "finish_reason": "stop"}

        self.manager.model_factory = lambda config: WaitingModel()
        self.configure(api_key=SYNTHETIC_KEY)
        task_id = self.create_model_task()
        self.assertTrue(started.wait(timeout=2))
        status, response = self.request("POST", payload={"model_endpoint": SECOND_ENDPOINT, "api_key": "replacement"})
        self.assertEqual(status, 409, response)
        self.assertEqual(self.manager.config.model_endpoint, ENDPOINT)
        self.assertEqual(self.manager._model_api_key, SYNTHETIC_KEY)
        release.set()
        self.finish(task_id)
        self.assertEqual(self.configure(model_endpoint=SECOND_ENDPOINT)["model_endpoint"], SECOND_ENDPOINT)

    def test_new_task_uses_latest_options_and_custom_factory_contract(self):
        self.configure(api_key=SYNTHETIC_KEY, model_reasoning_effort="high")
        with patch("app.web.tasks.OpenAICompatibleModel", return_value=TextModel()) as adapter:
            self.finish(self.create_model_task())
        self.assertEqual(adapter.call_args.args, (ENDPOINT, "fixture-model"))
        self.assertEqual(adapter.call_args.kwargs, {"timeout_seconds": 60.0, "reasoning_effort": "high", "api_key": SYNTHETIC_KEY})
        captured = []
        self.manager.model_factory = lambda config: captured.append(config) or TextModel()
        self.configure(model_name="new-name")
        self.finish(self.create_model_task("second"))
        self.assertEqual(captured, [self.manager.config])
        self.assertEqual(captured[0].model_name, "new-name")

    def test_split_key_echo_and_prompt_are_absent_from_live_history_and_disk(self):
        class EchoModel:
            def stream(self, messages, tools=None):
                for fragment in ("prefix ", SYNTHETIC_KEY[:9], SYNTHETIC_KEY[9:18], SYNTHETIC_KEY[18:], " suffix"):
                    yield {"type": "delta", "text": fragment}
                yield {"type": "done", "finish_reason": "stop"}

        self.configure(api_key=SYNTHETIC_KEY)
        self.manager.model_factory = lambda config: EchoModel()
        task_id = self.create_model_task(prompt=f"请检查 {SYNTHETIC_KEY}")
        detail = self.finish(task_id)
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(detail))
        self.assertIn("<redacted>", json.dumps(detail))
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(self.manager.inspect_session(task_id)))
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(self.manager.list_tasks()))
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(self.manager._live_events))
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(SYNTHETIC_KEY.encode(), path.read_bytes(), path.name)

    def test_continue_and_record_also_redact_memory_key(self):
        self.configure(api_key=SYNTHETIC_KEY)
        self.manager.model_factory = lambda config: TextModel()
        task_id = self.create_model_task()
        self.finish(task_id)
        self.manager._record(task_id, {"type": "fixture_event", "detail": SYNTHETIC_KEY})
        self.manager.continue_task(task_id, {"request_id": "continue", "prompt": SYNTHETIC_KEY, "mode": "model"})
        detail = self.finish(task_id)
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(detail))
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(SYNTHETIC_KEY.encode(), path.read_bytes(), path.name)

    def test_close_clears_memory_and_does_not_persist_configuration(self):
        self.configure(api_key=SYNTHETIC_KEY)
        self.manager.close()
        self.assertEqual(self.manager._model_api_key, "")
        with self.assertRaises(WebTaskError) as raised:
            self.manager.update_model_settings({"model_name": "after-close"})
        self.assertEqual(raised.exception.status_code, 503)
        fresh = TaskManager(self.workspace, store=self.store)
        try:
            self.assertEqual(fresh.get_model_settings()["model_endpoint"], "")
            self.assertIsNone(fresh._model_api_key)
        finally:
            fresh.close()

    def test_close_cancels_blocked_worker_but_its_redaction_context_survives(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        manager = self.manager

        class BlockedEchoModel:
            def stream(self, messages, tools=None):
                started.set()
                release.wait(timeout=5)
                task_id = manager._active
                if task_id is not None:
                    manager._record(task_id, {"type": "fixture_worker_returned", "detail": SYNTHETIC_KEY})
                yield {"type": "delta", "text": SYNTHETIC_KEY}
                yield {"type": "done", "finish_reason": "stop"}

        self.configure(api_key=SYNTHETIC_KEY)
        self.manager.model_factory = lambda config: BlockedEchoModel()
        task_id = self.create_model_task()
        self.assertTrue(started.wait(timeout=2))
        self.manager.close()
        self.assertEqual(self.manager._model_api_key, "")
        self.assertTrue(self.manager._runs[task_id]["cancelled"].is_set())
        release.set()
        task = self.finish(task_id)
        self.assertNotIn(SYNTHETIC_KEY, json.dumps(task))
        self.assertIn("<redacted>", json.dumps(task))
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(SYNTHETIC_KEY.encode(), path.read_bytes(), path.name)


if __name__ == "__main__":
    unittest.main()
