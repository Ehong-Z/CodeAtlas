import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.agent.persistence import _TRANSITIONS
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.state import TerminalState
from app.tui.text import cell_width
from app.tui.views import EXPLAIN_SECTIONS, render_view
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class StateRulesPresentationTests(unittest.TestCase):
    def test_rules_show_exact_allowed_transitions_in_stable_order(self):
        text = render_view("explain", TerminalState(argument="state", status="running"), 80)
        self.assertIn("Operation states · Transition rules\nAllowed transitions are shown below.", text)
        self.assertEqual([line for line in text.splitlines() if "→" in line], [
            "Proposed  → Approved / Cancelled", "Approved  → Executing / Cancelled",
            "Executing  → Succeeded / Failed / Cancelled / Unknown"])
        self.assertIn("Terminal states: Succeeded / Failed / Cancelled / Unknown.", text)
        self.assertIn("Unknown outcomes need reconciliation; cancellation does not undo side effects.", text.replace("\n", ""))
        self.assertIn("Recorded evidence: /tools or /session ID", text)
        self.assertNotIn("当前聊天状态", text)
        self.assertNotIn("running", text)
        self.assertNotIn("┌", text)
        self.assertEqual(dict(EXPLAIN_SECTIONS)["state"], "Operation states · Transition rules")

    def test_rules_read_current_definitions_and_sanitize_unknown_state_names(self):
        transitions = {"executing": {"succeeded", "future\x1b[2Jstate"}, "proposed": {"executing"}, "succeeded": set()}
        with patch.dict(_TRANSITIONS, transitions, clear=True):
            text = render_view("explain", TerminalState(argument="state"), 80)
        self.assertIn("Proposed  → Executing", text)
        self.assertIn("Executing  → Succeeded / futurestate", text)
        self.assertIn("Terminal states: Succeeded / futurestate.", text)
        self.assertNotIn("Approved", text)
        self.assertNotIn("Cancelled /", text)
        self.assertNotIn("Succeeded  →", text)
        self.assertNotIn("\x1b", text)

    def test_rules_fit_terminal_width_and_stack_narrow_transitions(self):
        state = TerminalState(argument="state")
        for width in (40, 59, 60, 80, 120):
            with self.subTest(width=width):
                text = render_view("explain", state, width)
                self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
                self.assertEqual("Proposed\n  → " in text, width < 60)
                if width >= 80:
                    self.assertLessEqual(len(text.splitlines()), 12)


class StateRulesInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_entry_back_scroll_and_draft_without_work_requests(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.app.ttimeoutlen = .01
            ui.app.timeoutlen = .05
            ui.draft.buffer.document = Document("保留中文草稿", 2)
            ui.state.notice = "Inspection complete; actual observation time shown"
            with patch.object(ui.controller, "submit") as submit, patch.object(ui.controller, "request_view") as request:
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.app.is_running)
                    self.assertTrue(ui.command("/explain"))
                    ui.app.invalidate()
                    pipe.send_text("state\r")
                    await wait_until(lambda: not ui.palette_open and "Allowed transitions are shown below." in ui.body.text)
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    self.assertEqual(ui._status().strip(), "State rules · Esc back")
                    for columns in (40, 80, 120):
                        output.columns = columns
                        ui.app.invalidate()
                        await wait_until(lambda: all(cell_width(line) <= columns - 4 for line in ui.body.text.splitlines()))
                        pipe.send_bytes(b"\x1b[6~\x1b[5~")
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.draft.text, "保留中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertNotIn("规则说明", ui._status())
                    self.assertTrue(ui.command("/explain state"))
                    ui.app.invalidate()
                    await wait_until(lambda: "Allowed transitions are shown below." in ui.body.text)
                    submit.assert_not_called()
                    request.assert_not_called()
                    self.assertFalse(ui.controller.active.is_set())
                finally:
                    await finish(ui, task)

    async def test_status_preserves_runtime_errors_unknown_results_and_approval_priority(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.buffer.document = Document("保留草稿", 2)
            try:
                self.assertTrue(ui.command("/explain state"))
                ui.state.apply({"type": "view_loaded", "key": "status", "data": {"status": "ok"}})
                self.assertEqual(ui._status().strip(), "State rules · Esc back")
                ui.state.apply({"type": "worker_error", "error_code": "fixture_error", "message": "保留真实运行错误"})
                self.assertIn("fixture_error: 保留真实运行错误", ui._status())
                self.assertTrue(ui.command("/explain state"))
                self.assertIn("保留真实运行错误", ui._status())
                ui.state.error, ui.state.notice = "", ""
                ui.state.status, ui.state.operation_session_id = "unknown", "operation-session"
                self.assertIn("/reconcile inspect outcome", ui._status())
                self.assertIn("Unknown outcome", ui._status())
                ui.state.status, ui.state.operation_session_id = "incomplete", None
                ui.controller.active.set()
                self.assertIn("Running", ui._status())
                ui.controller.active.clear()
                ui.state.view, ui.state.argument = "approval", ""
                ui.state.apply({"type": "approval", "preview": {"operation": {"operation_id": "exact-id"}}})
                ui.app.layout.focus(ui.approval)
                notice = ui.state.notice
                self.assertFalse(ui.command("/explain state"))
                self.assertEqual(ui.state.view, "approval")
                self.assertEqual(ui.state.notice, notice)
                self.assertTrue(ui.app.layout.has_focus(ui.approval))
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                self.assertIn("Awaiting approval", ui._status())
            finally:
                ui.controller.active.clear()
                ui.controller.shutdown(wait=True)
