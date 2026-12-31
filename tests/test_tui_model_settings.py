import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.cli.model_settings import ModelSettingsSession
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.models.model_discovery import ModelDiscoveryError
from app.tui.application import TerminalUI
from app.tui.text import cell_width
from tests.test_tui_input import wait_until


class Output(DummyOutput):
    columns, rows = 120, 32

    def get_size(self):
        return Size(rows=self.rows, columns=self.columns)


def settings_ui(directory, pipe, **kwargs):
    settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://model.example/v1", model_name="current"),
        Path(directory) / "config.toml", environ={"CODEATLAS_MODEL_API_KEY": "synthetic-existing-key"})
    return TerminalUI(Path(directory), settings.config, UnavailableBackend(), input=pipe,
        output=Output(), model_settings=settings, **kwargs)


async def finish(ui, task):
    ui.controller.shutdown(wait=True)
    if not task.done():
        ui.app.exit()
    await task


class TuiModelSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_cursor_is_visible_only_in_editable_settings_modes(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.draft.text = "保留中文草稿"
            ui.draft.buffer.cursor_position = 2
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.command("/settings")
                panel = ui.settings_panel
                for mode in ("form", "provider", "protocol", "reasoning", "details", "models",
                             "model_endpoint", "api_key", "model_name", "form"):
                    for columns, rows in ((120, 32), (80, 12)):
                        with self.subTest(mode=mode, columns=columns):
                            ui.app.output.columns, ui.app.output.rows = columns, rows
                            rendered.clear()
                            panel._show(mode)
                            await asyncio.wait_for(rendered.wait(), 5)
                            self.assertEqual(ui.app.renderer.last_rendered_screen.show_cursor,
                                mode in {"models", "model_endpoint", "api_key", "model_name"})
                            self.assertTrue(ui.app.layout.has_focus(panel.editor))
                rendered.clear()
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui._settings_open)
                await wait_until(lambda: ui.app.renderer.last_rendered_screen.show_cursor)
                self.assertTrue(ui.app.renderer.last_rendered_screen.show_cursor)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                self.assertEqual(ui.draft.text, "保留中文草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
            finally:
                await finish(ui, task)

    async def test_key_editor_is_compact_and_paste_can_save_connection_directly(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.draft.text = "保留任务草稿"
            ui.draft.buffer.cursor_position = 2
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.command("/settings")
                panel = ui.settings_panel
                panel._stage("model_endpoint", "https://changed.example/v1")
                panel._show("api_key")
                for columns, rows in ((120, 32), (80, 24), (40, 12)):
                    ui.app.output.columns, ui.app.output.rows = columns, rows
                    ui.app.invalidate()
                    await asyncio.sleep(.15)
                    screen = ui.app.renderer.last_rendered_screen
                    self.assertLessEqual(screen.cursor_positions[panel.editor.window].y, 9)
                    self.assertTrue(ui.app.layout.has_focus(panel.editor))
                    self.assertTrue(all(cell_width(text) <= columns - 2 for _, text in panel._rows()))
                ui.app.output.columns, ui.app.output.rows = 120, 32
                pipe.send_text("\x1b[200~synthetic-direct-key\x1b[201~")
                await wait_until(lambda: panel.editor.text == "synthetic-direct-key")
                await asyncio.sleep(.15)
                screen = ui.app.renderer.last_rendered_screen
                rendered = "\n".join("".join(screen.data_buffer[row][col].char for col in range(120)) for row in range(32))
                self.assertIn("API Key ›", rendered)
                self.assertIn("Entered 20 chars", rendered)
                self.assertIn("*", rendered)
                self.assertNotIn("synthetic-direct-key", rendered)
                with patch("app.cli.model_settings.save_api_key") as save_key:
                    pipe.send_bytes(b"\x13")
                    await wait_until(lambda: not ui._settings_open)
                    save_key.assert_called_once_with("https://changed.example/v1/chat/completions", "openai_chat", "synthetic-direct-key")
                self.assertEqual(ui.model_settings.api_key, "synthetic-direct-key")
                self.assertEqual(ui.config.model_endpoint, "https://changed.example/v1/chat/completions")
                self.assertNotIn("synthetic-direct-key", ui.model_settings.path.read_text("utf-8"))
                self.assertEqual(panel.payload, {})
                panel.editor.buffer.undo()
                self.assertEqual(panel.editor.text, "")
                self.assertEqual(ui.draft.text, "保留任务草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
            finally:
                await finish(ui, task)

    async def test_direct_save_validates_key_and_keeps_pending_changes_on_failure(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.command("/settings")
                panel = ui.settings_panel
                panel._show("api_key", "invalid key")
                with patch.object(ui.controller, "update_model") as update:
                    pipe.send_bytes(b"\x13")
                    await wait_until(lambda: "Invalid key" in panel.message)
                    update.assert_not_called()
                self.assertNotIn("api_key", panel.payload)
                self.assertEqual(ui.model_settings.api_key, "synthetic-existing-key")
                panel._show("api_key", "synthetic-retry-key")
                external = '[codeatlas]\nmodel_name = "external"\n'
                ui.model_settings.path.write_text(external, encoding="utf-8")
                pipe.send_bytes(b"\x13")
                await wait_until(lambda: "Save failed" in panel.message)
                self.assertTrue(ui._settings_open)
                self.assertEqual(panel.payload["api_key"], "synthetic-retry-key")
                self.assertEqual(panel.editor.text, "")
                panel.editor.buffer.undo()
                self.assertEqual(panel.editor.text, "")
                self.assertEqual(ui.model_settings.path.read_text("utf-8"), external)
                self.assertEqual(ui.model_settings.api_key, "synthetic-existing-key")
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: panel.mode == "form")
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui._settings_open)
                self.assertEqual(panel.payload, {})
            finally:
                await finish(ui, task)

    async def test_direct_save_with_blank_key_preserves_and_delete_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.command("/settings")
                panel = ui.settings_panel
                panel._show("api_key")
                with patch("app.cli.model_settings.save_api_key") as save_key, patch("app.cli.model_settings.delete_api_key") as delete_key:
                    pipe.send_bytes(b"\x13")
                    await wait_until(lambda: not ui._settings_open)
                    save_key.assert_not_called()
                    delete_key.assert_not_called()
                    self.assertEqual(ui.model_settings.api_key, "synthetic-existing-key")
                    ui.command("/settings")
                    panel._show("api_key", "/delete")
                    pipe.send_bytes(b"\x13")
                    await wait_until(lambda: not ui._settings_open)
                    delete_key.assert_called_once_with("https://model.example/v1", "openai_chat")
                    self.assertEqual(ui.model_settings.api_key, "")
            finally:
                await finish(ui, task)

    async def test_key_is_masked_staged_wiped_on_cancel_and_saved_only_explicitly(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.draft.text = "保留任务草稿"
            ui.draft.buffer.cursor_position = 2
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                self.assertTrue(ui.command("/settings"))
                panel = ui.settings_panel
                panel._show("api_key")
                pipe.send_text("synthetic-pending-key")
                await wait_until(lambda: panel.editor.text == "synthetic-pending-key")
                await asyncio.sleep(.15)
                screen = ui.app.renderer.last_rendered_screen
                rendered = "\n".join("".join(screen.data_buffer[row][col].char for col in range(120)) for row in range(32))
                self.assertNotIn("synthetic-pending-key", rendered)
                self.assertIn("*", rendered)
                pipe.send_text("\r")
                await wait_until(lambda: panel.mode == "form")
                self.assertEqual(panel.payload["api_key"], "synthetic-pending-key")
                self.assertEqual(panel._items()[panel.index][0], "api_key")
                self.assertEqual(ui.model_settings.api_key, "synthetic-existing-key")
                self.assertFalse(ui.model_settings.path.exists())
                self.assertEqual(panel.editor.text, "")
                self.assertEqual(panel.editor.buffer.history.get_strings(), [])
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: not ui._settings_open)
                panel.editor.buffer.undo()
                self.assertEqual(panel.editor.text, "")
                self.assertEqual(panel.payload, {})
                self.assertEqual(ui.draft.text, "保留任务草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, 2)
                self.assertFalse(ui.model_settings.path.exists())
                ui.command("/settings")
                panel._show("api_key")
                pipe.send_text("synthetic-save-key\r")
                await wait_until(lambda: panel.mode == "form")
                with patch("app.cli.model_settings.save_api_key") as save_key:
                    panel.index = next(i for i, item in enumerate(panel._items()) if item[0] == "save")
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui._settings_open)
                    save_key.assert_called_once()
                self.assertNotIn("synthetic-save-key", ui.model_settings.path.read_text("utf-8"))
                self.assertEqual(ui.model_settings.api_key, "synthetic-save-key")
                self.assertIsNone(ui.state.model_status)
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
            finally:
                await finish(ui, task)

    async def test_model_picker_fetches_only_on_refresh_stays_responsive_and_switches(self):
        entered, release = threading.Event(), threading.Event()
        def discover(config, key):
            entered.set()
            release.wait(5)
            return {"models": [{"id": "alpha-model"}, {"id": "beta-model"}], "truncated": False}
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.draft.text = "keep draft"
            ui.draft.buffer.cursor_position = 3
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch("app.tui.model_settings.discover_models", side_effect=discover) as fetch:
                    ui.command("/model")
                    panel = ui.settings_panel
                    self.assertEqual(panel.mode, "models")
                    fetch.assert_not_called()
                    panel.index = next(i for i, item in enumerate(panel._items()) if item[0] == "refresh")
                    pipe.send_text("\r")
                    await wait_until(entered.is_set)
                    pipe.send_text("alpha")
                    await wait_until(lambda: panel.editor.text == "alpha")
                    self.assertTrue(panel.loading)
                    self.assertFalse(ui.model_settings.path.exists())
                    release.set()
                    await wait_until(lambda: not panel.loading)
                    self.assertEqual(panel._items()[0][0], "model:alpha-model")
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui._settings_open)
                    fetch.assert_called_once()
                    self.assertEqual(ui.config.model_name, "alpha-model")
                    self.assertEqual(ui.controller.config.model_name, "alpha-model")
                    self.assertEqual(ui.draft.text, "keep draft")
                    self.assertEqual(ui.draft.buffer.cursor_position, 3)
                    self.assertIsNone(ui.state.model_status)
                    ui.command("/model")
                    self.assertIn("model:beta-model", [item[0] for item in panel._items()])
                    self.assertEqual(fetch.call_count, 1)
            finally:
                release.set()
                await finish(ui, task)

    async def test_cancel_ignores_stale_discovery_and_failure_allows_manual_model(self):
        entered, release = threading.Event(), threading.Event()
        def discover(config, key):
            entered.set()
            release.wait(5)
            return {"models": [{"id": "stale-model"}], "truncated": False}
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                panel = ui.settings_panel
                with patch("app.tui.model_settings.discover_models", side_effect=discover):
                    ui.command("/model")
                    panel.refresh()
                    await wait_until(entered.is_set)
                    panel.close()
                    ui.command("/model")
                    release.set()
                    await asyncio.sleep(.2)
                    self.assertFalse(panel.loading)
                    self.assertEqual(panel.cache, {})
                with patch("app.tui.model_settings.discover_models", side_effect=ModelDiscoveryError("authentication_error")):
                    panel.refresh()
                    await wait_until(lambda: not panel.loading)
                    self.assertIn("Load failed", panel.message)
                    pipe.send_text("manual-model")
                    await wait_until(lambda: panel.editor.text == "manual-model")
                    panel.index = next(i for i, item in enumerate(panel._items()) if item[0] == "model_name")
                    pipe.send_text("\r")
                    await wait_until(lambda: panel.mode == "model_name")
                    self.assertEqual(panel.editor.text, "manual-model")
                    pipe.send_text("\r")
                    await wait_until(lambda: not ui._settings_open)
                    self.assertEqual(ui.config.model_name, "manual-model")
            finally:
                release.set()
                await finish(ui, task)

    async def test_inline_panel_resizes_and_two_ctrl_c_restore_draft_then_exit(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.draft.text = "保留草稿"
            task = asyncio.create_task(ui.app.run_async())
            ui.controller.start()
            try:
                await wait_until(lambda: ui.app.is_running and not ui.controller.active.is_set())
                ui.command("/settings")
                panel = ui.settings_panel
                panel.index = 7
                for columns, rows in ((120, 32), (80, 24), (40, 12)):
                    ui.app.output.columns, ui.app.output.rows = columns, rows
                    ui.app.invalidate()
                    await asyncio.sleep(.15)
                    self.assertTrue(ui.app.layout.has_focus(panel.editor))
                    self.assertTrue(all(cell_width(text) <= columns - 2 for _, text in panel._rows()))
                    self.assertIn("Save", "".join(text for _, text in panel._rows()))
                    self.assertIn(panel.editor.window, ui.app.renderer.last_rendered_screen.cursor_positions)
                pipe.send_bytes(b"\x03")
                await wait_until(lambda: not ui._settings_open)
                self.assertEqual(ui.draft.text, "保留草稿")
                self.assertFalse(ui.state.closing)
                pipe.send_bytes(b"\x03")
                await asyncio.wait_for(task, 5)
                self.assertTrue(ui.state.closing)
            finally:
                await finish(ui, task)

    async def test_pending_approval_and_external_config_conflict_prevent_save(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.command("/settings")
            panel = ui.settings_panel
            panel.payload = {"model_name": "changed"}
            ui.controller._preview = {"operation": {"operation_id": "pending"}}
            panel.save()
            self.assertFalse(ui.model_settings.path.exists())
            self.assertEqual(ui.config.model_name, "current")
            self.assertTrue(ui._settings_open)
            ui.controller._preview = None
            external = '[codeatlas]\nmodel_name = "external"\n'
            ui.model_settings.path.write_text(external, encoding="utf-8")
            panel.save()
            self.assertEqual(ui.model_settings.path.read_text("utf-8"), external)
            self.assertEqual(ui.config.model_name, "current")
            self.assertIn("Save failed", panel.message)

    async def test_changed_connection_discovery_uses_only_its_own_credential(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            with patch("app.cli.model_settings.load_api_key", return_value="synthetic-new-key") as load_key:
                candidate, key = ui.model_settings.discovery_candidate({"model_endpoint": "https://other.example/v1"})
            self.assertEqual(key, "synthetic-new-key")
            self.assertNotEqual(key, ui.model_settings.api_key)
            load_key.assert_called_once_with(candidate.model_endpoint, candidate.model_protocol)
            self.assertEqual(ui.config.model_endpoint, "https://model.example/v1")
            self.assertFalse(ui.model_settings.path.exists())

    async def test_connection_fields_are_staged_and_provider_changes_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = settings_ui(directory, pipe)
            ui.command("/settings")
            panel = ui.settings_panel
            panel.cache[panel._identity()] = ["old-cached"]
            panel._show("model_endpoint", "https://changed.example/v1")
            panel.enter()
            self.assertEqual(panel.payload["model_endpoint"], "https://changed.example/v1")
            self.assertEqual(ui.config.model_endpoint, "https://model.example/v1")
            self.assertFalse(ui.model_settings.path.exists())
            self.assertEqual(panel.cache, {})
            self.assertEqual(panel._items()[panel.index][0], "model_endpoint")
            panel._show("model_endpoint", "https://discard.example/v1")
            panel.escape()
            self.assertEqual(panel.payload["model_endpoint"], "https://changed.example/v1")
            panel._show("provider")
            panel.index = next(i for i, item in enumerate(panel._items()) if item[0] == "anthropic")
            panel.enter()
            self.assertEqual(panel.payload["model_protocol"], "anthropic_messages")
            self.assertEqual(panel.payload["model_endpoint"], "https://api.anthropic.com/v1")
            self.assertIn("this connection", panel._key_label())
            panel.close()
            self.assertEqual(ui.config.model_protocol, "openai_chat")
            self.assertFalse(ui.model_settings.path.exists())


if __name__ == "__main__":
    unittest.main()
