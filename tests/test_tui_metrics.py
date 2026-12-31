import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.agent.conversation import ChatConversation, ConversationError
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.state import TerminalState
from app.tui.text import cell_width
from app.tui.views import COMMANDS, render_view
from tests import test_recovery
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class MetricsTests(unittest.TestCase):
    def state(self):
        state = TerminalState()
        state.views["budgets"] = {"max_model_turns": 10, "max_tool_calls": 20, "max_output_chars": 1000}
        return state

    def test_overview_is_compact_and_charts_only_render_when_expanded(self):
        state = self.state()
        with patch("app.tui.views.line_chart", return_value="Rate") as chart:
            text = render_view("metrics", state)
            chart.assert_not_called()
            self.assertIn("No run records", text)
            self.assertIn("Model calls  Unknown / 10", text)
            self.assertIn("Configured limit", text)
            self.assertIn("not lifetime totals", text)
            self.assertLess(len(text.splitlines()), 15)
            self.assertNotIn("tokens", text)
            state.metrics_expanded = True
            text = render_view("metrics", state)
            chart.assert_called_once()
            self.assertIn("Rate", text)
            self.assertIn("Activity unavailable", text)

    def test_budgets_use_latest_task_and_actual_limits_and_exclude_proposed_tools(self):
        state = self.state()
        state.events.extend([
            {"type": "run_finished", "turn_id": "old", "model_calls": 9, "tool_calls": 19, "output_chars": 990},
            {"type": "turn_started", "prompt": "new"},
            {"type": "run_started", "turn_id": "new", "max_model_turns": 8, "max_tool_calls": 16,
             "max_output_chars": 800, "model_calls": 0, "tool_calls": 0, "output_chars": 0},
            {"type": "model_finished", "turn_id": "new", "model_calls": 1, "tool_calls": 5,
             "remaining_tool_calls": 16, "output_chars": 80},
        ])
        text = render_view("metrics", state)
        self.assertIn("Model calls  1 / 8", text)
        self.assertIn("Tool calls  0 / 16 · 0%", text)
        self.assertIn("Output chars  80 / 800 · 10%", text)
        self.assertNotIn("Configured limit", text)
        state.last_run = {"turn_id": "old", "model_calls": 9}
        state.events.append({"type": "turn_started", "prompt": "next"})
        text = render_view("metrics", state)
        self.assertIn("Model calls  Unknown / 10", text)
        self.assertIn("Output chars  Unknown", text)

    def test_replayed_partial_run_uses_only_its_counters_and_recorded_zero(self):
        state = self.state()
        state.events.extend([
            {"type": "tool_finished", "turn_id": "old", "tool_calls": 19},
            {"type": "model_finished", "turn_id": "new", "model_calls": 1, "tool_calls": 7},
        ])
        state.last_run = {"turn_id": "new", "model_calls": 2, "tool_calls": 0, "output_chars": 0}
        text = render_view("metrics", state)
        self.assertIn("Model calls  2 / 10", text)
        self.assertIn("Tool calls  0 / 20", text)
        self.assertIn("Output chars  0 / 1000", text)
        self.assertNotIn("19 /", text)
        state.last_run = None
        state.events[-1]["remaining_tool_calls"] = 10
        self.assertIn("Tool calls  Unknown / 20", render_view("metrics", state))

    def test_invalid_samples_are_not_charted_and_layouts_fit(self):
        state = self.state()
        state.metrics_expanded = True
        state.events.append({"type": "run_started", "model_calls": False, "max_model_turns": float("nan")})
        for value in (False, float("nan"), float("inf"), -1):
            state.events.append({"type": "model_finished", "duration_ms": value, "model_calls": value})
            state.events.append({"type": "model_sample", "duration_ms": 100, "delta_chars": value})
        for width in (40, 80, 120):
            text = render_view("metrics", state, width)
            self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
            self.assertIn("0 recorded samples", text)
            self.assertNotIn("nan", text)
            self.assertNotIn("inf", text)
        state.apply({"type": "conversation"})
        self.assertFalse(state.metrics_expanded)

    def test_reconciliation_view_is_bounded_and_keeps_unknown_distinct_from_match(self):
        state = TerminalState(view="reconciliation", argument="ops", status="unknown")
        state.views["reconciliation:ops"] = {"status": "ok", "truncated": True, "operations": [
            {"status": "succeeded", "operation_id": "done", "action": "apply_patch"},
            {"status": "unknown", "operation_id": "pending", "action": "apply_patch"}]}
        state.views["reconciliation-result:ops"] = {"status": "unknown", "operation_id": "pending",
            "workspace_check": "matched", "requires_reconciliation": True, "replayed": False}
        for width in (40, 80, 120):
            text = render_view("reconciliation", state, width)
            self.assertIn("pending", text)
            self.assertNotIn("done", text)
            self.assertIn("matched", text)
            self.assertIn("Outcome remains unknown", text)
            self.assertIn("Truncated", text.replace("\n", ""))
            self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
        state.views["reconciliation:ops"]["operations"] = []
        self.assertIn("other outcomes may still be unknown", render_view("reconciliation", state))


class MetricsInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_metrics_enter_escape_preserve_draft_and_defer_activity_read(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            draft = Document("保留中文任务", 3)
            ui.draft.buffer.document = draft
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "submit") as submit, patch.object(ui.controller, "request_view", return_value=True) as request:
                    self.assertTrue(ui.command("/metrics"))
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    request.assert_not_called()
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.metrics_expanded)
                    request.assert_called_once_with("activity")
                    ui.state.views["activity"] = {"status": "ok", "events": [], "truncated": True}
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui.state.metrics_expanded)
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.metrics_expanded)
                    self.assertEqual(request.call_count, 1)
                    ui.state.apply({"type": "run_finished", "turn_id": "new-run"})
                    self.assertNotIn("activity", ui.state.views)
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui.state.metrics_expanded)
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.metrics_expanded)
                    self.assertEqual(request.call_count, 2)
                    pipe.send_text("\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.draft.buffer.document, draft)
                    ui.state.approval = {"operation": {"operation_id": "pending"}}
                    self.assertFalse(ui.command("/metrics"))
                    self.assertFalse(ui.command("/reconcile ops op"))
                    submit.assert_not_called()
            finally:
                await finish(ui, task)

    async def test_reconcile_menu_is_contextual_and_manual_command_survives_busy_rejection(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            self.assertNotIn("/reconcile", dict(COMMANDS))
            self.assertNotIn("/reconcile", dict(ui._filtered_commands()))
            ui.state.status, ui.state.operation_session_id = "unknown", "ops"
            self.assertIn("/reconcile", dict(ui._filtered_commands()))
            self.assertIn("inspect outcome", ui._status())
            ui.draft.buffer.document = Document("保留草稿", 2)
            with patch.object(ui.controller, "request_view", return_value=False):
                self.assertFalse(ui.command("/reconcile"))
            self.assertEqual(ui.state.view, "chat")
            self.assertEqual(ui.draft.buffer.document, Document("保留草稿", 2))
            ui.state.status = "completed"
            ui._menu_text("/reconcile manual-session manual-op")
            self.assertIn("/reconcile", dict(ui._filtered_commands()))
            with patch.object(ui.controller, "reconcile", return_value=False):
                self.assertFalse(ui.command(ui.draft.text))
            self.assertEqual(ui.state.view, "chat")
            with patch.object(ui.controller, "reconcile", return_value=True) as reconcile:
                self.assertTrue(ui.command(ui.draft.text))
                reconcile.assert_called_once_with("manual-session", "manual-op")
            self.assertEqual(ui.state.argument, "manual-session")
            self.assertTrue(ui.app.layout.has_focus(ui.body))

    async def test_failed_resume_selects_real_operation_and_never_reexecutes_it(self):
        fixture = test_recovery.RecoveryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.operation(status="executing")
        conversation = ChatConversation(store=fixture.store, workspace=fixture.workspace)
        conversation.link_operation_session(fixture.session_id)
        with self.assertRaises(ConversationError) as caught:
            ChatConversation(store=fixture.store, workspace=fixture.workspace, session_id=conversation.session_id)
        self.assertEqual(caught.exception.operation_session_id, fixture.session_id)
        before = fixture.target.read_bytes()
        with create_pipe_input() as pipe:
            backend = UnavailableBackend()
            ui = TerminalUI(fixture.workspace, CodeAtlasConfig(), backend, store=fixture.store, input=pipe, output=Output())
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running and ui.state.session_id is not None)
                self.assertTrue(ui.command("/resume " + conversation.session_id))
                await wait_until(lambda: ui.state.status == "unknown" and not ui.controller.active.is_set())
                self.assertEqual(ui.state.operation_session_id, fixture.session_id)
                ui.draft.buffer.document = Document("核对后继续的草稿", 4)
                self.assertTrue(ui.command("/reconcile"))
                await wait_until(lambda: len(ui._selectable_rows()) == 1 and not ui.controller.active.is_set())
                self.assertEqual(ui._selectable_rows()[0]["operation_id"], "operation-recovery")
                pipe.send_text("\r")
                await wait_until(lambda: "Reconciliation result" in ui.body.text and not ui.controller.active.is_set())
                result = ui.state.views["reconciliation-result:" + fixture.session_id]
                self.assertEqual(result["status"], "unknown")
                self.assertFalse(result["replayed"])
                self.assertFalse(ui.controller.submit("must stay blocked"))
                self.assertFalse(ui.controller.new_session())
                self.assertEqual(fixture.target.read_bytes(), before)
                self.assertEqual(ui.draft.buffer.document, Document("核对后继续的草稿", 4))
                pipe.send_text("\x1b")
                await wait_until(lambda: ui.state.view == "chat")
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
            finally:
                await finish(ui, task)
