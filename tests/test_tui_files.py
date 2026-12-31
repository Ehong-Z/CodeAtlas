import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class FileBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_browsing_parent_selection_scroll_and_draft_restoration(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root = Path(directory)
            (root / "app").mkdir()
            target = root / "app" / "说明.txt"
            target.write_text("实际中文文件内容", encoding="utf-8")
            for index in range(30):
                (root / f"文件{index:02}.txt").write_text("只读", encoding="utf-8")
            ui = TerminalUI(root, CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.text = "原来的中文草稿"
            ui.draft.buffer.cursor_position = 3

            def read(name, argument):
                data = ui.controller.inspection.directory(argument or ".") if name == "files" else ui.controller.inspection.file(argument)
                ui.controller._emit({"type": "view_loaded", "key": name + (":" + argument if argument else ""), "data": data})
                return True

            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", side_effect=read) as request, patch.object(ui.controller, "submit") as submit:
                    pipe.send_bytes(b"\x10")
                    await wait_until(lambda: ui.palette_open)
                    pipe.send_text("files\r")
                    await wait_until(lambda: "app/" in ui.body.text)
                    self.assertTrue(ui.app.layout.has_focus(ui.file_search))
                    self.assertTrue(ui.body.window.always_hide_cursor())
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.argument == "app" and "说明.txt" in ui.body.text)
                    pipe.send_text("\r")
                    await wait_until(lambda: "实际中文文件内容" in ui.body.text)
                    self.assertEqual(ui.state.view, "file")
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.state.view == "files" and "› └── 说明.txt" in ui.body.text)
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.state.argument == "" and "app/" in ui.body.text)
                    count = request.call_count
                    pipe.send_text("\x1b[D")
                    await asyncio.sleep(.12)
                    self.assertEqual(request.call_count, count)
                    pipe.send_text("\x1b[B" * 25)
                    await wait_until(lambda: ui.row_index == 25 and ui.body.window.vertical_scroll > 0)
                    for columns, rows in ((80, 24), (40, 12)):
                        ui.app.output.columns, ui.app.output.rows = columns, rows
                        ui.app.invalidate()
                        await asyncio.sleep(.12)
                        info = ui.body.window.render_info
                        self.assertIn(ui.body.buffer.document.cursor_position_row, info.displayed_lines)
                        self.assertEqual(ui.draft.buffer.cursor_position, 3)
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.view == "file" and "Read only" in ui.body.text)
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.state.view == "files" and ui.row_index == 25)
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.draft.text, "原来的中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 3)
                    self.assertEqual(target.read_text("utf-8"), "实际中文文件内容")
                    submit.assert_not_called()
            finally:
                await finish(ui, task)

    async def test_direct_paths_keep_arguments_and_failed_reads_do_not_navigate(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root = Path(directory)
            (root / "子目录").mkdir()
            ui = TerminalUI(root, CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as read:
                    pipe.send_text("/files 子目录\r")
                    await wait_until(lambda: ui.state.view == "files")
                    read.assert_called_once_with("files", "子目录")
                    self.assertTrue(ui.app.layout.has_focus(ui.file_search))
                    ui.state.views["files:子目录"] = {"status": "denied", "path": "子目录"}
                    pipe.send_text("\x1b[D")
                    await asyncio.sleep(.12)
                    read.assert_called_once()
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    ui.state.approval = {"operation": {"operation_id": "pending"}}
                    self.assertFalse(ui.command("/files"))
                    self.assertFalse(ui.command("/file 子目录/说明.txt"))
                    read.assert_called_once()
            finally:
                await finish(ui, task)

    async def test_search_preview_parent_no_match_refresh_and_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root = Path(directory)
            (root / "src").mkdir()
            target = root / "src" / "中文 notes.txt"
            target.write_text("预览原文", encoding="utf-8")
            (root / "src" / "other.txt").write_text("另一个", encoding="utf-8")
            (root / "README.md").write_text("说明", encoding="utf-8")
            ui = TerminalUI(root, CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.buffer.document = Document("保留草稿", 2)

            def read(name, argument):
                data = ui.controller.inspection.directory(argument or ".") if name == "files" else ui.controller.inspection.file(argument)
                ui.controller._emit({"type": "view_loaded", "key": name + (":" + argument if argument else ""), "data": data})
                return True

            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", side_effect=read) as request, patch.object(ui.controller, "submit") as submit:
                    ui.command("/files")
                    pipe.send_text("src")
                    await wait_until(lambda: "1 / 2 items" in ui.body.text)
                    self.assertNotIn("README.md", ui.body.text)
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.argument == "src" and "other.txt" in ui.body.text)
                    self.assertEqual(ui.file_search.text, "")
                    pipe.send_text("中文 notes")
                    await wait_until(lambda: "1 / 2 items" in ui.body.text)
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.file_search.buffer.cursor_position == len("中文 notes") - 1)
                    self.assertEqual(ui.state.argument, "src")
                    pipe.send_text("\r")
                    await wait_until(lambda: ui.state.view == "file" and "预览原文" in ui.body.text)
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.state.view == "files")
                    self.assertEqual(ui.file_search.text, "中文 notes")
                    self.assertEqual(ui.file_search.buffer.cursor_position, len("中文 notes") - 1)
                    pipe.send_text("\x1b\x1b[D")
                    await wait_until(lambda: ui.state.argument == "" and ui.file_search.text == "src")
                    self.assertEqual(ui.row_index, 0)
                    ui.file_search.text = "没有匹配项"
                    await wait_until(lambda: "No matching files" in ui.body.text)
                    count = request.call_count
                    pipe.send_text("\r")
                    await asyncio.sleep(.12)
                    self.assertEqual(request.call_count, count)
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: request.call_count == count + 1)
                    self.assertEqual(ui.file_search.text, "没有匹配项")
                    ui.controller._emit({"type": "view_loaded", "key": "files:src", "data": {"status": "ok", "entries": []}})
                    await asyncio.sleep(.12)
                    self.assertTrue(ui.app.layout.has_focus(ui.file_search))
                    self.assertEqual(ui.state.argument, "")
                    for columns, rows in ((80, 24), (40, 12)):
                        ui.app.output.columns, ui.app.output.rows = columns, rows
                        ui.app.invalidate()
                        await asyncio.sleep(.12)
                        self.assertTrue(ui.app.layout.has_focus(ui.file_search))
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertEqual(ui.draft.text, "保留草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertEqual(target.read_text("utf-8"), "预览原文")
                    submit.assert_not_called()
            finally:
                await finish(ui, task)
