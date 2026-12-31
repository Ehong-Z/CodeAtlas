import asyncio
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.data_structures import Size

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from tests.fake_model import FakeModel
from app.tui.application import STYLE, TerminalUI
from app.tui.banner import WORDMARK
from app.tui.text import cell_width, wrap
from tests.test_tui_core import response


async def wait_until(predicate, timeout=5):
    async def wait():
        while not predicate():
            await asyncio.sleep(.02)
    await asyncio.wait_for(wait(), timeout)


class TuiInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_views_hide_cursor_and_restore_editable_cursor(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.welcome = False
            ui.state.view = "explain"
            ui.draft.buffer.document = Document("保留中文草稿", 2)
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            ui.app.layout.focus(ui.body)
            with patch("app.tui.application.render_view", return_value="read-only 中文内容\n" * 50):
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.app.is_running)
                    await asyncio.wait_for(rendered.wait(), 5)
                    self.assertFalse(ui.app.renderer.last_rendered_screen.show_cursor)
                    pipe.send_text("\x1b[<0;5;5M\x1b[<32;12;5M\x1b[<0;12;5m")
                    await wait_until(lambda: ui.body.buffer.selection_state is not None)
                    self.assertFalse(ui.app.renderer.last_rendered_screen.show_cursor)
                    for view in ("explain", "chat", "help", "status", "run", "metrics", "tools", "requests",
                                 "queue", "reconciliation", "sessions", "session", "files", "file", "git"):
                        for columns, rows in ((120, 32), (80, 12)):
                            with self.subTest(view=view, columns=columns), patch.object(ui.app.output, "get_size",
                                    return_value=Size(rows=rows, columns=columns)):
                                ui.state.view = view
                                ui.app.layout.focus(ui.body)
                                rendered.clear()
                                ui.app.invalidate()
                                await asyncio.wait_for(rendered.wait(), 5)
                                self.assertFalse(ui.app.renderer.last_rendered_screen.show_cursor)
                                self.assertTrue(ui.app.layout.has_focus(ui.body))
                                self.assertTrue(ui.app.mouse_support())
                                rendered.clear()
                                pipe.send_bytes(b"\x1b")
                                await wait_until(lambda: ui.app.layout.has_focus(ui.draft))
                                await wait_until(lambda: ui.app.renderer.last_rendered_screen.show_cursor)
                                self.assertTrue(ui.app.renderer.last_rendered_screen.show_cursor)
                                self.assertEqual(ui.draft.text, "保留中文草稿")
                                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                finally:
                    if not task.done():
                        ui.app.exit()
                    await task

    async def test_explain_menu_selects_type_before_opening_and_restores_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.draft.buffer.document = Document("保留草稿", 2)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_bytes(b"\x10")
                pipe.send_text("explain\r")
                await wait_until(lambda: ui.state.view == "explain" or ui.draft.text == "/explain ")
                self.assertTrue(ui.palette_open)
                self.assertEqual(ui.state.view, "chat")
                self.assertEqual(len(ui._filtered_commands()), 6)
                self.assertIn("Sequence", "".join(text for _, text in ui._palette_rows()))
                for columns in (40, 80, 120):
                    with patch.object(ui.app.output, "get_size", return_value=Size(rows=24, columns=columns)):
                        rows = ui._palette_lines()
                        self.assertTrue(all(cell_width(text) <= columns - 2 for _, text in rows))
                        self.assertIn("Timeline", "".join(text for _, text in rows))
                pipe.send_bytes(b"\x1b[B\r")
                await wait_until(lambda: not ui.palette_open and ui.state.view == "explain")
                self.assertEqual(ui.state.argument, "sequence")
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                await wait_until(lambda: "SEQUENCE · Observed calls" in ui.body.text)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.state.view == "chat")
                self.assertTrue(ui.command("/explain"))
                pipe.send_text("architecture")
                await wait_until(lambda: len(ui._filtered_commands()) == 1)
                self.assertEqual(ui._filtered_commands()[0][0], "/explain architecture")
                pipe.send_text("\t")
                await wait_until(lambda: ui.draft.text == "/explain architecture")
                with patch.object(ui.controller, "request_view", return_value=True) as scan:
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui.palette_open and ui.state.argument == "architecture")
                    scan.assert_called_once_with("architecture")
                self.assertTrue(ui.command("/explain"))
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.state.argument, "architecture")
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                ui.draft.text = "/explain trace"
                pipe.send_text("\r")
                await wait_until(lambda: ui.state.argument == "trace" and not ui.palette_open)
                self.assertFalse(ui.controller.active.is_set())
                self.assertFalse(ui.command("/explain invalid"))
                self.assertEqual(ui.state.argument, "trace")
                ui.app.layout.focus(ui.draft)
                ui.draft.text = "/explain"
                pipe.send_text("\r")
                await wait_until(lambda: ui.palette_open and ui.draft.text == "/explain ")
                self.assertEqual(ui.state.argument, "trace")
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "")
            finally:
                ui.app.exit()
                await task

    async def test_escape_returns_to_welcome_without_losing_conversation_or_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.apply({"type": "turn_started", "prompt": "/memory"})
            ui.state.apply({"type": "turn_completed", "status": "completed", "answer": "尚None匹配的长期记忆。", "session_id": "kept-session"})
            entries, events = list(ui.state.entries), list(ui.state.events)
            ui.draft.text = "中文草稿"
            ui.draft.buffer.cursor_position = 2
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running and "/memory" in ui.body.text)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.state.welcome and "Workspace" in ui.body.text)
                self.assertEqual(ui.state.notice, "")
                self.assertEqual(ui.state.entries, entries)
                self.assertEqual(list(ui.state.events), events)
                self.assertEqual(ui.state.session_id, "kept-session")
                self.assertEqual(ui.draft.text, "中文草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.state.welcome and "/memory" in ui.body.text)
                pipe.send_bytes(b"\x1b\r")
                await wait_until(lambda: "\n" in ui.draft.text)
                self.assertFalse(ui.state.welcome)
                ui.state.welcome = True
                ui.state.apply({"type": "turn_started", "prompt": "继续任务"})
                self.assertFalse(ui.state.welcome)
                self.assertEqual(ui.state.entries[:2], entries)
            finally:
                ui.app.exit()
                await task

    async def test_escape_does_not_hide_running_approval_or_unresolved_results(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.apply({"type": "turn_started", "prompt": "任务"})
            ui.state.apply({"type": "turn_completed", "status": "completed", "answer": "Result"})
            escape = ui.app.key_bindings.get_bindings_for_keys((Keys.Escape,))[-1].handler
            for field, value in (("busy", True), ("closing", True), ("error", "runtime_error"),
                ("status", "unknown"), ("status", "conflict"), ("approval", {"operation": {"operation_id": "kept-operation"}})):
                with self.subTest(field=field, value=value):
                    previous = getattr(ui.state, field)
                    setattr(ui.state, field, value)
                    escape(None)
                    self.assertFalse(ui.state.welcome)
                    self.assertEqual(getattr(ui.state, field), value)
                    setattr(ui.state, field, previous)
            ui.controller.active.set()
            escape(None)
            self.assertFalse(ui.state.welcome)
            ui.controller.active.clear()
            ui._open_palette()
            escape(None)
            self.assertFalse(ui.palette_open)
            self.assertFalse(ui.state.welcome)
            ui.state.view = "help"
            escape(None)
            self.assertEqual(ui.state.view, "chat")
            self.assertFalse(ui.state.welcome)

    async def test_btop_welcome_shares_native_surface_and_keeps_composer_stable(self):
        class Output(DummyOutput):
            columns, rows = 120, 32
            entered, left = 0, 0

            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

            def enter_alternate_screen(self):
                self.entered += 1

            def quit_alternate_screen(self):
                self.left += 1

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.draft.text = "中文草稿"
            ui.draft.buffer.cursor_position = 2
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            task = asyncio.create_task(ui.app.run_async())
            try:
                for columns, rows, inset in ((120, 32, 1), (119, 32, 1), (80, 24, 1), (79, 24, 1), (80, 12, 1), (40, 12, 1), (120, 32, 1)):
                    output.columns, output.rows = columns, rows
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 5)
                    screen = ui.app.renderer.last_rendered_screen
                    cursor = screen.cursor_positions[ui.draft.window]
                    self.assertEqual(cursor.y, rows - 3)
                    self.assertEqual(cursor.x, inset + 6)
                    self.assertEqual(screen.data_buffer[rows - 3][inset].char, "❯")
                    style = screen.data_buffer[rows - 3][inset + 10].style
                    attrs = ui.app.renderer._attrs_for_style[style]
                    self.assertEqual(attrs.bgcolor, "default")
                    gutter_style = screen.data_buffer[rows - 3][0].style
                    self.assertEqual(ui.app.renderer._attrs_for_style[gutter_style].bgcolor, "default")
                    self.assertEqual(ui.draft.text, "中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    text_rows = ["".join(screen.data_buffer[row][column].char for column in range(columns)) for row in range(rows)]
                    displayed = "\n".join(text_rows)
                    if columns >= 79 and rows >= 20:
                        for index, line in enumerate(WORDMARK):
                            self.assertEqual(text_rows[index + 1].rstrip(), " " * inset + line.rstrip())
                        self.assertFalse(text_rows[7].strip())
                        self.assertTrue(text_rows[8].startswith(" " * inset + "v"))
                        shades = {ui.app.renderer._attrs_for_style[cell.style].color
                            for row in range(1, 7) for cell in screen.data_buffer[row].values()
                            if cell.char.strip()}
                        self.assertIn("e8e8e8", shades)
                        self.assertGreaterEqual(len(shades), 3)
                        self.assertNotIn("CodeAtlas  v", displayed)
                    else:
                        self.assertTrue(text_rows[1].startswith(" " * inset + "CodeAtlas  v"))
                        self.assertNotIn("█████", displayed)
                    self.assertIn(Path(directory).name, displayed)
                    for label in ("Model  Not configured", "Session  Initializing", "Execution  Unverified"):
                        self.assertIn(label, displayed)
                    self.assertFalse(any(token in displayed for token in ("WORKSPACE", " / CHAT", "试试", "Ctrl+C×2")))
                    self.assertEqual(ui.body.window.right_margins, [])
                ui.state.welcome = False
                rendered.clear()
                ui.app.invalidate()
                await asyncio.wait_for(rendered.wait(), 5)
                self.assertNotIn("█████", ui.body.text)
                screen = ui.app.renderer.last_rendered_screen
                header = "".join(screen.data_buffer[0][column].char for column in range(output.columns))
                self.assertTrue(header.startswith(" CodeAtlas  v"))
                self.assertEqual(screen.cursor_positions[ui.draft.window].y, output.rows - 3)
                self.assertEqual(ui.draft.text, "中文草稿")
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
            finally:
                ui.app.exit()
                await task
            self.assertEqual(output.entered, 1)
            self.assertEqual(output.left, 1)

    async def test_elapsed_status_preserves_notice_error_and_approval_priority(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            with patch("app.tui.state.time.monotonic", return_value=100):
                ui.state.apply({"type": "turn_started", "prompt": "检查"})
            ui.controller.active.set()
            with patch("app.tui.application.time.monotonic", return_value=100.5):
                self.assertNotIn("Elapsed", ui._status())
            with patch("app.tui.application.time.monotonic", return_value=112.5):
                self.assertIn("Still running · Elapsed 12.5s", ui._status())
                ui.state.notice = "Cancel已请求"
                self.assertNotIn("Elapsed", ui._status())
                ui.state.apply({"type": "approval", "preview": {"operation": {"operation_id": "full-operation-id", "action": "apply_patch"}}})
                self.assertIn("Awaiting approval", ui._status())
                self.assertNotIn("Elapsed", ui._status())
                ui.state.apply({"type": "approval_closed"})
                self.assertIn("Elapsed", ui._status())
                ui.state.status = "unknown"
                self.assertIn("Unknown outcome", ui._status())
                self.assertNotIn("Elapsed", ui._status())
            ui.controller.active.clear()

    async def test_approval_summary_wraps_full_id_and_preserves_small_composer(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = DummyOutput()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            identifier = "operation-" + "a" * 64
            ui.state.welcome = False
            ui.state.view = "approval"
            ui.state.approval = {"operation": {"operation_id": identifier, "action": "apply_patch"},
                "diff": "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n",
                "effects": {"workspace_modified": True}}
            ui.draft.text = "保留草稿"
            with patch.object(output, "get_size", return_value=Size(rows=24, columns=40)):
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.draft.window.render_info is not None)
                    self.assertIn(identifier, ui._approval_label().replace("\n", ""))
                    self.assertTrue(all(cell_width(line) <= 36 for line in ui._approval_label().splitlines()))
                    self.assertIn("1 files", ui._approval_label())
                    self.assertIn("+1 −1", ui._approval_label())
                    self.assertEqual(ui.draft.text, "保留草稿")
                    self.assertEqual(ui.draft.window.render_info.window_height, 1)
                    screen = ui.app.renderer.last_rendered_screen
                    self.assertEqual(screen.cursor_positions[ui.draft.window].y, 21)
                    displayed = ["".join(screen.data_buffer[y][x].char for x in range(40)) for y in range(24)]
                    approval_row = next(index for index, line in enumerate(displayed) if line.lstrip().startswith("Approve › "))
                    label_rows = len(ui._approval_label().splitlines())
                    self.assertIn(identifier, "".join(line.strip() for line in displayed[approval_row - label_rows:approval_row]))
                finally:
                    ui.app.exit()
                    await task

    async def test_worker_error_status_includes_diagnostic_message(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.apply({"type": "worker_error", "error_code": "runtime_error", "message": "Connection refused"})
            with patch.object(ui, "_size", return_value=(120, 30)):
                self.assertIn("runtime_error: Connection refused", ui._status())
                ui.state.notice = ""
                self.assertEqual(ui._status(), " runtime_error")

    async def test_removed_commands_reject_without_dispatch_and_preserve_input(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                for command in ("/thinking", "/thinking high", "/view", "/recover", "/recover saved-id"):
                    with self.subTest(command=command), patch.object(ui.controller, "request_view") as request:
                        self.assertFalse(ui.command(command))
                        self.assertIn("Unknown command", ui.state.notice)
                        ui.draft.text = "保留草稿"
                        ui._open_palette()
                        pipe.send_text(command[1:])
                        await wait_until(lambda: ui.draft.text == command)
                        self.assertEqual(ui._filtered_commands(), [])
                        ui.state.notice = ""
                        pipe.send_text("\r")
                        await wait_until(lambda: "Unknown command" in ui.state.notice)
                        self.assertTrue(ui.palette_open)
                        self.assertEqual(ui.draft.text, command)
                        self.assertFalse(ui.controller.active.is_set())
                        request.assert_not_called()
                        pipe.send_bytes(b"\x1b")
                        await wait_until(lambda: not ui.palette_open)
                        self.assertEqual(ui.draft.text, "保留草稿")
                self.assertTrue(ui.command("/help"))
                self.assertEqual(ui.state.view, "help")
                with patch.object(ui.controller, "request_view", return_value=True) as request:
                    self.assertTrue(ui.command("/session saved-id"))
                    request.assert_called_once_with("session", "saved-id")
            finally:
                if not task.done():
                    ui.app.exit()
                await task

    async def test_integrated_palette_fuzzy_keyboard_paging_completion_and_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            (Path(directory) / "说明.txt").write_text("补全后的实际文件", encoding="utf-8")
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("保留草稿")
                await wait_until(lambda: ui.draft.text == "保留草稿")
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                total = len(ui._filtered_commands())
                pipe.send_bytes(b"\x1b[A")
                await wait_until(lambda: ui.palette_index == total - 1)
                self.assertIn("/motion", "".join(text for _, text in ui._palette_rows()))
                pipe.send_bytes(b"\x1b[B")
                await wait_until(lambda: ui.palette_index == 0)
                pipe.send_bytes(b"\x1b[6~")
                await wait_until(lambda: ui.palette_index == ui._palette_height())
                self.assertEqual(ui.body.buffer.cursor_position, 0)
                pipe.send_bytes(b"\x1b[5~")
                await wait_until(lambda: ui.palette_index == 0)
                pipe.send_text("rsn")
                await wait_until(lambda: ui.draft.text == "/rsn")
                self.assertEqual(ui._filtered_commands()[0][0], "/reasoning")
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "保留草稿")
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_text("file\t")
                await wait_until(lambda: ui.draft.text == "/file ")
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                pipe.send_text("说明.txt\t")
                await wait_until(lambda: ui.draft.text == "/file 说明.txt")
                pipe.send_text("\r")
                await wait_until(lambda: not ui.palette_open and "补全后的实际文件" in ui.body.text)
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertEqual(ui.state.argument, "说明.txt")
                self.assertFalse(ui.controller.active.is_set())
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.state.view == "chat")
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_text("zzzzzz\r")
                await wait_until(lambda: "Unknown command" in ui.state.notice)
                self.assertTrue(ui.palette_open)
                self.assertFalse(ui.controller.active.is_set())
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                await task

    async def test_integrated_palette_render_resize_and_single_match(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = ResizableOutput()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.draft.text = "中文\n草稿"
                ui.draft.buffer.cursor_position = 2
                ui._open_palette()
                for columns in (40, 80, 120, 160):
                    for rows in (12, 24, 40):
                        with self.subTest(columns=columns, rows=rows):
                            output.columns, output.rows = columns, rows
                            rendered.clear()
                            ui.app.invalidate()
                            await asyncio.wait_for(rendered.wait(), 5)
                            screen = ui.app.renderer.last_rendered_screen
                            lines = ["".join(screen.data_buffer[y][x].char for x in range(columns)) for y in range(rows)]
                            editor = next(y for y, line in enumerate(lines) if line.lstrip().startswith("❯ /"))
                            menu = next(y for y, line in enumerate(lines) if line.lstrip().startswith("› /settings"))
                            self.assertEqual(menu, editor + 2)
                            self.assertEqual(menu + ui._palette_height(), rows - 1)
                            self.assertIn("Not configured", lines[-1])
                            self.assertNotIn("Command面板", "\n".join(lines))
                            self.assertTrue(all(cell_width(text) <= columns for _, text in ui._palette_rows() if text != "\n"))
                            self.assertLessEqual(ui._palette_height(), 12)
                            self.assertIn("↓ More", "".join(text for _, text in ui._palette_rows()))
                            self.assertTrue(ui.app.layout.has_focus(ui.draft))
                            self.assertEqual(ui.draft.buffer.cursor_position, 1)
                ui.draft.text = "/reason effort"
                self.assertEqual(len(ui._filtered_commands()), 1)
                ui.draft.text = "/requests"
                self.assertEqual(ui._palette_height(), 1)
                self.assertNotIn("还有", "".join(text for _, text in ui._palette_rows()))
                ui._close_palette()
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                self.assertEqual(ui.draft.text, "中文\n草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                await task

    async def test_integrated_palette_parameters_deleting_slash_and_empty_cancel(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("/file\r")
                await wait_until(lambda: ui.draft.text == "/file ")
                self.assertTrue(ui.palette_open)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                pipe.send_bytes(b"\x1b\r")
                await asyncio.sleep(.15)
                self.assertTrue(ui.palette_open)
                self.assertEqual(ui.draft.text, "/file ")
                self.assertFalse(ui.controller.active.is_set())
                pipe.send_text("\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "")
                pipe.send_text("/rsn")
                await wait_until(lambda: ui.draft.text == "/rsn")
                pipe.send_bytes(b"\x01\x1b[3~")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "rsn")
                self.assertIsNone(ui._menu_document)
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_bytes(b"\x03")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "")
                pipe.send_bytes(b"\x1b")
                await asyncio.sleep(.1)
                self.assertEqual(ui.draft.text, "")
                ui.draft.text = "原始草稿"
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_text("reconcile only\r")
                await wait_until(lambda: "Usage: /reconcile" in ui.state.notice)
                self.assertTrue(ui.palette_open)
                self.assertEqual(ui.draft.text, "/reconcile only")
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "原始草稿")
            finally:
                if not task.done():
                    ui.app.exit()
                await task

    async def test_integrated_palette_wrapped_descriptions_counts_and_styles(self):
        class Output(DummyOutput):
            columns = 80
            def get_size(self):
                return Size(rows=24, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            items = [(f"/command{index}", "说明" * 90) for index in range(25)]
            with patch("app.tui.application.COMMANDS", items):
                ui._open_palette()
                lines = ui._palette_lines()
                selected = [text for style, text in lines if style == "class:palette.selected"]
                self.assertEqual(len(selected), 2)
                self.assertTrue(selected[-1].endswith("…"))
                self.assertTrue(any(text.endswith("…") for style, text in lines if style == "class:palette"))
                self.assertTrue(all(cell_width(text) <= 80 for _, text in lines))
                column = 2 + int((ui._size()[0] - 2) * .4)
                self.assertEqual(cell_width(selected[0].split("说明")[0]), column)
                ui._move_palette(12)
                middle = "".join(text for _, text in ui._palette_rows())
                self.assertIn("↑ More", middle)
                self.assertIn("↓ More", middle)
                self.assertIn("› /command12", middle)
                ui._move_palette(100, page=True)
                self.assertEqual(ui.palette_index, 24)
                self.assertNotIn("↓ More", "".join(text for _, text in ui._palette_rows()))
                output.columns = 40
                self.assertFalse(any("说明" in text for _, text in ui._palette_rows()))
                self.assertEqual(len([1 for style, _ in ui._palette_lines() if style == "class:palette.selected"]), 1)
            styles = dict(STYLE.style_rules)
            self.assertEqual(styles["palette.selected"], "bold #eeeeee bg:#242424")
            self.assertNotIn("bg:", styles["palette"])

    async def test_pi_reasoning_menu_search_arrows_confirm_cancel_and_preserve_draft(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            target = Path(directory) / "config.toml"
            config = CodeAtlasConfig(model_endpoint="https://model.example/v1", model_name="keep", model_reasoning_effort="medium")
            settings = ModelSettingsSession(config, target, environ={"CODEATLAS_MODEL_API_KEY": "synthetic-secret"})
            ui = TerminalUI(Path(directory), config, UnavailableBackend(), input=pipe, output=DummyOutput(), model_settings=settings)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("保留草稿")
                await wait_until(lambda: ui.draft.text == "保留草稿")
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_text("reasoning\r")
                await wait_until(lambda: ui.reasoning_open)
                self.assertIn("✓ medium", "".join(text for _, text in ui._palette_rows()))
                pipe.send_bytes(b"\x1b[B\r")
                await wait_until(lambda: not ui.palette_open and ui.config.model_reasoning_effort == "high")
                self.assertEqual(ui.controller.config.model_reasoning_effort, "high")
                self.assertIn("high", ui._footer())
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                self.assertTrue(ui.command("/reasoning"))
                pipe.send_text("low")
                await wait_until(lambda: ui.draft.text == "/reasoning low")
                self.assertEqual(len(ui._filtered_commands()), 1)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.config.model_reasoning_effort, "high")
                self.assertTrue(ui.command("/reasoning default"))
                self.assertIsNone(ui.config.model_reasoning_effort)
                pipe.send_bytes(b"\x10")
                await wait_until(lambda: ui.palette_open)
                pipe.send_text("reasoning low\r")
                await wait_until(lambda: not ui.palette_open and ui.config.model_reasoning_effort == "low")
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertFalse(ui.controller.active.is_set())
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                await task

    async def test_reasoning_is_blocked_during_tasks_approvals_and_configuration(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            target = Path(directory) / "config.toml"
            settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://model.example"), target, environ={"CODEATLAS_MODEL_API_KEY": "synthetic-secret"})
            ui = TerminalUI(Path(directory), settings.config, UnavailableBackend(), input=pipe, output=DummyOutput(), model_settings=settings)
            ui.controller.active.set()
            self.assertFalse(ui.command("/reasoning high"))
            ui.controller.active.clear()
            ui.state.approval = {"operation": {"operation_id": "pending"}}
            self.assertFalse(ui.command("/reasoning high"))
            ui.state.approval = None
            ui._settings_open = True
            self.assertFalse(ui.command("/reasoning"))
            self.assertFalse(target.exists())
            self.assertIsNone(settings.config.model_reasoning_effort)

    async def test_live_settings_stay_in_terminal_and_preserve_draft_and_cursor(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            settings = ModelSettingsSession(CodeAtlasConfig(), Path(directory) / "config.toml", environ={})
            ui = TerminalUI(Path(directory), settings.config, UnavailableBackend(), input=pipe, output=DummyOutput(), model_settings=settings)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async(pre_run=lambda: ui.command("/settings")))
            try:
                await wait_until(lambda: ui.app.is_running and ui._settings_open)
                self.assertFalse(ui.app._running_in_terminal)
                self.assertTrue(ui.app.layout.has_focus(ui.settings_panel.editor))
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui._settings_open)
                ui.draft.text = "keep my draft"
                ui.draft.buffer.cursor_position = 4
                ui._send()
                await wait_until(lambda: ui._settings_open)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui._settings_open)
                self.assertEqual(ui.draft.text, "keep my draft")
                self.assertEqual(ui.draft.buffer.cursor_position, 4)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                self.assertFalse(ui.controller.active.is_set())
                self.assertFalse(settings.path.exists())
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                await task

    async def test_settings_are_blocked_while_busy_and_reset_model_when_idle(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            settings = ModelSettingsSession(CodeAtlasConfig(), Path(directory) / "config.toml", environ={})
            ui = TerminalUI(Path(directory), settings.config, UnavailableBackend(), input=pipe, output=DummyOutput(), model_settings=settings)
            ui.controller.active.set()
            with patch.object(settings, "configure") as configure:
                self.assertFalse(ui.command("/settings"))
                configure.assert_not_called()
            ui.controller.active.clear()
            from app.agent.conversation import ChatConversation
            ui.controller._conversation = ChatConversation(workspace=Path(directory), store=None)
            ui.controller._conversation.messages.append({"role": "assistant", "content": "keep", "provider_state": {"protocol": "anthropic_messages", "data": {"signature": "old"}}})
            ui.command("/settings")
            ui.settings_panel.payload = {"model_endpoint": "https://model.example", "model_name": "updated"}
            ui.settings_panel.save()
            self.assertEqual(ui.controller.config.model_name, "updated")
            self.assertEqual(ui.config.model_name, "updated")
            self.assertIsNone(ui.controller._runner)
            self.assertEqual(ui.controller._conversation.messages[-1], {"role": "assistant", "content": "keep"})

    async def test_two_ctrl_c_exit_and_intervening_input_resets_confirmation(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running and ui.state.session_status == "memory")
                pipe.send_text("草稿")
                await wait_until(lambda: ui.draft.text == "草稿")
                pipe.send_bytes(b"\x03")
                await wait_until(lambda: not ui.draft.text and "Press Ctrl+C again" in ui.state.notice)
                self.assertFalse(ui.state.closing)
                self.assertFalse(task.done())
                pipe.send_text("继续输入")
                await wait_until(lambda: ui.draft.text == "继续输入")
                pipe.send_bytes(b"\x03")
                await wait_until(lambda: not ui.draft.text)
                self.assertFalse(ui.state.closing)
                self.assertFalse(task.done())
                pipe.send_bytes(b"\x03")
                await asyncio.wait_for(task, 5)
                self.assertTrue(ui.state.closing)
                self.assertTrue(ui.controller.stopped.is_set())
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_two_ctrl_c_while_busy_wait_for_worker_cleanup(self):
        entered, release, cleaned = threading.Event(), threading.Event(), threading.Event()
        def waiting_task(prompt):
            entered.set()
            release.wait(5)
            cleaned.set()

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            with patch.object(ui.controller, "_ask", side_effect=waiting_task):
                ui.controller.start()
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.app.is_running)
                    pipe.send_text("执行任务\r")
                    await wait_until(entered.is_set)
                    pipe.send_bytes(b"\x03\x03")
                    await wait_until(lambda: ui.state.closing)
                    self.assertTrue(ui.controller.cancelled.is_set())
                    self.assertFalse(ui.controller.stopped.is_set())
                    self.assertFalse(cleaned.is_set())
                    self.assertFalse(task.done())
                    release.set()
                    await asyncio.wait_for(task, 5)
                    self.assertTrue(cleaned.is_set())
                    self.assertTrue(ui.controller.stopped.is_set())
                finally:
                    release.set()
                    ui.controller.shutdown(wait=True)
                    if not task.done():
                        ui.app.exit()
                        await task

    async def test_hidden_scrollbar_keeps_keyboard_scrolling_and_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.welcome = False
            ui.state.view = "help"
            text = "\n".join(f"Message {index}" for index in range(100))
            ui.controller.start()
            with patch("app.tui.application.render_view", return_value=text):
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.app.is_running and ui.body.text.endswith("Message 99"))
                    self.assertEqual(ui.body.window.right_margins, [])
                    pipe.send_text("中文草稿")
                    await wait_until(lambda: ui.draft.text == "中文草稿")
                    ui.body.buffer.cursor_position = len(ui.body.text)
                    last = ui.body.buffer.document.cursor_position_row
                    pipe.send_text("\x1b[5~")
                    await wait_until(lambda: ui.body.buffer.document.cursor_position_row < last)
                    previous = ui.body.buffer.document.cursor_position_row
                    pipe.send_text("\x1b[6~")
                    await wait_until(lambda: ui.body.buffer.document.cursor_position_row > previous)
                    self.assertEqual(ui.draft.text, "中文草稿")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    pipe.send_bytes(b"\x04")
                    await asyncio.wait_for(task, 5)
                finally:
                    ui.controller.shutdown(wait=True)
                    if not task.done():
                        ui.app.exit()
                        await task

    async def test_mouse_wheel_scrolls_all_body_views_without_changing_draft(self):
        for view in ("chat", "sessions", "session", "files", "file", "help", "tools"):
            with self.subTest(view=view), tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
                ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
                ui.state.welcome = False
                ui.state.view = view
                ui.state.follow = False
                ui.draft.text = "保留中文草稿"
                ui.draft.buffer.cursor_position = 2
                text = "\n".join(f"第 {index} 行" for index in range(100))
                with patch("app.tui.application.render_view", return_value=text) as render:
                    task = asyncio.create_task(ui.app.run_async())
                    try:
                        await wait_until(lambda: ui.body.window.render_info is not None)
                        self.assertTrue(ui.app.mouse_support())
                        # SGR wheel reports over the body, while the editor retains focus.
                        pipe.send_text("\x1b[<65;5;5M" * 6)
                        await wait_until(lambda: ui.body.window.render_info.vertical_scroll > 0)
                        previous = ui.body.window.vertical_scroll
                        pipe.send_text("\x1b[<64;5;5M")
                        await wait_until(lambda: ui.body.window.render_info.vertical_scroll < previous)
                        previous = ui.body.window.vertical_scroll
                        pipe.send_text("\x1b[<65;5;5M")
                        await wait_until(lambda: ui.body.window.render_info.vertical_scroll > previous)
                        if view == "chat":
                            ui.state.follow = True
                            pipe.send_text("\x1b[<64;5;5M")
                            await wait_until(lambda: not ui.state.follow)
                        cursor = ui.body.buffer.cursor_position
                        render.return_value = text + "\n新消息"
                        ui.app.invalidate()
                        await wait_until(lambda: ui.body.text.endswith("新消息"))
                        self.assertEqual(ui.body.buffer.cursor_position, cursor)
                        self.assertEqual(ui.draft.text, "保留中文草稿")
                        self.assertEqual(ui.draft.buffer.cursor_position, 2)
                        self.assertTrue(ui.app.layout.has_focus(ui.draft))
                        ui.app.layout.focus(ui.body)
                        pipe.send_text("\x1b[F")
                        await wait_until(lambda: ui.state.follow and ui.body.buffer.cursor_position == len(ui.body.text))
                        await wait_until(lambda: ui.body.window.render_info.last_visible_line() == 100)
                        bottom = ui.body.window.vertical_scroll
                        pipe.send_text("\x1b[<65;5;5M" * 3)
                        await asyncio.sleep(.15)
                        self.assertEqual(ui.body.window.vertical_scroll, bottom)
                        pipe.send_text("\x1b[<64;5;5M" * 150)
                        await wait_until(lambda: ui.body.window.vertical_scroll == 0)
                    finally:
                        if not task.done():
                            ui.app.exit()
                        await task

    async def test_wheel_keeps_session_selection_until_keyboard_navigation(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.view = "sessions"
            ui.state.views["sessions"] = {"status": "ok", "sessions": [
                {"session_id": f"session-{index}", "status": "completed"} for index in range(50)]}
            ui.app.layout.focus(ui.body)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.body.window.render_info is not None)
                for _ in range(12):
                    previous = ui.body.window.vertical_scroll
                    pipe.send_text("\x1b[<65;5;5M")
                    await wait_until(lambda: ui.body.window.render_info.vertical_scroll > previous)
                self.assertEqual(ui.row_index, 0)
                ui.state.views["sessions"]["observed_at"] = "updated"
                ui.app.invalidate()
                await wait_until(lambda: "updated" in ui.body.text)
                self.assertGreater(ui.body.window.vertical_scroll, 0)
                pipe.send_text("\x1b[B")
                await wait_until(lambda: ui.row_index == 1 and
                    ui.body.buffer.document.current_line.startswith("› ") and
                    ui.body.window.render_info.first_visible_line() <= ui.body.buffer.document.cursor_position_row <= ui.body.window.render_info.last_visible_line())
                with patch.object(ui.controller, "request_view", return_value=True) as request:
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.view == "session")
                    request.assert_called_once_with("session", "session-1")
            finally:
                if not task.done():
                    ui.app.exit()
                await task

    async def test_wrapped_chat_resize_and_empty_draft_end_restore_follow(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = DummyOutput()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.state.welcome = False
            ui.draft.text = "中文草稿"
            text = "\n".join(f"{index} " + "中文长行" * 20 for index in range(30))
            with patch.object(output, "get_size", return_value=Size(rows=16, columns=40)) as size, \
                    patch("app.tui.application.render_view", side_effect=lambda view, state, width, height, **kwargs: wrap(text, width - 4)):
                task = asyncio.create_task(ui.app.run_async())
                try:
                    await wait_until(lambda: ui.body.window.render_info is not None)
                    self.assertEqual(ui.body.buffer.cursor_position, len(ui.body.text))
                    bottom = ui.body.window.vertical_scroll
                    pipe.send_text("\x1b[<64;5;5M" * 3)
                    await wait_until(lambda: ui.body.window.render_info.vertical_scroll < bottom)
                    self.assertFalse(ui.state.follow)
                    cursor = ui.body.buffer.cursor_position
                    text += "\nAdded内容"
                    ui.app.invalidate()
                    await wait_until(lambda: ui.body.text.endswith("Added内容"))
                    self.assertEqual(ui.body.buffer.cursor_position, cursor)
                    size.return_value = Size(rows=12, columns=30)
                    ui.app._on_resize()
                    await wait_until(lambda: ui.body.window.render_info.window_width == 28)
                    self.assertFalse(ui.state.follow)
                    self.assertEqual(ui.draft.text, "中文草稿")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    ui.draft.text = ""
                    pipe.send_text("\x1b[F")
                    await wait_until(lambda: ui.state.follow and ui.body.buffer.cursor_position == len(ui.body.text))
                    text += "\n继续输出"
                    ui.app.invalidate()
                    await wait_until(lambda: ui.body.text.endswith("继续输出") and
                        ui.body.buffer.cursor_position == len(ui.body.text))
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                finally:
                    if not task.done():
                        ui.app.exit()
                    await task

    async def test_rejected_first_send_keeps_welcome_draft_and_cursor(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(),
                input=pipe, output=DummyOutput())
            ui.draft.text = "中文任务草稿"
            ui.draft.buffer.cursor_position = 2
            with patch.object(ui.controller, "submit", return_value=False):
                ui._send()
            self.assertTrue(ui.state.welcome)
            self.assertEqual(ui.draft.text, "中文任务草稿")
            self.assertEqual(ui.draft.buffer.cursor_position, 2)
            self.assertTrue(ui.app.layout.has_focus(ui.draft))

    async def test_welcome_has_no_compass_and_redraw_preserves_chinese_draft(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = ResizableOutput()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("中文草稿\x1b[D\x1b[D")
                await wait_until(lambda: ui.draft.text == "中文草稿" and ui.draft.buffer.cursor_position == 2)
                for columns in (120, 119, 80, 79):
                    output.columns = columns
                    rendered.clear()
                    with patch("app.tui.compass._assets", side_effect=AssertionError("Welcome must not load compass assets")):
                        ui.app.invalidate()
                        await asyncio.wait_for(rendered.wait(), 5)
                        before = ui.body.text
                        rendered.clear()
                        ui.app.invalidate()
                        await asyncio.wait_for(rendered.wait(), 5)
                    self.assertEqual(ui.body.text, before)
                    self.assertTrue(all(cell_width(line) <= columns - 2 for line in before.splitlines()))
                    self.assertFalse(any(line.strip() in {"N", "E", "S", "W"} for line in before.splitlines()))
                    self.assertNotIn("╭", before)
                    self.assertIn("Workspace", before)
                    self.assertIn("Model", before)
                    self.assertEqual(ui.draft.text, "中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.body.window.right_margins, [])
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task, 5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_pi_composer_stays_at_bottom_on_resize_and_session_changes(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output=ResizableOutput()
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=output,
                model_factory=lambda:FakeModel([response("done")]))
            self.assertEqual(ui.body.window.right_margins, [])
            self.assertEqual(ui.app.cursor.get_cursor_shape(ui.app), CursorShape.BLOCK)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())

            def screen_rows():
                screen=ui.app.renderer.last_rendered_screen
                return ["".join(screen.data_buffer[y][x].char for x in range(output.columns))
                    for y in range(output.rows)]

            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("中文草稿\x1b[D\x1b[D")
                await wait_until(lambda:ui.draft.text=="中文草稿" and ui.draft.buffer.cursor_position==2)
                positions=[]
                rendered=asyncio.Event()
                ui.app.after_render += lambda _:rendered.set()
                for columns,rows in [(120,40),(80,34),(80,24),(80,40),(120,40),(79,34),(119,40),(80,12)]:
                    with self.subTest(columns=columns,rows=rows):
                        output.columns,output.rows=columns,rows
                        rendered.clear()
                        ui.app.invalidate()
                        await asyncio.wait_for(rendered.wait(),5)
                        lines=screen_rows()
                        draft=next(i for i,line in enumerate(lines) if "中文草稿" in line)
                        self.assertFalse(any("试试" in line or "梳理 app/models 中的Tool调用流程" in line for line in lines))
                        self.assertFalse(any("从一个具体任务开始。" in line or "› 中文草稿" in line for line in lines))
                        self.assertEqual(ui.draft.window.render_info.window_height,1)
                        self.assertIn("─",lines[draft-1])
                        self.assertIn("─",lines[draft+1])
                        self.assertEqual(draft,rows-3)
                        self.assertTrue(lines[draft].startswith(" " * ui._inset() + "❯ 中文草稿"))
                        self.assertEqual(ui.app.renderer.last_rendered_screen.cursor_positions[ui.draft.window].x,ui._inset()+6)
                        self.assertIn("Not configured",lines[-1])
                        self.assertFalse(any("Enter 发送" in line or "Ctrl+C×2 退出" in line for line in lines))
                        self.assertTrue(all(cell_width(line)<=columns for line in lines))
                        self.assertNotIn("从一个具体任务开始。",ui.body.text)
                        self.assertEqual(ui.draft.text,"中文草稿")
                        self.assertEqual(ui.draft.buffer.cursor_position,2)
                        self.assertTrue(ui.app.layout.has_focus(ui.draft))
                        positions.append((draft,draft))
                self.assertEqual(positions[1][0]-positions[2][0],10)
                self.assertEqual(positions[3][1]-positions[2][1],16)
                pipe.send_text("\r")
                await wait_until(lambda:ui.state.turns==1)
                self.assertFalse(any("从一个具体任务开始。" in line for line in screen_rows()))
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                await wait_until(lambda:not ui.controller.active.is_set())
                pipe.send_text("/new\r")
                await wait_until(lambda:ui.state.welcome)
                self.assertFalse(any("从一个具体任务开始。" in line for line in screen_rows()))
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_pi_editor_grows_scrolls_and_keeps_footer_visible(self):
        class SmallOutput(DummyOutput):
            def get_size(self):
                return Size(rows=12, columns=80)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=SmallOutput())
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            try:
                await wait_until(lambda: ui.app.is_running)
                for text, height in [("", 1), ("中文" * 50, 3), ("\n".join(f"行{index}" for index in range(9)), 5)]:
                    ui.draft.text = text
                    ui.draft.buffer.cursor_position = len(text)
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 5)
                    self.assertEqual(ui.draft.window.render_info.window_height, height)
                    screen = ui.app.renderer.last_rendered_screen
                    self.assertEqual(screen.cursor_positions[ui.draft.window].y, 9)
                    editor_top = 10 - height
                    self.assertEqual(screen.data_buffer[editor_top][ui._inset()].char, "❯")
                    self.assertEqual(screen.data_buffer[editor_top][ui._inset()+1].char, " ")
                    self.assertEqual(ui.draft.window.right_margins, [])
                    bottom = "".join(screen.data_buffer[11][column].char for column in range(80))
                    self.assertIn("Not configured", bottom)
                    self.assertNotIn("Ctrl+C×2 退出", bottom)
                self.assertGreater(ui.draft.window.vertical_scroll, 0)
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task, 5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_pi_footer_preserves_status_and_notice_priority(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory),
                CodeAtlasConfig(model_endpoint="http://localhost:1234", model_name="Model" * 80),
                UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.workspace = Path(directory) / ("长目录" * 70)
            with patch.object(ui, "_size", return_value=(80, 24)):
                self.assertLessEqual(cell_width(ui._footer()), 80)
                self.assertTrue("Unverified" in ui._footer())
                ui.state.model_status = "error"
                self.assertTrue("Request failed" in ui._footer())
                ui.state.notice = "操作通知"
                ui.state.error = "实际错误"
                ui.controller.active.set()
                self.assertIn("实际错误", ui._status())
                ui.state.closing = True
                self.assertIn("waiting", ui._status())
                ui.state.closing = False
                ui.state.error = ""
                self.assertIn("操作通知", ui._status())
                ui.state.notice = ""
                self.assertIn("Running", ui._status())
                ui.controller.active.clear()
                self.assertEqual(ui._status(), "")

    async def test_patch_and_test_require_separate_exact_keyboard_approvals(self):
        from tests.test_coding_workflow import FixtureBackend, response as tool_response
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root=Path(directory)
            (root/"tests").mkdir()
            target=root/"module.py"
            target.write_bytes(b"value = 1\n")
            backend=FixtureBackend([0])
            model=FakeModel([
                tool_response("propose_patch",{"changes":[{"path":"module.py","base_sha256":hashlib.sha256(b"value = 1\n").hexdigest(),"content":"value = 2\n"}]},"patch"),
                tool_response("run_tests",{"paths":["module.py","tests"]},"tests"),
                tool_response(),
            ])
            ui=TerminalUI(root,CodeAtlasConfig(),backend,input=pipe,output=DummyOutput(),model_factory=lambda:model)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("修复并测试\r")
                await wait_until(lambda:ui.state.approval is not None)
                patch_id=ui.state.approval["operation"]["operation_id"]
                self.assertEqual(target.read_bytes(),b"value = 1\n")
                pipe.send_text("approve "+patch_id+"\r")
                await wait_until(lambda:ui.state.approval is not None and ui.state.approval["operation"]["operation_id"]!=patch_id)
                self.assertEqual(target.read_bytes(),b"value = 2\n")
                self.assertEqual(backend.calls,0)
                self.assertEqual(ui.approval.text,"")
                test_id=ui.state.approval["operation"]["operation_id"]
                pipe.send_text("approve "+test_id+"\r")
                await wait_until(lambda:ui.state.turns==1)
                self.assertEqual(backend.calls,1)
                self.assertEqual(ui.state.status,"completed")
                self.assertTrue(ui.state.completion_report["is_complete"])
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_slash_parameters_browse_files_and_keep_editor_cursor_during_resize(self):
        class ResizableOutput(DummyOutput):
            columns=120
            def get_size(self):
                return Size(rows=40,columns=self.columns)
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root=Path(directory)
            (root/"说明.txt").write_text("实际文件内容",encoding="utf-8")
            output=ResizableOutput()
            ui=TerminalUI(root,CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=output)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("/file 说明.txt\r")
                await wait_until(lambda:"实际文件内容" in ui.body.text)
                self.assertEqual(ui.state.argument,"说明.txt")
                pipe.send_text("\x1b")
                await wait_until(lambda:ui.state.view=="chat")
                pipe.send_text("中文草稿")
                await wait_until(lambda:ui.draft.text=="中文草稿")
                cursor=ui.draft.buffer.cursor_position
                output.columns=80
                ui.app.invalidate()
                await asyncio.sleep(.15)
                self.assertEqual(ui.draft.text,"中文草稿")
                self.assertEqual(ui.draft.buffer.cursor_position,cursor)
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_busy_draft_is_queued_and_runs_after_current_task(self):
        release=threading.Event()
        class WaitingModel(FakeModel):
            def stream(self,*args,**kwargs):
                release.wait(5)
                yield from super().stream(*args,**kwargs)
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            model=WaitingModel([response("done"), response("next")])
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=DummyOutput(),model_factory=lambda:model)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("first\r")
                await wait_until(lambda:ui.state.busy)
                pipe.send_text("下一条\r")
                await wait_until(lambda:len(ui.state.pending_messages)==1 and not ui.draft.text)
                self.assertIn("下一条", ui._queue_preview())
                self.assertFalse(model.requests)
                self.assertNotIn("下一条", str(ui.controller._conversation.messages))
                self.assertNotIn("下一条", [entry.text for entry in ui.state.entries])
                self.assertEqual(ui.controller.jobs.qsize(),0)
                release.set()
                await wait_until(lambda:ui.state.turns==2 and not ui.controller.active.is_set())
                self.assertEqual(ui.draft.text,"")
                self.assertEqual(len(model.requests),2)
                self.assertEqual(ui.state.pending_messages, [])
                self.assertEqual([item["content"] for item in model.requests[1] if item["role"]=="user"][-2:], ["first", "下一条"])
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                release.set()
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_arriving_approval_closes_palette_and_keeps_blank_dedicated_field(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=DummyOutput())
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                ui.draft.text = "审批到达前的草稿"
                ui.draft.buffer.cursor_position = 2
                pipe.send_bytes(b"\x10")
                await wait_until(lambda:ui.palette_open)
                ui.controller._emit({"type":"approval","preview":{"operation":{"operation_id":"full-operation-id","action":"apply_patch"}}})
                await wait_until(lambda:ui.state.approval is not None)
                self.assertFalse(ui.palette_open)
                self.assertEqual(ui.draft.text, "审批到达前的草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                self.assertTrue(ui.app.layout.has_focus(ui.approval))
                self.assertEqual(ui.approval.text,"")
                pipe.send_text("approve partial\r")
                await wait_until(lambda:"Approval not submitted" in ui.state.notice)
                self.assertIsNotNone(ui.state.approval)
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_pipe_input_sends_chinese_then_menu_exits_and_no_stdout(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=DummyOutput(),model_factory=lambda:FakeModel([response("真实中文回答")]))
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("解释项目\r")
                await wait_until(lambda:ui.state.turns==1)
                self.assertFalse(ui.state.welcome)
                self.assertTrue(any(e.text=="真实中文回答" for e in ui.state.entries))
                pipe.send_text("/exit\r")
                await asyncio.wait_for(task,5)
                self.assertTrue(ui.controller.stopped.is_set())
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_approval_starts_empty_and_cancel_wakes_worker_without_applying(self):
        import json
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root=Path(directory)
            (root/"a.txt").write_text("before",encoding="utf-8")
            call={"id":"patch-call-1","type":"function","function":{"name":"propose_patch","arguments":json.dumps({"changes":[{"path":"a.txt","base_sha256":hashlib.sha256(b"before").hexdigest(),"content":"after"}]})}}
            model=FakeModel([{"choices":[{"message":{"role":"assistant","content":None,"tool_calls":[call]},"finish_reason":"tool_calls"}]}])
            ui=TerminalUI(root,CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=DummyOutput(),model_factory=lambda:model)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("Modified文件\r")
                await wait_until(lambda:ui.state.approval is not None)
                self.assertEqual(ui.approval.text,"")
                identifier=ui.state.approval["operation"]["operation_id"]
                pipe.send_text("approve "+identifier[:8]+"\r")
                await asyncio.sleep(.15)
                self.assertIsNotNone(ui.state.approval)
                self.assertIn("full operation_id",ui.state.notice)
                pipe.send_bytes(b"\x03")
                await wait_until(lambda:not ui.controller.active.is_set())
                await wait_until(lambda:ui.state.turns==1)
                self.assertEqual((root/"a.txt").read_text(encoding="utf-8"),"before")
                self.assertIn(ui.state.status,{"cancelled","denied"})
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task


if __name__=="__main__":
    unittest.main()
