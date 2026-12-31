import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.architecture import ArchitectureBrowser
from app.tui.inspection import python_import_graph
from app.tui.state import TerminalState
from app.tui.text import cell_width
from app.tui.views import render_view
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


def snapshot():
    paths = ["app/agent/chat.py", "app/agent/runner.py", "app/models/base.py", "app/tools/read.py", "app/tools/other.py"]
    edges = [(paths[0], paths[2], 4), (paths[0], paths[2], 8), (paths[0], paths[1], 9),
        (paths[1], paths[3], 2), (paths[4], paths[1], 3)]
    return {"status": "ok", "source": "python_ast_static", "observed_at": "2026-12-03T11:40:00+00:00",
        "nodes": [{"id": path, "path": path, "source_root": "."} for path in paths],
        "edges": [{"source": source, "target": target, "line": line, "resolution": "local"}
            for source, target, line in edges] + [
            {"source": paths[0], "target": "external:__future__", "module": "__future__", "line": 1, "resolution": "unresolved"},
            {"source": paths[0], "target": "external:os", "module": "os", "line": 2, "resolution": "unresolved"},
            {"source": paths[0], "target": "external:app.missing", "module": "app.missing", "line": 3, "resolution": "partial"}],
        "cycles": [], "errors": [], "truncated": False}


class ArchitecturePresentationTests(unittest.TestCase):
    def test_grouping_deduplication_and_collapsed_external_details(self):
        browser, data = ArchitectureBrowser(), snapshot()
        browser.update(data)
        self.assertEqual(browser.items()[0], ("module", "app/agent", "app/agent", "2 files · 2 dependencies"))
        overview = browser.render(data, 76, 24)
        self.assertNotIn("┌", overview)
        self.assertNotIn("__future__", overview)
        self.assertNotIn("external:os", overview)
        self.assertNotIn("File cycles", overview)
        self.assertIn("External / unresolved", overview)
        browser.enter(12, 3)
        self.assertEqual(len(browser.items()), 2)
        browser.enter(25, 4)
        detail = browser.render(data, 116, 32)
        self.assertIn("app/models/base.py · Line 4, 8", detail)
        self.assertEqual(detail.count("app/models/base.py"), 1)
        self.assertIn("Compiler directives\n  __future__ · Line 1", detail)
        self.assertNotIn("app.missing", detail)
        browser.enter(30, 6)
        external = browser.render(data, 116, 32)
        self.assertIn("os · Unresolved", external)
        self.assertIn("app.missing · Partially parsed", external)
        self.assertIn("app/agent/chat.py · Line 2", external)
        self.assertEqual(browser.back(), (30, 6))
        self.assertEqual(browser.back(), (25, 4))
        self.assertEqual(browser.back(), (12, 3))

    def test_refresh_preserves_selected_identity_and_returns_to_surviving_parent(self):
        browser, data = ArchitectureBrowser(), snapshot()
        browser.update(data)
        browser.enter(10, 1)
        browser.move(1)
        updated = copy.deepcopy(data)
        updated["nodes"].append({"id": "app/agent/aaa.py", "path": "app/agent/aaa.py"})
        browser.update(updated)
        self.assertEqual(browser.items()[browser.selected][1], "app/agent/runner.py")
        browser.enter(20, 2)
        deleted = copy.deepcopy(data)
        deleted["nodes"] = [node for node in deleted["nodes"] if node["id"] != "app/agent/runner.py"]
        self.assertEqual(browser.update(deleted), (20, 2))
        self.assertEqual(browser.path, (("module", "app/agent"),))
        self.assertEqual(browser.items()[browser.selected][1], "app/agent/chat.py")
        deleted = copy.deepcopy(deleted)
        deleted["nodes"] = [node for node in deleted["nodes"] if not node["id"].startswith("app/agent/")]
        self.assertEqual(browser.update(deleted), (10, 1))
        self.assertEqual(browser.path, ())

    def test_width_budget_errors_and_file_cycles_use_snapshot_evidence(self):
        state = TerminalState(view="explain", argument="architecture")
        data = snapshot()
        data.update(truncated=True, errors=[{"path": "broken.py", "code": "invalid_python_syntax"}],
            cycles=[["app/agent/chat.py", "app/models/base.py"]])
        state.views["architecture"] = data
        for width in (40, 80, 120):
            text = render_view("explain", state, width, 12)
            self.assertIn("Truncated", text)
            self.assertIn("Parse limitations", text)
            self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
        browser = state.architecture
        browser.selected = next(index for index, item in enumerate(browser.items()) if item[0] == "cycles")
        browser.enter(0, 0)
        text = browser.render(data, 76, 24)
        self.assertIn("Static file cycles", text)
        self.assertIn("app/models/base.py", text)
        cached_nodes = browser.nodes
        browser.render(data, 36, 12)
        self.assertIs(browser.nodes, cached_nodes)
        self.assertIn("Scanning", ArchitectureBrowser().render(None, 76, 24))
        self.assertIn("Scan unavailable [cancelled]", ArchitectureBrowser().render({"status": "cancelled"}, 76, 24))
        self.assertIn("No Python files", ArchitectureBrowser().render({"status": "ok", "nodes": []}, 76, 24))

    def test_refresh_changed_package_group_returns_to_overview_even_when_file_survives(self):
        data = {"status": "ok", "nodes": [{"id": "src/pkg/feature/main.py", "source_root": "src"}]}
        browser = ArchitectureBrowser()
        browser.update(data)
        browser.enter(10, 1)
        browser.enter(20, 2)
        updated = {"status": "ok", "nodes": [{"id": "src/pkg/feature/main.py", "source_root": "."}]}
        self.assertEqual(browser.update(updated), (10, 1))
        self.assertEqual(browser.path, ())
        self.assertIn("src/pkg", browser.render(updated, 76, 24))

    def test_actual_ast_snapshot_handles_src_packages_and_has_bounded_list_viewport(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "src" / "pkg" / "feature"
            package.mkdir(parents=True)
            (package / "main.py").write_text("from __future__ import annotations\nimport os\n", encoding="utf-8")
            data = python_import_graph(root)
            browser = ArchitectureBrowser()
            browser.update(data)
            self.assertIn("src/pkg/feature", browser.groups)
            self.assertEqual(len(browser.external), 1)
        data = snapshot()
        data["nodes"] += [{"id": f"extra/module{index:02}/file.py"} for index in range(30)]
        browser.update(data)
        browser.move(25)
        text = browser.render(data, 76, 24)
        self.assertEqual(sum(line.startswith(("› ", "  extra/", "  app/")) for line in text.splitlines()), 12)
        self.assertIn(browser.items()[25][2], text)
        self.assertNotIn("  app/agent ", text)


class ArchitectureInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_resize_scroll_back_and_draft_preservation_without_rescanning(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.app.ttimeoutlen = .01
            ui.app.timeoutlen = .01
            ui.draft.buffer.document = Document("保留中文草稿", 2)
            ui.state.views["architecture"] = snapshot()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as scan:
                    ui.command("/explain architecture")
                    ui.app.invalidate()
                    await wait_until(lambda: "Module overview" in ui.body.text)
                    pipe.send_text("\r")
                    await wait_until(lambda: "Modules · app/agent" in ui.body.text)
                    pipe.send_text("\x1b[B")
                    await wait_until(lambda: ui.state.architecture.selected == 1)
                    pipe.send_text("\x1b[A\r")
                    await wait_until(lambda: "File dependencies · app/agent/chat.py" in ui.body.text)
                    output.columns, output.rows = 80, 12
                    ui.app.invalidate()
                    await wait_until(lambda: ui.body.window.render_info.window_height <= 8)
                    pipe.send_text("\x1b[<65;5;5M" * 2)
                    await wait_until(lambda: ui.body.window.vertical_scroll > 0)
                    scroll = ui.body.window.vertical_scroll
                    pipe.send_text("\r")
                    await wait_until(lambda: "os · Unresolved" in ui.body.text)
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: "File dependencies · app/agent/chat.py" in ui.body.text)
                    self.assertEqual(ui.body.window.vertical_scroll, scroll)
                    for columns, rows in ((40, 12), (120, 32)):
                        output.columns, output.rows = columns, rows
                        ui.app.invalidate()
                        await wait_until(lambda: ui.body.window.render_info.window_width == columns - 2)
                        self.assertFalse(ui.app.renderer.last_rendered_screen.show_cursor)
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: "Modules · app/agent" in ui.body.text)
                    self.assertEqual(ui.state.architecture.selected, 0)
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: "Module overview" in ui.body.text)
                    scan.assert_called_once_with("architecture")
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: ui.app.layout.has_focus(ui.draft))
                    self.assertEqual(ui.draft.text, "保留中文草稿")
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
            finally:
                await finish(ui, task)

    async def test_refresh_deleted_file_fallback_and_approval_focus(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.state.views["architecture"] = snapshot()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "request_view", return_value=True) as scan:
                    ui.command("/explain architecture")
                    ui.app.invalidate()
                    await wait_until(lambda: "Module overview" in ui.body.text)
                    pipe.send_text("\r\r")
                    await wait_until(lambda: "File dependencies · app/agent/chat.py" in ui.body.text)
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: scan.call_count == 2)
                    updated = snapshot()
                    updated["nodes"] = [node for node in updated["nodes"] if node["id"] != "app/agent/chat.py"]
                    ui.controller._emit({"type": "view_loaded", "key": "architecture", "data": updated})
                    await wait_until(lambda: "Modules · app/agent" in ui.body.text)
                    self.assertIn("returned to available level", ui.state.notice)
                    self.assertEqual(ui.state.architecture.items()[ui.state.architecture.selected][1], "app/agent/runner.py")
                    ui.controller._emit({"type": "approval", "preview": {"operation": {"operation_id": "complete-id", "action": "apply_patch"}}})
                    await wait_until(lambda: ui.app.layout.has_focus(ui.approval))
                    path = ui.state.architecture.path
                    with patch.object(ui.controller, "answer_approval", return_value=False) as answer:
                        pipe.send_text("approve complete-id\r")
                        await wait_until(lambda: answer.called)
                    self.assertEqual(ui.state.architecture.path, path)
                    self.assertTrue(ui.app.layout.has_focus(ui.approval))
            finally:
                await finish(ui, task)
