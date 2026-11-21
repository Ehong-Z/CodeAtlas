import asyncio
import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.data_structures import Size

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.runtime.model import FakeModel
from app.tui import compass
from app.tui.application import TerminalUI
from app.tui.text import cell_width
from tests.test_tui_core import response
from tests.test_tui_compass import styled_assets


async def wait_until(predicate, timeout=5):
    async def wait():
        while not predicate():
            await asyncio.sleep(.02)
    await asyncio.wait_for(wait(), timeout)


class TuiInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_shipped_compass_renders_multiple_grayscale_shades_at_both_sizes(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = ResizableOutput()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.state.animate = False
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            try:
                await wait_until(lambda: ui.app.is_running)
                for columns, rows, left, width, height in (
                        (120, 40, 78, 36, 17), (80, 34, 50, 24, 12), (79, 34, 49, 24, 12)):
                    output.columns, output.rows = columns, rows
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 5)
                    screen = ui.app.renderer.last_rendered_screen
                    shades = {color for row in range(height) for column in range(width)
                        for color in compass._assets().get("colors", {}).values()
                        if color in screen.data_buffer[row + 1][left + column].style}
                    self.assertGreaterEqual(len(shades), 3)
                    self.assertTrue(all(color[1:3] == color[3:5] == color[5:7] for color in shades))
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task, 5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_compass_grayscale_and_style_only_redraw_preserve_chinese_draft(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        assets = styled_assets(static_frames=True)
        clock = [100.0]
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe, \
                patch("app.tui.compass._assets", return_value=assets), \
                patch("app.tui.application.time", SimpleNamespace(monotonic=lambda: clock[0])):
            output = ResizableOutput()
            workspace = Path(directory) / "中文工作区"
            workspace.mkdir()
            ui = TerminalUI(workspace, CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            body, buffer = ui.body, ui.body.buffer

            async def redraw():
                rendered.clear()
                ui.app.invalidate()
                await asyncio.wait_for(rendered.wait(), 5)

            def compass_cells():
                screen = ui.app.renderer.last_rendered_screen
                wide = output.columns == 120
                left, width, height = (78, 36, 17) if wide else (50, 24, 12)
                return [[screen.data_buffer[row + 1][left + column] for column in range(width)] for row in range(height)]

            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("中文草稿\x1b[D\x1b[D")
                await wait_until(lambda: ui.draft.text == "中文草稿" and ui.draft.buffer.cursor_position == 2)
                for columns, rows in ((120, 40), (80, 34)):
                    output.columns, output.rows = columns, rows
                    clock[0] = 100.0
                    await redraw()
                    cells = compass_cells()
                    shades = {color for row in cells for cell in row for color in assets["colors"].values()
                        if color in cell.style}
                    self.assertGreaterEqual(len(shades), 3)
                    center = cells[len(cells) // 2][len(cells[0]) // 2]
                    self.assertEqual(center.char, "+")
                    self.assertIn("#eeeeee", center.style)
                    text = ui.body.text
                    ui.body.buffer.cursor_position = 7
                    scroll = ui.body.window.vertical_scroll
                    clock[0] = 100.15
                    await redraw()
                    cells = compass_cells()
                    self.assertIn("#d0d0d0", cells[len(cells) // 2][len(cells[0]) // 2].style)
                    self.assertEqual(ui.body.text, text)
                    self.assertIs(ui.body, body)
                    self.assertIs(ui.body.buffer, buffer)
                    self.assertEqual(ui.body.buffer.cursor_position, 7)
                    self.assertEqual(ui.body.window.vertical_scroll, scroll)
                    self.assertEqual(ui.draft.text, "中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    ui.state.animate = False
                    await redraw()
                    cells = compass_cells()
                    self.assertIn("#eeeeee", cells[len(cells) // 2][len(cells[0]) // 2].style)
                    ui.state.animate = True
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task, 5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

    async def test_welcome_composer_stays_at_bottom_on_width_and_height_resize(self):
        class ResizableOutput(DummyOutput):
            columns, rows = 120, 40
            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output=ResizableOutput()
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=output,
                model_factory=lambda:FakeModel([response("done")]))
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
                for columns,rows in [(120,40),(80,34),(80,24),(80,40),(120,40),(79,34)]:
                    with self.subTest(columns=columns,rows=rows):
                        output.columns,output.rows=columns,rows
                        rendered.clear()
                        ui.app.invalidate()
                        await asyncio.wait_for(rendered.wait(),5)
                        lines=screen_rows()
                        introduction=next(i for i,line in enumerate(lines) if "从一个具体任务开始。" in line)
                        draft=next(i for i,line in enumerate(lines) if "› 中文草稿" in line)
                        self.assertFalse(any("试试" in line or "梳理 app/runtime 中的工具调用流程" in line for line in lines))
                        self.assertFalse(lines[introduction+1].strip())
                        self.assertIn("─",lines[introduction+2])
                        self.assertEqual(draft,introduction+3)
                        self.assertEqual(draft+ui.draft.window.render_info.window_height,rows-1)
                        self.assertIn("Enter 发送",lines[-1])
                        self.assertTrue(all(cell_width(line)<=columns for line in lines))
                        self.assertNotIn("从一个具体任务开始。",ui.body.text)
                        self.assertEqual(ui.draft.text,"中文草稿")
                        self.assertEqual(ui.draft.buffer.cursor_position,2)
                        self.assertTrue(ui.app.layout.has_focus(ui.draft))
                        positions.append((introduction,draft))
                self.assertEqual(positions[1][0]-positions[2][0],10)
                self.assertEqual(positions[3][1]-positions[2][1],16)
                pipe.send_text("\r")
                await wait_until(lambda:ui.state.turns==1)
                self.assertNotIn(ui.welcome_prompt,ui.app.layout.visible_windows)
                self.assertFalse(any("从一个具体任务开始。" in line for line in screen_rows()))
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                await wait_until(lambda:not ui.controller.active.is_set())
                pipe.send_text("/new\r")
                await wait_until(lambda:ui.state.welcome and ui.welcome_prompt in ui.app.layout.visible_windows)
                self.assertTrue(any("从一个具体任务开始。" in line for line in screen_rows()))
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                pipe.send_bytes(b"\x04")
                await asyncio.wait_for(task,5)
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task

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

    async def test_busy_draft_remains_editable_but_submission_is_not_queued(self):
        release=threading.Event()
        class WaitingModel(FakeModel):
            def stream(self,*args,**kwargs):
                release.wait(5)
                yield from super().stream(*args,**kwargs)
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            model=WaitingModel([response("done")])
            ui=TerminalUI(Path(directory),CodeAtlasConfig(),UnavailableBackend(),input=pipe,output=DummyOutput(),model_factory=lambda:model)
            ui.controller.start()
            task=asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda:ui.app.is_running)
                pipe.send_text("first\r")
                await wait_until(lambda:ui.state.busy)
                pipe.send_text("下一条\r")
                await wait_until(lambda:ui.draft.text=="下一条")
                self.assertIn("草稿已保留",ui.state.notice)
                self.assertEqual(ui.controller.jobs.qsize(),0)
                release.set()
                await wait_until(lambda:ui.state.turns==1)
                self.assertEqual(ui.draft.text,"下一条")
                self.assertEqual(len(model.requests),1)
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
                pipe.send_bytes(b"\x10")
                await wait_until(lambda:ui.palette_open)
                ui.controller._emit({"type":"approval","preview":{"operation":{"operation_id":"full-operation-id","action":"apply_patch"}}})
                await wait_until(lambda:ui.state.approval is not None)
                self.assertFalse(ui.palette_open)
                self.assertTrue(ui.app.layout.has_focus(ui.approval))
                self.assertEqual(ui.approval.text,"")
                pipe.send_text("approve partial\r")
                await wait_until(lambda:"审批未提交" in ui.state.notice)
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
                pipe.send_text("修改文件\r")
                await wait_until(lambda:ui.state.approval is not None)
                self.assertEqual(ui.approval.text,"")
                identifier=ui.state.approval["operation"]["operation_id"]
                pipe.send_text("approve "+identifier[:8]+"\r")
                await asyncio.sleep(.15)
                self.assertIsNotNone(ui.state.approval)
                self.assertIn("完整",ui.state.notice)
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
