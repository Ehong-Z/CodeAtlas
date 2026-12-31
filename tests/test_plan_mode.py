import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from copy import deepcopy
from unittest.mock import Mock, patch
from contextlib import redirect_stdout, redirect_stderr

from app.agent.chat import ChatRunner, create_chat_gate
from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore, PersistenceConflict
from app.agent.plan import PLAN_EXAMPLE, PlanState, scope_check
from app.agent.spec import AgentSpec
from app.core.config import CodeAtlasConfig, ConfigurationError, load_cli_settings
from app.cli.codeatlas import main
from app.tools.chat import ChatToolRegistry
from app.tools.registry import ReadOnlyToolRegistry
from app.tools.spec import ToolSpec
from tests.fake_model import FakeModel
from tests.test_coding_workflow import FixtureBackend, response
from tests.test_phase6a_cli import TerminalBuffer
from app.tui.controller import TuiController


class PlanModeTests(unittest.TestCase):
    def test_published_document_cannot_reuse_approval_after_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            (root / "tests").mkdir()
            for field, value in (("goal", "changed"), ("paths", ["."]),
                                 ("capabilities", ["run_tests"])):
                with self.subTest(field=field):
                    plan = PlanState()
                    plan.publish(json.dumps(deepcopy(PLAN_EXAMPLE)), reason="original",
                                 workspace=root, spec=AgentSpec())
                    command = "execute 1 " + plan.versions[-1]["digest"]
                    plan.versions[-1]["document"][field] = value
                    with self.assertRaisesRegex(ValueError, "Plan changed"):
                        plan.approved_document(command, workspace=root, spec=AgentSpec())
                    self.assertEqual(plan.phase, "awaiting_approval")

    def test_version_requires_exact_digest_and_planning_registry_is_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            (root / "tests").mkdir()
            plan = PlanState()
            document = {
                "goal": "fix",
                "steps": [{"id": "inspect", "role": "main", "description": "do", "depends_on": []}],
                "paths": ["app", "tests"], "capabilities": ["propose_patch", "run_tests"],
                "acceptance": ["tests pass"], "risks": ["none"],
                "budget": {"max_model_turns": 8, "max_tool_calls": 16, "max_output_chars": 12000, "max_repair_attempts": 2},
            }
            plan.publish(json.dumps(document), reason="initial", workspace=root, spec=AgentSpec())
            with self.assertRaises(ValueError):
                plan.approved_document("execute 1 bad", workspace=root, spec=AgentSpec())
            registry = ReadOnlyToolRegistry(root)
            with registry.restrict_tools({"read_file"}):
                self.assertEqual(registry.execute("propose_patch", {"changes": []})["error"]["code"], "unknown_tool")

    def test_manifest_declares_plan_capability_without_authorizing_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            manifests = ReadOnlyToolRegistry(Path(directory)).manifests()
            read_file = next(item for item in manifests if item["name"] == "read_file")
            self.assertTrue(read_file["allowed_in_plan"])
            self.assertEqual(read_file["capabilities"]["write_scope"], "none")

    def test_disabled_tool_has_no_schema_and_cannot_be_called(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory, enabled_tools=["list_files"])
            self.assertEqual([item["name"] for item in registry.schemas()], ["list_files"])
            self.assertEqual(registry.execute("read_file", {"path": "file"})["error"]["code"], "unknown_tool")
            self.assertEqual(registry.registry_boundary_check(), {"list_files": True})

    def test_tool_config_toml_environment_and_empty_allowlist(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.toml"
            config.write_text('[codeatlas]\nenabled_tools = ["list_files", "read_file"]\n', encoding="utf-8")
            selected = load_cli_settings({}, {}, config_path=config, cwd=root)
            self.assertEqual(selected.config.enabled_tools, ("list_files", "read_file"))
            selected = load_cli_settings({}, {"CODEATLAS_ENABLED_TOOLS": ""}, config_path=config, cwd=root)
            self.assertEqual(selected.config.enabled_tools, ())
            with self.assertRaises(ConfigurationError):
                CodeAtlasConfig(enabled_tools=("read_file", "read_file"))


class PlanRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_module.py").write_text("", encoding="utf-8")
        self.target = self.workspace / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.document = deepcopy(PLAN_EXAMPLE)
        self.document["paths"] = ["module.py", "tests"]

    def document_response(self):
        result = response()
        result["choices"][0]["message"]["content"] = json.dumps(self.document)
        return result

    def patch_response(self, path="module.py"):
        return response("propose_patch", {"changes": [{"path": path, "base_sha256": hashlib.sha256(b"value = 1\n").hexdigest(), "content": "value = 2\n"}]}, "patch")

    def runner(self, responses, *, extra_tools=(), **kwargs):
        backend = FixtureBackend([0])
        gate = create_chat_gate(self.workspace, backend, actor="test", run_id="plan-test")
        self.addCleanup(gate.close)
        registry = ChatToolRegistry(gate, extra_tools=extra_tools)
        model = FakeModel(responses)
        runner = ChatRunner(model=model, workspace=self.workspace, tool_registry=registry, **kwargs)
        return runner, backend

    def test_planning_saves_version_then_execution_still_requires_two_approvals(self):
        approvals = []
        runner, backend = self.runner([self.document_response(), self.patch_response(), response("run_tests", {"paths": ["module.py", "tests"]}, "tests"), response()], approval_handler=lambda preview: approvals.append(preview) or True)
        planned = runner.ask("/plan fix calculator")
        self.assertEqual(planned.status, "awaiting_approval")
        self.assertEqual(approvals, [])
        self.assertEqual(self.target.read_text(), "value = 1\n")
        command = json.loads(planned.answer)["execute_command"]
        turn = runner.ask(command)
        self.assertEqual(turn.status, "completed")
        self.assertEqual(len(approvals), 2)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(runner.plan.phase, "review")
        self.assertTrue(any(item.get("content") == command for item in runner.messages))

    def test_test_only_plan_completes_without_claiming_verified_changes(self):
        self.document["capabilities"] = ["run_tests"]
        approvals = []
        runner, backend = self.runner([self.document_response(), response("run_tests", {"paths": ["module.py", "tests"]}), response()], approval_handler=lambda preview: approvals.append(preview) or True)
        planned = runner.ask("/plan verify only")
        turn = runner.ask(json.loads(planned.answer)["execute_command"])
        self.assertEqual(turn.status, "completed")
        self.assertTrue(turn.completion_report["is_complete"])
        self.assertTrue(turn.completion_report["goal_coverage"]["targeted_tests_verified"])
        self.assertFalse(turn.completion_report["goal_coverage"]["changes_verified"])
        self.assertFalse(turn.completion_report["goal_coverage"]["business_semantics_proven"])
        self.assertEqual(turn.completion_report["changed_files"], [])
        self.assertEqual(len(approvals), 1)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(self.target.read_text(), "value = 1\n")

    def test_changed_published_plan_stops_before_model_or_approval(self):
        approval = Mock(return_value=True)
        runner, backend = self.runner([self.document_response(), self.patch_response()],
                                      approval_handler=approval)
        planned = runner.ask("/plan fix")
        command = json.loads(planned.answer)["execute_command"]
        requests = len(runner.model.requests)
        runner.plan.versions[-1]["document"]["paths"] = ["."]
        rejected = runner.ask(command)
        self.assertEqual(rejected.error_code, "invalid_plan")
        self.assertEqual(len(runner.model.requests), requests)
        approval.assert_not_called()
        self.assertEqual(backend.calls, 0)
        self.assertEqual(self.target.read_text(), "value = 1\n")

    def test_write_capable_plan_still_requires_a_verified_change(self):
        runner, _ = self.runner([self.document_response(), response("run_tests", {"paths": ["module.py", "tests"]}), response()], approval_handler=lambda preview: True)
        planned = runner.ask("/plan change and verify")
        turn = runner.ask(json.loads(planned.answer)["execute_command"])
        self.assertEqual(turn.status, "incomplete")
        self.assertIn("no_successful_patch", turn.completion_report["unverified"])
        self.assertIn("no_net_changes", turn.completion_report["unverified"])

    def test_task_style_tool_restriction_completes_test_only_turn(self):
        runner, _ = self.runner([response("run_tests", {"paths": ["module.py", "tests"]}), response()], approval_handler=lambda preview: True)
        with runner.tool_registry.restrict_tools({"read_file", "run_tests"}):
            turn = runner.ask("Verify this snapshot without editing")
        self.assertEqual(turn.status, "completed")
        self.assertTrue(turn.completion_report["is_complete"])

    def test_test_only_failed_tests_do_not_complete(self):
        runner, backend = self.runner([response("run_tests", {"paths": ["module.py", "tests"]}), response()], approval_handler=lambda preview: True)
        backend.outcomes = [1]
        with runner.tool_registry.restrict_tools({"run_tests"}):
            turn = runner.ask("Verify only")
        self.assertNotEqual(turn.status, "completed")
        self.assertFalse(turn.completion_report["is_complete"])
        self.assertIn("latest_test_not_verified", turn.completion_report["unverified"])

    def test_test_only_completion_rejects_changed_snapshot_or_missing_tests(self):
        from app.agent.completion import build_completion_report
        runner, _ = self.runner([response("run_tests", {"paths": ["module.py", "tests"]}), response()], approval_handler=lambda preview: True)
        gate = runner.tool_registry.gate
        self.assertIn("tests_not_executed", build_completion_report("verify", gate, require_changes=False)["unverified"])
        with runner.tool_registry.restrict_tools({"run_tests"}):
            self.assertEqual(runner.ask("Verify only").status, "completed")
        self.target.write_text("value = 3\n", encoding="utf-8")
        report = build_completion_report("verify", gate, require_changes=False)
        self.assertFalse(report["is_complete"])
        self.assertIn("tested_snapshot_changed", report["unverified"])

    def test_planning_rejects_hidden_patch_even_when_model_calls_it(self):
        approval = Mock(return_value=True)
        runner, backend = self.runner([self.patch_response()], approval_handler=approval)
        turn = runner.ask("/plan fix")
        self.assertNotEqual(turn.status, "completed")
        approval.assert_not_called()
        self.assertEqual(backend.calls, 0)
        self.assertEqual(self.target.read_text(), "value = 1\n")
        results = [json.loads(item["content"]) for item in runner.messages if item["role"] == "tool"]
        self.assertEqual(results[0]["error"]["code"], "plan_scope_denied")

    def test_untrusted_extension_is_excluded_from_plan(self):
        execute = Mock(return_value={"status": "ok"})
        extra = ToolSpec("extension", "extension", {"type": "object", "properties": {}}, execute, read_scope="workspace", write_scope="none", network="none", credentials="none", cleanup="not_required")
        runner, _ = self.runner([response("extension", {}, "extra"), self.document_response()], extra_tools=[extra])
        runner.ask("/plan fix")
        execute.assert_not_called()

    def test_revised_version_rejects_old_approval_and_records_change(self):
        runner, _ = self.runner([self.document_response(), self.document_response()])
        first = runner.ask("/plan fix")
        old_command = json.loads(first.answer)["execute_command"]
        revised = runner.ask("/plan add explanation")
        self.assertEqual(json.loads(revised.answer)["versions"][-1]["reason"], "add explanation")
        calls = len(runner.model.requests)
        rejected = runner.ask(old_command)
        self.assertEqual(rejected.error_code, "invalid_plan")
        self.assertEqual(len(runner.model.requests), calls)

    def test_execution_rejects_path_expansion_before_proposal(self):
        (self.workspace / "other.py").write_bytes(b"value = 1\n")
        approval = Mock(return_value=True)
        runner, _ = self.runner([self.document_response(), self.patch_response("other.py")], approval_handler=approval)
        plan = runner.ask("/plan fix")
        runner.ask(json.loads(plan.answer)["execute_command"])
        approval.assert_not_called()
        self.assertEqual((self.workspace / "other.py").read_text(), "value = 1\n")

    def test_snapshot_scope_and_nested_restrictions_cannot_expand(self):
        registry = ReadOnlyToolRegistry(self.workspace)
        with registry.restrict_tools({"read_file"}):
            with registry.restrict_tools({"list_files", "read_file"}):
                self.assertEqual([item["name"] for item in registry.schemas()], ["read_file"])
        check = scope_check(self.workspace, self.document)
        self.assertFalse(check("run_tests", {"paths": ["."]}))
        self.assertTrue(check("run_tests", {"paths": ["tests"]}))

    def test_bad_model_document_keeps_plan_read_only_and_rejects_execution(self):
        self.document["capabilities"] = ["run_command"]
        runner, _ = self.runner([self.document_response()])
        self.assertEqual(runner.ask("/plan fix").error_code, "invalid_plan")
        self.assertEqual(runner.plan.phase, "planning")
        self.assertEqual(runner.ask("/plan execute 1 bad").error_code, "invalid_plan")

    def test_single_fenced_document_allows_explanation_but_not_multiple_plans(self):
        result = self.document_response()
        result["choices"][0]["message"]["content"] = "调查完成。\n```json\n" + json.dumps(self.document) + "\n```"
        runner, _ = self.runner([result])
        self.assertEqual(runner.ask("/plan fix").status, "awaiting_approval")
        plan = PlanState()
        with self.assertRaises(ValueError):
            plan.publish(result["choices"][0]["message"]["content"] * 2, reason="ambiguous", workspace=self.workspace, spec=AgentSpec())

    def test_invalid_plan_keeps_actual_model_and_tool_counts(self):
        runner, _ = self.runner([response("read_file", {"path": "app_missing.py"}, "read"), response()])
        turn = runner.ask("/plan fix")
        self.assertEqual(turn.error_code, "invalid_plan")
        self.assertEqual(turn.model_calls, 2)
        self.assertEqual(turn.tool_calls, 1)

    def test_plan_survives_sqlite_resume_without_execution_authority(self):
        with SQLiteStore(self.root / "state", workspace=self.workspace) as store:
            conversation = ChatConversation(store=store, workspace=self.workspace)
            plan = conversation.plan
            plan.publish(json.dumps(self.document), reason="first", workspace=self.workspace, spec=AgentSpec())
            plan.phase = "executing"
            conversation.save(messages=conversation.messages, turns=0)
            resumed = ChatConversation(store=store, workspace=self.workspace, session_id=conversation.session_id)
            self.assertEqual(resumed.plan.phase, "awaiting_approval")
            self.assertEqual(resumed.plan.versions, plan.versions)
            runner, backend = self.runner([], plan_state=resumed.plan)
            self.assertEqual(runner.ask("/plan show").model_calls, 0)
            self.assertEqual(backend.calls, 0)
            self.assertEqual(self.target.read_text(), "value = 1\n")
            resumed.save(messages=resumed.messages, turns=0)
            with self.assertRaises(PersistenceConflict):
                conversation.save(messages=conversation.messages, turns=0)

    def test_cancelled_planning_cannot_publish_or_execute(self):
        runner, _ = self.runner([self.document_response()])
        turn = runner.ask("/plan fix", cancelled=lambda: True)
        self.assertEqual(turn.status, "cancelled")
        self.assertEqual(runner.plan.versions, [])
        self.assertEqual(runner.ask("/plan execute 1 bad").error_code, "invalid_plan")

    def test_cli_and_tui_return_same_plan_version_and_digest(self):
        stdout, stderr = TerminalBuffer(tty=False), TerminalBuffer(tty=False)
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.build_chat_model", return_value=FakeModel([self.document_response()])):
            code = main(["--workspace", str(self.workspace), "--chat", "--no-persist", "--prompt", "/plan fix"])
        self.assertEqual(code, 3)
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        cli_plan = json.loads(next(item["answer"] for item in events if item["event_type"] == "chat_turn"))
        controller = TuiController(self.workspace, CodeAtlasConfig(), FixtureBackend([]), model_factory=lambda: FakeModel([self.document_response()]))
        controller._initialize()
        controller._ask("/plan fix")
        tui_events = list(controller.events.queue)
        completed = next(item for item in tui_events if item["type"] == "turn_completed")
        self.assertEqual(completed["status"], "awaiting_approval")
        self.assertEqual(json.loads(completed["answer"]), cli_plan)


if __name__ == "__main__":
    unittest.main()
