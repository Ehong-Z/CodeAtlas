import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.agent.conversation import CHAT_POLICY_VERSION
from app.tui.application import TerminalUI
from app.tui.text import cell_width
from tests.test_tui_input import wait_until


class Output(DummyOutput):
    columns, rows = 120, 32

    def get_size(self):
        return Size(rows=self.rows, columns=self.columns)


def listing():
    return {"status": "ok", "source": "session_store", "observed_at": "2026-11-27T00:00:00Z", "sessions": [
        {"session_id": f"session-{i}", "title": f"修复界面 {i}", "updated_at": 100 - i,
         "policy_version": CHAT_POLICY_VERSION, "status": "completed"} for i in range(35)]}


def detail(root, identifier, **changes):
    return {"status": "ok", "read_only": True, "session": {"session_id": identifier,
        "workspace": str(root), "policy_version": CHAT_POLICY_VERSION, "status": "completed", **changes},
        "events": [{"type": "run_finished", "answer": "已修复中文界面\n" * 100}], "operations": [], "checkpoints": [], "receipts": []}


async def finish(ui, task):
    ui.controller.shutdown(wait=True)
    if not task.done():
        ui.app.exit()
    await task


class SessionPickerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        locks = tempfile.TemporaryDirectory()
        self.addCleanup(locks.cleanup)
        owner = patch("app.core.workspace_lock.ownership_root", return_value=Path(locks.name) / "ownership")
        owner.start()
        self.addCleanup(owner.stop)

    def ui(self, directory, pipe):
        return TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())

    async def test_search_preview_cancel_preserves_query_selection_draft_cursor_and_focus(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            ui.draft.text = "保留中文草稿"
            ui.draft.buffer.cursor_position = 2
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as read, patch.object(ui.controller, "resume") as resume:
                    ui.command("/sessions")
                    panel = ui.session_picker
                    self.assertTrue(ui.app.layout.has_focus(panel.query))
                    read.assert_called_once_with("sessions", "")
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": listing()})
                    pipe.send_text("界面 1")
                    await wait_until(lambda: panel.query.text == "界面 1")
                    self.assertEqual(len(panel._items()), 13)
                    pipe.send_text("\x1b[B")
                    await wait_until(lambda: panel.index == 1)
                    chosen = panel._items()[1]["session_id"]
                    pipe.send_text("\r")
                    await wait_until(lambda: panel.selected is not None)
                    read.assert_called_with("session", chosen)
                    self.assertIsNone(panel.detail)
                    resume.assert_not_called()
                    panel.observe({"type": "view_loaded", "key": "session:" + chosen, "data": detail(directory, chosen)})
                    self.assertIn("Latest recorded result", panel.preview.text)
                    self.assertTrue(panel._can_resume())
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: panel.selected is None)
                    self.assertEqual(panel.query.text, "界面 1")
                    self.assertEqual(panel.index, 1)
                    self.assertTrue(ui.app.layout.has_focus(panel.query))
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: not ui._sessions_open)
                    self.assertEqual(ui.draft.text, "保留中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    resume.assert_not_called()
            finally:
                await finish(ui, task)

    async def test_menu_entry_preserves_draft_and_send_does_not_submit_search_as_task(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            ui.draft.text = "原来的任务"
            ui.draft.buffer.cursor_position = 3
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True), patch.object(ui.controller, "submit") as submit:
                    for command in ("sessions", "resume"):
                        ui.draft.text = "原来的任务"
                        ui.draft.buffer.cursor_position = 3
                        pipe.send_bytes(b"\x10")
                        await wait_until(lambda: ui.palette_open)
                        pipe.send_text(command + "\r")
                        await wait_until(lambda: ui._sessions_open)
                        self.assertFalse(ui.palette_open)
                        ui._send()
                        ui.session_picker.close()
                        self.assertEqual(ui.draft.text, "原来的任务")
                        self.assertEqual(ui.draft.buffer.cursor_position, 3)
                        submit.assert_not_called()
                        ui.draft.text = "/" + command
                        ui._send()
                        ui.session_picker.close()
                        self.assertEqual(ui.draft.text, "")
            finally:
                await finish(ui, task)

    async def test_only_explicit_preview_continue_calls_existing_resume_and_refusal_stays_open(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True), patch.object(ui.controller, "resume", return_value=False) as resume:
                    ui.command("/sessions")
                    panel = ui.session_picker
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": listing()})
                    panel.enter()
                    panel.enter()
                    resume.assert_not_called()
                    for changes in ({"policy_version": "audit"}, {"workspace": "outside"}, {"session_id": "other"}):
                        panel.waiting = "session:session-0"
                        panel.observe({"type": "view_loaded", "key": "session:session-0", "data": detail(directory, "session-0", **changes)})
                        panel.enter()
                        resume.assert_not_called()
                    panel.waiting = "session:session-0"
                    panel.observe({"type": "view_loaded", "key": "session:session-0", "data": detail(directory, "session-0")})
                    panel.enter()
                    resume.assert_called_once_with("session-0")
                    self.assertTrue(ui._sessions_open)
                    resume.return_value = True
                    panel.enter()
                    self.assertFalse(ui._sessions_open)
                    self.assertEqual(ui.state.view, "chat")
                    self.assertTrue(ui.state.follow)
            finally:
                await finish(ui, task)

    async def test_list_and_preview_resize_keep_selection_visible_and_scrollable(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True):
                    ui.command("/sessions")
                    panel = ui.session_picker
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": listing()})
                    for columns, rows in ((120, 32), (80, 24), (40, 12), (20, 10)):
                        ui.app.output.columns, ui.app.output.rows = columns, rows
                        panel.index = 34
                        ui.app.invalidate()
                        await asyncio.sleep(.12)
                        rendered = "".join(text for _, text in panel._rows())
                        self.assertTrue(all(cell_width(line) <= columns - 2 for line in rendered.splitlines()))
                        self.assertIn("› 修复", rendered)
                        self.assertTrue(ui.app.layout.has_focus(panel.query))
                        self.assertIn(panel.query.window, ui.app.renderer.last_rendered_screen.cursor_positions)
                    pipe.send_text("\x1b[5~")
                    await wait_until(lambda: panel.index < 34)
                    ui.app.output.columns, ui.app.output.rows = 80, 24
                    panel.enter()
                    identifier = panel.selected["session_id"]
                    panel.observe({"type": "view_loaded", "key": "session:" + identifier, "data": detail(directory, identifier)})
                    ui.app.invalidate()
                    await wait_until(lambda: panel.preview.window.render_info is not None)
                    pipe.send_text("\x1b[6~")
                    await wait_until(lambda: panel.preview.window.vertical_scroll > 0)
                    self.assertTrue(ui.app.layout.has_focus(panel.preview))
                    self.assertTrue(panel.preview.window.always_hide_cursor())
            finally:
                await finish(ui, task)

    async def test_busy_empty_failed_truncated_and_late_loads_are_honest(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                panel = ui.session_picker
                with patch.object(ui.controller, "request_view", return_value=False):
                    ui.command("/sessions")
                    self.assertIn("Sessions not loaded", str(panel._rows()))
                    self.assertFalse(panel.waiting)
                    self.assertIn("Cannot load", panel.message)
                with patch.object(ui.controller, "request_view", return_value=True):
                    panel.refresh()
                    panel.observe({"type": "worker_error"})
                    self.assertIn("Load failed", panel.message)
                    panel.refresh()
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": {"status": "unavailable"}})
                    self.assertIn("unavailable", str(panel._rows()))
                    panel.refresh()
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": {"status": "ok", "sessions": []}})
                    self.assertIn("No saved sessions", str(panel._rows()))
                    panel.refresh()
                    panel.observe({"type": "view_loaded", "key": "sessions", "data": {**listing(), "truncated": True}})
                    self.assertIn("Truncated", panel._message())
                    panel.enter()
                    panel.escape()
                    panel.observe({"type": "view_loaded", "key": "session:session-0", "data": detail(directory, "session-0")})
                    self.assertIsNone(panel.detail)
                    self.assertTrue(ui.app.layout.has_focus(panel.query))
                    panel.close()
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
            finally:
                await finish(ui, task)

    async def test_background_read_allows_typing_and_close_and_two_ctrl_c_exit(self):
        entered, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            ui.draft.text = "中文草稿"
            def read():
                entered.set()
                release.wait(5)
                return listing()
            with patch.object(ui.controller.inspection, "sessions", side_effect=read):
                ui.controller.start()
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.app.is_running and ui.state.session_status == "memory")
                    ui.command("/sessions")
                    await wait_until(entered.is_set)
                    pipe.send_text("修复")
                    await wait_until(lambda: ui.session_picker.query.text == "修复")
                    pipe.send_bytes(b"\x03")
                    await wait_until(lambda: not ui._sessions_open)
                    self.assertEqual(ui.draft.text, "中文草稿")
                    release.set()
                    await wait_until(lambda: not ui.controller.active.is_set())
                    pipe.send_bytes(b"\x03")
                    await asyncio.wait_for(task, 5)
                    self.assertTrue(ui.state.closing)
                finally:
                    release.set()
                    await finish(ui, task)

    async def test_body_focus_and_approval_interrupt_restore_draft_without_continuing(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = self.ui(directory, pipe)
            ui.draft.text = "审批之前的草稿"
            ui.draft.buffer.cursor_position = 2
            ui.app.layout.focus(ui.body)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True), patch.object(ui.controller, "resume") as resume:
                    ui.command("/sessions")
                    ui.session_picker.close()
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    ui.command("/sessions")
                    ui.controller._emit({"type": "approval", "preview": {"operation": {"operation_id": "pending"}}})
                    await wait_until(lambda: ui.app.layout.has_focus(ui.approval))
                    self.assertFalse(ui._sessions_open)
                    self.assertEqual(ui.draft.text, "审批之前的草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertEqual(ui.approval.text, "")
                    self.assertFalse(ui.command("/sessions"))
                    resume.assert_not_called()
            finally:
                await finish(ui, task)
