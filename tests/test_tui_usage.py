from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import tempfile
import json
import unittest
from unittest.mock import patch

from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore
from app.agent.usage import ObservedModel, checked_observation, estimate, normalize_usage, render_usage, summarize
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.execution.snapshot import capture_snapshot
from app.tui.controller import TuiController
from app.tui.startup_status import footer_line
from app.tui.state import TerminalState
from app.tui.task_evidence import change_report, observe_changes, test_report as inspect_tests, render_changes, render_tests
from app.tui.text import cell_width
from app.tui.views import render_view


def observation(identifier="r1", *, raw=None, protocol="openai_chat", **overrides):
    return {"request_id": identifier, "task_id": "task", "agent": "main", "model": "test-model",
            "protocol": protocol, "timestamp": "2026-12-30T10:00:00+00:00", "status": "completed",
            "duration_ms": 10, **normalize_usage(raw, protocol), **overrides}


class UsageTests(unittest.TestCase):
    def test_real_adapter_preserves_usage_received_before_stream_error(self):
        from app.models.model import OpenAICompatibleModel, ModelError
        from tests.test_model_adapter import ResponseDouble
        response = ResponseDouble(lines=[b'data: {"choices": [], "usage": {"prompt_tokens": 9}}\n'])
        raw = OpenAICompatibleModel("https://model.test", "test-model", opener=lambda *args, **kwargs: response)
        events = []
        model = ObservedModel(raw, lambda event: events.append(deepcopy(event)), lambda: {key: observation()[key] for key in ("task_id", "agent", "model", "protocol")})
        with self.assertRaises(ModelError):
            list(model.stream([{"role": "user", "content": "hello"}]))
        self.assertTrue(response.closed)
        self.assertEqual(summarize(event["usage_observation"] for event in events)["confirmed_total"], 9)

    def test_controller_uses_shared_runner_and_child_task_attribution(self):
        from tests.fake_model import FakeModel
        from tests.test_tui_core import response
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            answer = response("hello")
            answer["usage"] = {"prompt_tokens": 8, "completion_tokens": 2}
            controller = TuiController(root, CodeAtlasConfig(model_name="test-model"), UnavailableBackend(), model_factory=lambda: FakeModel([answer]))
            controller._initialize()
            controller._ask("read only greeting")
            self.assertEqual(summarize(controller._usage_history()["records"])["confirmed_total"], 10)
            task = SimpleNamespace(task_id="review", role=SimpleNamespace(model="test-model"))
            child = controller._observe_model(FakeModel([answer]), task)
            child.complete([])
            self.assertEqual(controller._usage_records[-1]["agent"], "review")
            controller._inspect("usage", "")
            controller._inspect("changes", "")
            controller._inspect("tests", "")
            loaded = [event["key"] for event in controller.drain() if event["type"] == "view_loaded"]
            self.assertEqual(loaded, ["usage", "changes", "tests"])
            price = {"model": "test-model", "protocol": "openai_chat", "currency": "USD", "version": "v1", "input": 1, "output": 4, "cache_read": 1, "cache_write": 1}
            controller._inspect("usage", json.dumps(price))

    def test_missing_is_distinct_from_zero_and_boolean_is_not_a_count(self):
        partial = normalize_usage({"prompt_tokens": 0, "completion_tokens": True}, "openai_chat")
        self.assertEqual(partial["input_tokens"], 0)
        self.assertIsNone(partial["output_tokens"])
        self.assertEqual(partial["completeness"], "partial")
        self.assertEqual(normalize_usage(None, "gemini")["completeness"], "unknown")
        self.assertNotIn("confirmed 0 tokens", render_usage([observation()], task_id="task"))

    def test_cache_protocols_count_input_exactly_once(self):
        included = observation(raw={"prompt_tokens": 100, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 40}})
        excluded = observation("r2", protocol="anthropic_messages", raw={"input_tokens": 60, "output_tokens": 10, "cache_read_input_tokens": 40, "cache_creation_input_tokens": 5})
        gemini = observation("r3", protocol="gemini", raw={"promptTokenCount": 100, "candidatesTokenCount": 10, "cachedContentTokenCount": 40})
        self.assertEqual(summarize([included])["confirmed_total"], 110)
        self.assertEqual(summarize([excluded])["confirmed_total"], 115)
        self.assertEqual(summarize([gemini])["confirmed_total"], 110)
        self.assertEqual(excluded["completeness"], "complete")
        self.assertEqual(normalize_usage({"input_tokens": 60, "output_tokens": 10}, "anthropic_messages")["completeness"], "partial")

    def test_gemini_thought_and_tool_tokens_are_preserved_without_duplicate_totals(self):
        record = observation(protocol="gemini", raw={"promptTokenCount": 100, "candidatesTokenCount": 10, "thoughtsTokenCount": 20, "toolUsePromptTokenCount": 5, "totalTokenCount": 135})
        self.assertEqual((record["input_tokens"], record["output_tokens"]), (105, 30))
        self.assertEqual(record["completeness"], "complete")
        summary = summarize([record])
        self.assertEqual(summary["confirmed_total"], 135)
        self.assertEqual(summary["records"][0]["reasoning_tokens"], 20)
        partial = observation(protocol="gemini", raw={"promptTokenCount": 100, "candidatesTokenCount": 10, "totalTokenCount": 135})
        self.assertEqual(partial["completeness"], "partial")
        self.assertEqual(summarize([partial])["confirmed_total"], 135)

    def test_dedup_progress_final_and_failed_requests(self):
        started = observation(status="running")
        partial = observation(status="running", raw={"prompt_tokens": 12})
        failed = observation(status="failed", raw={"prompt_tokens": 12})
        result = summarize([started, partial, failed, failed, started, observation("r2")])
        self.assertEqual(result["requests"], 2)
        self.assertEqual(result["confirmed_total"], 12)
        self.assertEqual(result["classes"], {"partial": 1, "unknown": 1})
        self.assertEqual(result["records"][0]["status"], "failed")

    def test_stream_interruption_emits_partial_before_failure(self):
        class Stream:
            def stream(self, messages, tools):
                self._usage_observer({"prompt_tokens": 7})
                yield {"type": "delta", "text": "private response"}
                raise RuntimeError("transport interrupted")
        events = []
        wrapper = ObservedModel(Stream(), lambda event: events.append(deepcopy(event)), lambda: {key: observation()[key] for key in ("task_id", "agent", "model", "protocol")})
        stream = wrapper.stream([{"content": "private prompt"}])
        next(stream)
        self.assertEqual(events[-1]["usage_observation"]["input_tokens"], 7)
        with self.assertRaises(RuntimeError):
            next(stream)
        summary = summarize(event["usage_observation"] for event in events)
        self.assertEqual(summary["confirmed_total"], 7)
        self.assertEqual(summary["records"][0]["status"], "failed")
        self.assertNotIn("private", str(events))

    def test_completion_finalizes_immediately_and_forwards_metadata(self):
        class Model:
            def complete(self, messages, tools):
                return {"usage": {"prompt_tokens": 3, "completion_tokens": 2}}
            def request_metadata(self):
                return {"protocol": "openai_chat"}
        events = []
        model = Model()
        wrapper = ObservedModel(model, lambda event: events.append(deepcopy(event)), lambda: {key: observation()[key] for key in ("task_id", "agent", "model", "protocol")})
        self.assertFalse(callable(wrapper.stream))
        wrapper.complete([])
        self.assertEqual(events[-1]["usage_observation"]["status"], "completed")
        self.assertIsNone(model._usage_observer)
        self.assertEqual(wrapper.request_metadata()["protocol"], "openai_chat")

    def test_cancelled_generator_keeps_interrupted_usage(self):
        class Model:
            def stream(self, messages, tools):
                self._usage_observer({"prompt_tokens": 5})
                yield {"type": "delta", "text": "x"}
        events = []
        wrapper = ObservedModel(Model(), lambda event: events.append(deepcopy(event)), lambda: {key: observation()[key] for key in ("task_id", "agent", "model", "protocol")})
        stream = wrapper.stream([])
        next(stream)
        stream.close()
        self.assertEqual(events[-1]["usage_observation"]["status"], "interrupted")

    def test_price_requires_known_semantics_and_does_not_double_count_cache(self):
        price = {"currency": "USD", "version": "local-1", "input": 1, "output": 4, "cache_read": ".02", "cache_write": 2}
        record = observation(raw={"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 40})
        self.assertEqual(estimate(record, price), Decimal(".0001008"))
        self.assertIsNone(estimate(observation(raw={"prompt_tokens": 100, "completion_tokens": 10}), price))
        with self.assertRaises(ValueError):
            estimate(record, {**price, "currency": 1})
        self.assertIsNone(estimate({**record, "cache_write_tokens": 3}, price))

    def test_utc_ranges_and_exact_price_model_binding(self):
        records = [observation(raw={"prompt_tokens": 5}), observation("old", timestamp="2026-12-23T23:59:59+00:00", raw={"prompt_tokens": 10}), observation("future", timestamp="2027-01-01T00:00:00+00:00")]
        rendered = render_usage(records, task_id="task", now=datetime(2026, 12, 30, 12, tzinfo=timezone.utc), truncated=True)
        self.assertIn("Observed: 2026-12-30 12:00 UTC", rendered)
        self.assertIn("Today (UTC since 12-30)", rendered)
        self.assertIn("7 days (UTC since 12-24)", rendered)
        self.assertIn("History incomplete", rendered)
        self.assertIn("not provided", rendered)
        self.assertNotIn("+00:00", rendered)
        price = {"model": "other-model", "protocol": "openai_chat", "currency": "EUR", "version": "v1", "input": 1, "output": 1, "cache_read": 1, "cache_write": 1}
        self.assertNotIn("Configured-price estimate", render_usage(records, pricing=price))

    def test_metadata_persistence_restoration_and_no_bodies(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            workspace.mkdir()
            with SQLiteStore(Path(directory) / "state", workspace=workspace) as store:
                conversation = ChatConversation(workspace=workspace, store=store)
                record = observation(raw={"prompt_tokens": 7})
                conversation.append_event({"type": "custom", "usage_observation": {**record, "prompt": "NEVER-PERSIST", "api_key": "NEVER-PERSIST"}})
                events = store.read_events(conversation.session_id, limit=100)["events"]
                saved = next(event["usage_observation"] for event in events if "usage_observation" in event)
                self.assertEqual(saved["input_tokens"], 7)
                self.assertNotIn("NEVER-PERSIST", str(events))
                controller = TuiController(workspace, CodeAtlasConfig(), UnavailableBackend(), store=store)
                controller._initialize(conversation.session_id)
                state = TerminalState()
                for event in controller.drain():
                    state.apply(event)
                self.assertEqual(summarize(state.usage_records.values())["confirmed_total"], 7)
                self.assertEqual(summarize(controller._usage_history()["records"])["requests"], 1)

    def test_state_is_bounded_and_narrow_footer_prioritizes_status(self):
        state = TerminalState()
        for index in range(1005):
            state.apply({"type": "custom", "usage_observation": observation(str(index))})
        self.assertEqual(len(state.usage_records), 1000)
        for width in (30, 70, 100, 140):
            text = footer_line("workspace", "model", width, status="Awaiting approval", usage="confirmed 42 tokens")
            self.assertLessEqual(cell_width(text), width)
            if width >= 100:
                self.assertIn("confirmed 42 tokens", text)
            else:
                self.assertNotIn("42 tokens", text)
        self.assertIn("Current task", render_view("usage", state))
        with self.assertRaises(ValueError):
            checked_observation({**observation(), "status": "arbitrary"})


class TaskEvidenceTests(unittest.TestCase):
    def test_changes_distinguish_existing_during_and_unknown_without_claiming_authorship(self):
        before = {"files": {"user.py": {"status": " M", "snapshot": "old"}}, "complete": True}
        after = {"files": {"user.py": {"status": " M", "snapshot": "new"}, "new.py": {"status": "??", "snapshot": "x"}}, "complete": True}
        result = change_report(before, after, {"changed_files": ["new.py"], "diff": "--- a/new.py\n+++ b/new.py\n@@ -1 +1 @@\n-old\n+new"})
        entries = {entry["path"]: entry for entry in result["files"]}
        self.assertEqual(entries["user.py"]["attribution"], "existing before task")
        self.assertTrue(entries["user.py"]["changed_again"])
        self.assertIn("author unknown", entries["new.py"]["attribution"])
        self.assertEqual((result["added"], result["removed"]), (1, 1))
        self.assertIn("existing before task", render_changes(result))
        self.assertIn("author unknown", render_changes(result))
        unknown = change_report(None, after, None)
        self.assertTrue(all(entry["attribution"] == "unknown attribution" for entry in unknown["files"]))

    def test_test_snapshot_becomes_stale_only_when_selected_scope_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text("first", encoding="utf-8")
            request = {"paths": ["app.py"], "start_directory": "tests", "pattern": "test*.py"}
            report = {"tests": [{"request": request, "status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 4, "snapshot_sha256": capture_snapshot(root, ["app.py"]).fingerprint}]}
            (root / "unrelated.py").write_text("x", encoding="utf-8")
            data = inspect_tests(root, report)
            self.assertEqual(data["batches"][0]["freshness"], "current")
            self.assertEqual(data["batches"][0]["outcome"], "passed")
            self.assertIn("skipped: not provided", render_tests(data))
            self.assertIn("passed · current", render_tests(data))
            self.assertNotIn("+00:00", render_tests(data))
            (root / "app.py").write_text("second", encoding="utf-8")
            self.assertIn("stale", inspect_tests(root, report)["batches"][0]["freshness"])
            self.assertIn("stale; revalidation required", render_tests(inspect_tests(root, report)))
            report["tests"][0]["request"]["paths"] = ["missing"]
            self.assertEqual(inspect_tests(root, report)["batches"][0]["freshness"], "unknown")
            self.assertIn("passed · unknown", render_tests(inspect_tests(root, report)))

    def test_observation_handles_unavailable_git_without_reading_sensitive_files(self):
        inspection = SimpleNamespace(workspace="unused", cancelled=lambda: False, git_status=lambda: {"status": "unavailable"})
        with patch("app.tui.task_evidence.capture_snapshot") as capture:
            result = observe_changes(inspection)
        capture.assert_not_called()
        self.assertFalse(result["complete"])
        self.assertEqual(inspect_tests("unused", None)["batches"], [])
