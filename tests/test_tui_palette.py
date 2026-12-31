import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.palette import _match_score, filter_commands, filter_skills
from app.tui.text import cell_width
from tests.test_tui_input import wait_until


def skill_entries():
    return [
        {"name": f"global:g-{index:02}", "description": "First line\n" + "说明 " * 40, "manual_only": index == 0}
        for index in range(30)
    ] + [
        {"name": "project:g-00", "description": "Project version", "manual_only": False},
        {"name": "global:other", "description": "g description is not a name prefix", "manual_only": False},
    ]


class PiPaletteSearchTests(unittest.TestCase):
    def test_skills_prefix_scope_order_and_manual_flags(self):
        entries = skill_entries()
        matches = filter_skills(entries, "G")
        self.assertEqual(len(matches), 31)
        self.assertEqual(matches[0][0], "/skill project:g-00")
        self.assertEqual(matches[1][0], "/skill global:g-00")
        self.assertIn("[Global] [Manual only]", matches[1][1])
        self.assertNotIn("\n", matches[1][1])
        self.assertIn("First line 说明", matches[1][1])
        self.assertEqual(len(filter_skills(entries, "")), 32)
        self.assertEqual(len(filter_skills(entries, "GLOBAL:G")), 30)
        self.assertEqual(filter_skills(entries, "project:g"), [matches[0]])
        self.assertEqual(filter_skills(entries, "missing"), [])

    def test_fuzzy_commands_exact_priority_and_chinese_descriptions(self):
        items = [("/requests", "请求检查"), ("/reasoning", "Reasoning effort"), ("/files", "文件树")]
        self.assertEqual(filter_commands(items, "rsn"), [items[1]])
        self.assertEqual(filter_commands(items, "ReQuEsTs")[0], items[0])
        self.assertEqual(filter_commands(items, "reason effort"), [items[1]])
        self.assertEqual(filter_commands(items, "不存在"), [])
        self.assertEqual(filter_commands(items, " / "), items)

    def test_pi_scoring_rewards_boundaries_contiguous_and_exact_matches(self):
        self.assertEqual(_match_score("", "anything"), 0)
        self.assertLess(_match_score("run", "run"), _match_score("run", "run-tests"))
        self.assertLess(_match_score("run", "run-tests"), _match_score("run", "random-under-name"))
        self.assertLess(_match_score("opus", "openrouter claude-opus"), _match_score("opus", "openrouter tools"))
        self.assertIsNone(_match_score("abc", "cab"))


class SkillPaletteInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_skill_selection_paging_escape_diagnostics_and_scan_cache(self):
        entries = skill_entries()
        store = SimpleNamespace(entries={entry["name"]: entry for entry in entries})
        factory = Mock(side_effect=AssertionError("skill selection must not build a model"))
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe, patch("app.tui.application.SkillStore", return_value=store) as scan:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput(), model_factory=factory)
            ui.controller.submit = Mock(return_value=True)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("/skills\r")
                await wait_until(lambda: ui.draft.text == "/skills ")
                self.assertEqual(len(ui._filtered_commands()), 32)
                pipe.send_text("g")
                await wait_until(lambda: ui.draft.text == "/skills g")
                self.assertEqual(len(ui._filtered_commands()), 31)
                self.assertLessEqual(sum(style.startswith("class:palette") for style, _ in ui._palette_lines()), 8)
                pipe.send_bytes(b"\x1b[6~")
                await wait_until(lambda: ui.palette_index >= 8)
                selected = ui._filtered_commands()[ui.palette_index][0]
                pipe.send_text("\r")
                await wait_until(lambda: not ui.palette_open and ui.draft.text == selected + " ")
                pipe.send_text("检查代码")
                await wait_until(lambda: ui.draft.text.endswith("检查代码"))
                self.assertFalse(ui.palette_open)
                ui.controller.submit.assert_not_called()
                scan.assert_called_once_with(Path(directory))

                ui.draft.text = "/skills project:g"
                self.assertEqual(len(ui._filtered_commands()), 1)
                pipe.send_text("\t")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "/skill project:g-00 ")
                self.assertEqual(scan.call_count, 2)

                store.entries["global:g-new"] = {"name": "global:g-new", "description": "New skill", "manual_only": False}
                ui.draft.text = "/skills g-new"
                self.assertEqual(ui._filtered_commands()[0][0], "/skill global:g-new")
                ui.draft.text = "/skills missing"
                pipe.send_text("\r")
                await wait_until(lambda: "No matching skills" in ui.state.notice)
                self.assertTrue(ui.palette_open)
                self.assertIn("No matching skills", "".join(text for _, text in ui._palette_lines()))
                ui.controller.submit.assert_not_called()
                ui.draft.buffer.cursor_position = 9
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui.palette_open)
                self.assertEqual(ui.draft.text, "/skills missing")
                self.assertEqual(ui.draft.buffer.cursor_position, 9)
                self.assertIsNone(ui._skill_entries)
                pipe.send_text("\r")
                await wait_until(lambda: ui.controller.submit.called)
                ui.controller.submit.assert_called_once_with("/skills missing")
                ui.controller.submit.reset_mock()

                ui.draft.text = "/skills --diagnostics"
                pipe.send_text("\r")
                await wait_until(lambda: ui.controller.submit.called)
                ui.controller.submit.assert_called_once_with("/skills --diagnostics")
                self.assertEqual(scan.call_count, 3)
                self.assertIsNone(ui.controller._conversation)
                factory.assert_not_called()
            finally:
                if not task.done():
                    ui.app.exit()
                await task

    async def test_skill_rows_above_editor_resize_and_all_results_remain_reachable(self):
        class Output(DummyOutput):
            columns, rows = 100, 30

            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        entries = skill_entries()
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe, patch("app.tui.application.SkillStore", return_value=SimpleNamespace(entries={entry["name"]: entry for entry in entries})) as scan:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            task = asyncio.create_task(ui.app.run_async())
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.draft.text = "/skills g"
                for columns, rows in ((40, 12), (80, 24), (120, 40), (40, 8)):
                    output.columns, output.rows = columns, rows
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 5)
                    screen = ui.app.renderer.last_rendered_screen
                    lines = ["".join(screen.data_buffer[row][column].char for column in range(columns)) for row in range(rows)]
                    editor = next(index for index, line in enumerate(lines) if line.lstrip().startswith("❯ /skills"))
                    selected = next(index for index, line in enumerate(lines) if "› g-00" in line)
                    self.assertLess(selected, editor)
                    self.assertTrue(all(cell_width(text) <= ui._size()[0] for _, text in ui._palette_lines()))
                    self.assertLessEqual(sum(style.startswith("class:palette") for style, _ in ui._palette_lines()), 8)
                ui._move_palette(100, page=True)
                self.assertEqual(ui.palette_index, 30)
                self.assertIn("g-29", "".join(text for _, text in ui._palette_lines()))
                ui._move_palette(-100, page=True)
                self.assertEqual(ui.palette_index, 0)
                ui.draft.text = "/skills G"
                self.assertEqual(len(ui._filtered_commands()), 31)
                scan.assert_called_once()
                ui.draft.text = "/file "
                self.assertIsNone(ui._skill_entries)
                self.assertEqual(ui._filtered_commands()[0][0], "/file")
            finally:
                if not task.done():
                    ui.app.exit()
                await task
