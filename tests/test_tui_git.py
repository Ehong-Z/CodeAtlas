import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.panels import git_changes, git_graph, git_panel
from app.tui.text import cell_width
from tests import test_git_history
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class GitPresentationTests(unittest.TestCase):
    def test_status_explains_index_worktree_renames_conflicts_and_unknown(self):
        text = "\n".join(git_changes({"porcelain": '## main\nMM app.py\nR  "旧 文件.txt" -> "新 文件.txt"\n?? 新文件.txt\nUU conflict.txt\n D removed.txt\n T binary.bin\n X future.txt\n!invalid\n'}))
        for expected in ("Branch  main", "Conflicts · 1 items", "Staged · 2 items", "Unstaged · 4 items", "Untracked · 1 items", "Renamed", "Unmerged  conflict.txt", "Deleted  removed.txt", "Type changed  binary.bin", "Unknown status [X]", "Other status", '"旧 文件.txt" -> "新 文件.txt"'):
            self.assertIn(expected, text)
        self.assertEqual(text.count("Modified  app.py"), 2)
        self.assertNotIn("No recorded workspace changes", "\n".join(git_changes({"porcelain": "", "truncated": True})))
        self.assertIn("clean state unknown", "\n".join(git_changes({"porcelain": "", "truncated": True})))
        self.assertIn("No recorded workspace changes", "\n".join(git_changes({"porcelain": "## main\n"})))

    def test_real_merge_objects_render_graph_without_changing_repository(self):
        fixture = test_git_history.GitHistoryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.repository()
        first = fixture.commit_object("初始提交")
        left = fixture.commit_object("主线Modified", [first])
        right = fixture.commit_object("分支Modified", [first])
        head = fixture.commit_object("合并两条开发线", [left, right])
        marker = fixture.root / ".git"
        before = {path.relative_to(marker).as_posix(): path.read_bytes() for path in marker.rglob("*") if path.is_file()}
        from app.tui.inspection import InspectionService
        data = InspectionService(fixture.root).git_history()
        self.assertEqual(data["status"], "ok", data)
        for width in (116, 76, 36):
            text = git_panel(data, "history", width + 4)
            graph = git_graph(data["commits"], width=width, head=head)
            self.assertIn("[History]", text)
            self.assertIn("HEAD · 合并", text)
            self.assertIn("◎", text)
            self.assertIn("│─╮", text)
            self.assertIn("│─╯", text)
            self.assertEqual(sum("○" in line for line in graph), 3)
            self.assertTrue(all(cell_width(line) <= width for line in graph))
        self.assertEqual(before, {path.relative_to(marker).as_posix(): path.read_bytes() for path in marker.rglob("*") if path.is_file()})

    def test_octopus_merge_cutoff_and_untrusted_labels_stay_bounded(self):
        commits = [{"oid": "a" * 40, "parents": [c * 40 for c in "bcdefghi"], "subject": "标题\n伪造一行\x1b[31m", "author": "作者\n另一行"}]
        for width in (76, 16, 1):
            rows = git_graph(commits, width=width)
            self.assertTrue(all(cell_width(row) <= width for row in rows))
            self.assertTrue(all("\n" not in row and "\x1b" not in row for row in rows))
        text = "\n".join(git_graph(commits, width=76))
        self.assertIn("◎", text)
        self.assertIn("┬", text)
        self.assertIn("Parents outside range", text)
        self.assertIn("Lanes clipped", "\n".join(git_graph(commits, width=16)))


class GitBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_menu_tabs_scroll_refresh_and_original_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.text = "保留中文草稿"
            ui.draft.buffer.cursor_position = 2
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as read, patch.object(ui.controller, "submit") as submit, patch.object(ui.controller, "apply_conflict_draft") as apply:
                    pipe.send_bytes(b"\x10")
                    await wait_until(lambda: ui.palette_open)
                    pipe.send_text("git\r")
                    await wait_until(lambda: ui.state.view == "git")
                    read.assert_called_once_with("git", "status")
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    self.assertTrue(ui.body.window.always_hide_cursor())
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    for section in ("diff", "history", "conflicts", "status"):
                        pipe.send_text("\x1b[C")
                        await wait_until(lambda: ui.state.argument == section)
                        read.assert_called_with("git", section)
                    pipe.send_text("\x1b[D")
                    await wait_until(lambda: ui.state.argument == "conflicts")
                    ui.controller._emit({"type": "view_loaded", "key": "git:conflicts", "data": {"status": "ok", "files": []}})
                    await wait_until(lambda: "[Conflicts]" in ui.body.text and "No recorded conflicts" in ui.body.text)
                    count = read.call_count
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: read.call_count == count + 1)
                    read.assert_called_with("git", "conflicts")
                    pipe.send_text("\x1b[C")
                    await wait_until(lambda: ui.state.argument == "status")
                    ui.controller._emit({"type": "view_loaded", "key": "git:status", "data": {"status": "ok", "porcelain": " M 普通文件.txt\n" * 80}})
                    await wait_until(lambda: "普通文件.txt" in ui.body.text)
                    for columns, rows in ((80, 24), (40, 12)):
                        ui.app.output.columns, ui.app.output.rows = columns, rows
                        ui.app.invalidate()
                        await asyncio.sleep(.12)
                        pipe.send_text("\x1b[6~" * 3)
                        await wait_until(lambda: ui.body.window.vertical_scroll > 0)
                    pipe.send_text("\r")
                    await asyncio.sleep(.12)
                    submit.assert_not_called()
                    apply.assert_not_called()
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.draft.text, "保留中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
            finally:
                await finish(ui, task)

    async def test_direct_arguments_busy_refresh_late_data_and_guards(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as read:
                    pipe.send_text("/git conflicts 有 空格.txt\r")
                    await wait_until(lambda: ui.state.view == "git")
                    read.assert_called_once_with("git", "conflicts 有 空格.txt")
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: read.call_count == 2)
                    read.assert_called_with("git", "conflicts 有 空格.txt")
                    pipe.send_text("\x1b[C")
                    await wait_until(lambda: ui.state.argument == "status")
                    ui.controller._emit({"type": "view_loaded", "key": "git:conflicts 有 空格.txt", "data": {"status": "ok", "files": [{"path": "迟到的Conflicts.txt"}]}})
                    await asyncio.sleep(.12)
                    self.assertNotIn("迟到的Conflicts.txt", ui.body.text)
                    for command in ("/git other", "/git diff file.txt", "/git history --all"):
                        count = read.call_count
                        self.assertFalse(ui.command(command))
                        self.assertEqual(read.call_count, count)
                    read.return_value = False
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: "latest snapshot" in ui.state.notice)
                    for flag in ("_settings_open", "_sessions_open"):
                        setattr(ui, flag, True)
                        self.assertFalse(ui.command("/git"))
                        setattr(ui, flag, False)
                    ui.state.approval = {"operation": {"operation_id": "pending"}}
                    self.assertFalse(ui.command("/git history"))
                    ui.state.approval = None
                    ui.state.closing = True
                    self.assertFalse(ui.command("/git"))
            finally:
                await finish(ui, task)

    async def test_actual_nonrepository_results_remain_errors_in_every_section(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root = Path(directory)
            ui = TerminalUI(root, CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            def read(name, argument):
                ui.controller._inspect(name, argument)
                return True
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", side_effect=read):
                    for section in ("status", "diff", "history", "conflicts"):
                        ui.command("/git " + section)
                        await wait_until(lambda: "not_repository" in ui.body.text)
                        self.assertNotIn("No commits", ui.body.text)
                        self.assertNotIn("No tracked diff", ui.body.text)
                        self.assertNotIn("No recorded conflicts", ui.body.text)
                    self.assertEqual(list(root.iterdir()), [])
            finally:
                await finish(ui, task)
