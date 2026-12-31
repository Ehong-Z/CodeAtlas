import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.cli.codeatlas import build_parser, cleanup_container_command, command_name, main
from app.cli.progress import format_event
from app.core.config import CodeAtlasConfig
from app.core.contract import canonical_outcome
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.controller import TuiController
from app.tui.state import Entry, TerminalState
from app.tui.views import render_view


SESSION = "cleanup-session"
OPERATION = "cleanup-operation"
TOKEN = "a" * 64
RESOURCE = {"container_id": "b" * 64, "name": "codeatlas-owned", "image": "sha256:" + "c" * 64}
PREVIEW = {"status": "cleanup_required", "resource": RESOURCE, "resource_status": "present", "confirmation": TOKEN, "requires_confirmation": True, "requires_reconciliation": True, "replayed": False}
CLEANED = {"status": "abandoned", "outcome": "unknown", "cleanup_confirmed": True, "requires_reconciliation": False, "replayed": False}


class ContainerCleanupCliTests(unittest.TestCase):
    def invoke(self, *, token=None, non_interactive=False, result=None):
        manager = Mock()
        manager.preview_cleanup.return_value = PREVIEW
        manager.cleanup_orphan.return_value = CLEANED if result is None else result
        backend, store = object(), object()
        arguments = SimpleNamespace(cleanup_container=[SESSION, OPERATION], confirm_cleanup=token, non_interactive=non_interactive)
        with patch("app.cli.codeatlas.RecoveryManager", return_value=manager), patch("app.cli.codeatlas.emit") as emit:
            code = cleanup_container_command(arguments, backend, store)
        return code, manager, emit, backend

    def test_preview_does_not_cleanup(self):
        code, manager, emit, backend = self.invoke()
        self.assertEqual(code, 3)
        manager.preview_cleanup.assert_called_once_with(SESSION, OPERATION, backend)
        manager.cleanup_orphan.assert_not_called()
        self.assertEqual(emit.call_args.args[0]["confirmation"], TOKEN)

    def test_explicit_token_is_forwarded_without_replaying(self):
        code, manager, emit, backend = self.invoke(token=TOKEN)
        self.assertEqual(code, 0)
        manager.preview_cleanup.assert_not_called()
        manager.cleanup_orphan.assert_called_once_with(SESSION, OPERATION, backend, TOKEN)
        self.assertEqual(emit.call_args.args[0]["outcome"], "unknown")
        self.assertFalse(emit.call_args.args[0]["replayed"])

    def test_non_interactive_token_remains_preview_only(self):
        code, manager, _, _ = self.invoke(token=TOKEN, non_interactive=True)
        self.assertEqual(code, 3)
        manager.preview_cleanup.assert_called_once()
        manager.cleanup_orphan.assert_not_called()

    def test_invalid_token_is_reported_without_success(self):
        code, manager, emit, _ = self.invoke(token="wrong", result={"status": "conflict", "requires_reconciliation": True, "error": {"code": "cleanup_confirmation_changed"}})
        self.assertEqual(code, 1)
        manager.cleanup_orphan.assert_called_once()
        self.assertEqual(emit.call_args.args[0]["status"], "conflict")

    def test_missing_store_reports_original_state_requirement(self):
        arguments = SimpleNamespace(cleanup_container=[SESSION, OPERATION], confirm_cleanup=TOKEN, non_interactive=False)
        with patch("app.cli.codeatlas.RecoveryManager") as manager, patch("app.cli.codeatlas.emit") as emit:
            self.assertEqual(cleanup_container_command(arguments, object(), None), 2)
        manager.assert_not_called()
        self.assertEqual(emit.call_args.args[0]["error"]["code"], "state_dir_required")

    def test_confirmation_modifier_requires_cleanup_command(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--confirm-cleanup", TOKEN, "--non-interactive"]), 2)
        self.assertEqual(json.loads(output.getvalue())["error"]["code"], "invalid_arguments")

    def test_command_and_outcome_keep_cleanup_separate_from_execution_success(self):
        arguments = build_parser().parse_args(["--cleanup-container", SESSION, OPERATION])
        self.assertEqual(command_name(arguments), "cleanup_container")
        self.assertEqual(canonical_outcome(PREVIEW, "cleanup_container"), "awaiting_approval")
        self.assertEqual(canonical_outcome(CLEANED, "cleanup_container"), "unknown")

    def test_progress_shows_bound_identity_and_numeric_metrics(self):
        text = format_event({"event_type": "result", "session_id": SESSION, "operation_id": OPERATION, **PREVIEW})
        self.assertIn(RESOURCE["container_id"], text)
        self.assertIn(RESOURCE["image"], text)
        self.assertIn("--confirm-cleanup " + TOKEN, text)
        text = format_event({"event_type": "operation_result", "diagnosis": {"category": "oom", "oom_killed": True}, "metrics": {"duration_ms": 12.5, "containers_created": 1, "docker_commands": 6, "snapshot_bytes": 2048}})
        self.assertIn("diagnosis=oom", text)
        self.assertIn("oom_killed=true", text)
        self.assertIn("duration_ms=12.5", text)


class ContainerCleanupTuiTests(unittest.TestCase):
    def controller(self):
        return TuiController(Path.cwd(), CodeAtlasConfig(), UnavailableBackend(), store=object())

    def test_worker_preview_does_not_cleanup(self):
        controller = self.controller()
        manager = Mock()
        manager.preview_cleanup.return_value = PREVIEW
        with patch("app.tui.controller.RecoveryManager", return_value=manager):
            controller._cleanup_container(SESSION, OPERATION, "")
        manager.cleanup_orphan.assert_not_called()
        event = controller.drain()[0]
        self.assertEqual(event["key"], f"container-cleanup:{SESSION} {OPERATION}")
        self.assertEqual(event["data"]["confirmation"], TOKEN)

    def test_cleanup_requires_explicit_new_session_and_keeps_original_unknown(self):
        controller = self.controller()
        manager = Mock()
        manager.cleanup_orphan.return_value = CLEANED
        with patch("app.tui.controller.RecoveryManager", return_value=manager):
            controller._cleanup_container(SESSION, OPERATION, TOKEN)
        manager.cleanup_orphan.assert_called_once_with(SESSION, OPERATION, controller.backend, TOKEN)
        self.assertFalse(controller.submit("continue old request"))
        self.assertFalse(controller.resume(SESSION))
        self.assertEqual(controller._last_status, "unknown")
        self.assertTrue(controller.new_session())
        self.assertEqual(controller.jobs.get_nowait(), ("new", None))

    def test_cleanup_command_validates_arguments_and_only_queues_explicit_confirmation(self):
        with create_pipe_input() as pipe:
            ui = TerminalUI(Path.cwd(), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            with patch.object(ui.controller, "cleanup_container", return_value=True) as cleanup:
                self.assertFalse(ui.command("/cleanup-container only-one"))
                cleanup.assert_not_called()
                self.assertTrue(ui.command(f"/cleanup-container {SESSION} {OPERATION}"))
                cleanup.assert_called_once_with(SESSION, OPERATION)
                cleanup.reset_mock()
                self.assertTrue(ui.command(f"/cleanup-container {SESSION} {OPERATION} {TOKEN}"))
                cleanup.assert_called_once_with(SESSION, OPERATION, TOKEN)
            self.assertEqual(ui.state.view, "container-cleanup")

    def test_preview_view_shows_full_identity_and_confirmation(self):
        state = TerminalState(argument=f"{SESSION} {OPERATION}")
        state.views[f"container-cleanup:{state.argument}"] = {**PREVIEW, "session_id": SESSION, "operation_id": OPERATION}
        text = render_view("container-cleanup", state, 200)
        self.assertIn(RESOURCE["container_id"], text)
        self.assertIn(RESOURCE["image"], text)
        self.assertIn(f"/cleanup-container {SESSION} {OPERATION} {TOKEN}", text)
        self.assertIn("Original outcome remains unknown", text)

    def test_partial_abandonment_prompts_metadata_reconciliation(self):
        state = TerminalState(argument=f"{SESSION} {OPERATION}")
        state.views[f"container-cleanup:{state.argument}"] = {"status": "abandoned", "requires_reconciliation": True, "next_action": "reconcile", "session_id": SESSION, "operation_id": OPERATION}
        text = render_view("container-cleanup", state, 200)
        self.assertIn(f"/reconcile {SESSION} {OPERATION}", text)
        self.assertNotIn("清理已确认", text)

    def test_tool_view_exposes_diagnosis_without_inferring_oom_from_exit_code(self):
        state = TerminalState(entries=[Entry("tool", "run_tests", key="run", status="failed")])
        state.details["run"] = {"tool_result": {"result": {"exit_code": 137, "diagnosis": {"category": "test_failed", "oom_killed": False}, "metrics": {"duration_ms": 42, "containers_created": 1}}}}
        text = render_view("tools", state, 160)
        self.assertIn("Sandbox diagnosis  test_failed", text)
        self.assertIn("Total duration 42ms", text)
        self.assertNotIn("Docker 已确认 OOMKilled", text)


if __name__ == "__main__":
    unittest.main()
