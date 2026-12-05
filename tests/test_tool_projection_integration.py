from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.agent.runner import run_task
from app.agent.spec import AgentSpec
from app.agent.chat import ChatRunner
from tests.fake_model import FakeModel
from app.tools.artifacts import ArtifactStore
from app.tools.registry import ReadOnlyToolRegistry
from tests.test_chat_runtime import call, response


class ToolProjectionIntegrationTests(unittest.TestCase):
    def test_partial_rules_preserve_valid_rules_and_file_errors(self):
        with tempfile.TemporaryDirectory() as directory, ArtifactStore(directory, "run-1") as store:
            Path(directory, "AGENTS.md").write_text("Root rules", encoding="utf-8")
            child = Path(directory, "child")
            child.mkdir()
            (child / "AGENTS.md").write_bytes(b"\xff")
            expected = ReadOnlyToolRegistry(directory).execute("rules", {"target": "child"})
            result = ReadOnlyToolRegistry(directory, artifact_store=store).execute("rules", {"target": "child"})
            self.assertEqual(expected["status"], "partial")
            self.assertEqual(result, expected)
            self.assertEqual(result["rules"][0]["content"], "Root rules")
            self.assertEqual(result["errors"][0]["code"], "invalid_utf8")

    def test_approval_unknown_survives_tiny_budget_with_bound_context(self):
        class Registry(ReadOnlyToolRegistry):
            def execute(self, name, arguments):
                return {"status": "awaiting_approval", "operation_id": "op-1"}

            def resolve_approval(self, operation_id, handler):
                self.assert_context = self.execution_context
                return {"status": "unknown", "operation_id": operation_id, "tests_run": None, "cleanup_confirmed": False, "error": {"code": "cleanup_unconfirmed"}, "output": "x" * 5000}

        for chat in (True, False):
            with self.subTest(chat=chat), tempfile.TemporaryDirectory() as directory:
                registry = Registry(directory)
                model = FakeModel([response(None, [call("run_tests", "{}")], "tool_calls")])
                spec = AgentSpec(max_output_chars=100)
                if chat:
                    runner = ChatRunner(model=model, workspace=directory, spec=spec, tool_registry=registry, approval_handler=lambda preview: True)
                    result = runner.ask("test")
                    messages = runner.messages
                else:
                    result = run_task("test", model=model, spec=spec, tool_registry=registry, approval_handler=lambda preview: True, workspace=directory)
                    messages = result.messages
                self.assertIsNotNone(registry.assert_context)
                self.assertEqual(result.status, "unknown")
                value = json.loads(next(message["content"] for message in messages if message["role"] == "tool"))
                self.assertEqual(value["error"]["code"], "cleanup_unconfirmed")

    def test_registry_retains_large_result_in_scoped_artifact(self):
        with tempfile.TemporaryDirectory() as directory, ArtifactStore(directory, "run-1") as store:
            Path(directory, "large.txt").write_text("visible" * 1000, encoding="utf-8")
            registry = ReadOnlyToolRegistry(directory, max_output_chars=600, artifact_store=store)
            result = registry.execute("read_file", {"path": "large.txt", "max_bytes": 10000})
            self.assertEqual(result["status"], "ok")
            self.assertTrue(result["truncated"])
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False)), 600)
            reference = result["artifacts"][0]
            self.assertEqual(store.read(reference["artifact_id"], workspace=directory, run_id="run-1")["content"], "visible" * 1000)

    def test_trusted_context_restores_and_progress_cannot_replace_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            events = []
            with registry.bind_context(run_id="run-1", call_id="call-1", on_progress=events.append):
                self.assertEqual(registry.execution_context["workspace"], str(Path(directory).resolve()))
                with registry.bind_context(run_id="run-2", call_id="call-2"):
                    self.assertEqual(registry.execution_context["call_id"], "call-2")
                registry.report_progress({"status": "ok", "run_id": "forged", "call_id": "forged", "text": "working"})
            self.assertIsNone(registry.execution_context)
            self.assertEqual(events[0]["run_id"], "run-1")
            self.assertEqual(events[0]["call_id"], "call-1")

    def test_execution_domain_mismatch_fails_before_operation(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            registry._specs["list_files"] = replace(registry._specs["list_files"], execution_domain="execution_gate")
            with patch("app.tools.registry.list_files") as operation:
                result = registry.execute("list_files", {})
            operation.assert_not_called()
            self.assertEqual(result["error"]["code"], "execution_domain_denied")

    def test_context_restores_after_failure_and_rejects_model_supplied_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            with self.assertRaises(RuntimeError):
                with registry.bind_context(run_id="run-1", call_id="call-1"):
                    raise RuntimeError("failure")
            self.assertIsNone(registry.execution_context)
            result = registry.execute("list_files", {"run_id": "forged"})
            self.assertEqual(result["status"], "denied")

    def test_runtime_binds_host_call_identity_and_emits_progress(self):
        for chat in (True, False):
            with self.subTest(chat=chat), tempfile.TemporaryDirectory() as directory:
                registry = ReadOnlyToolRegistry(directory)
                model = FakeModel([response(None, [call("list_files", "{}")], "tool_calls"), response("done")])
                if chat:
                    result = ChatRunner(model=model, workspace=directory, tool_registry=registry).ask("list")
                else:
                    result = run_task("list", model=model, tool_registry=registry, workspace=directory)
                progress = [event for event in result.events if event["type"] == "tool_progress"]
                self.assertEqual(len(progress), 2)
                self.assertEqual(progress[0]["call_id"], "call_one")
                self.assertIsNone(registry.execution_context)

    def test_both_runtimes_project_final_result_and_reject_invalid_values(self):
        class Registry:
            def schemas(self):
                return []

            def execute(self, name, arguments):
                return {"status": "ok", "content": float("nan")}

        for chat in (True, False):
            with self.subTest(chat=chat), tempfile.TemporaryDirectory() as directory:
                model = FakeModel([response(None, [call()], "tool_calls"), response("done")])
                if chat:
                    details = []
                    runner = ChatRunner(model=model, workspace=directory, tool_registry=Registry(), on_detail=details.append)
                    runner.ask("read")
                    messages = runner.messages
                    detail = next(event for event in details if event["type"] == "tool_result")
                    self.assertEqual(json.loads(detail["result"])["error"]["code"], "invalid_tool_result")
                else:
                    messages = run_task("read", model=model, tool_registry=Registry(), workspace=directory).messages
                result = json.loads(next(message["content"] for message in messages if message["role"] == "tool"))
                self.assertEqual(result["error"]["code"], "invalid_tool_result")
