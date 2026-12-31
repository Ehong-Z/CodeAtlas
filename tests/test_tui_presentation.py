"""Evidence-backed labels, inert summaries and actual ANSI renderer checks."""

import asyncio
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output, _256_colors

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.models.redaction import redaction_secrets
from app.tui.application import TerminalUI
from app.tui.startup_status import footer_line
from app.tui.state import Entry, TerminalState, _event_timestamp
from app.tui.text import cell_width, safe_text
from app.tui.theme import TOKENS, chrome, duration_ms, status_label
from app.tui.views import approval_summary, approval_view, transcript
from tests.test_tui_input import wait_until


class PresentationTests(unittest.TestCase):
    def test_missing_event_time_remains_unknown(self):
        self.assertEqual(_event_timestamp({}), "Unknown")
        self.assertEqual(_event_timestamp({"created_at": float("nan")}), "Unknown")
        self.assertEqual(_event_timestamp({"timestamp": "recorded"}), "recorded")
        self.assertEqual(_event_timestamp({"created_at": 0}), "1970-01-01T00:00:00.000Z")

    def test_labels_preserve_interrupted_approval_and_unknown_semantics(self):
        for raw, label in (("pending", "Queued"), ("completed", "Done"),
                           ("awaiting_approval", "Awaiting approval"),
                           ("interrupted", "Interrupted"), ("denied", "Denied"),
                           ("incomplete", "Incomplete"), ("future", "Unknown")):
            self.assertEqual(status_label(raw), label)
        self.assertEqual(status_label({}), "Unknown")

    def test_invalid_durations_never_crash_or_appear_as_measurements(self):
        for value in (None, True, -1, float("nan"), float("inf"), "12"):
            state = TerminalState(entries=[Entry("tool", "read_file", "a", "ok", value)])
            self.assertNotIn("ms", transcript(state))
            self.assertIsNone(duration_ms(value))

    def test_structured_summary_and_expansion_remain_redacted(self):
        state = TerminalState()
        state.apply({"type": "tool_started", "call_id": "a", "tool_name": "read_file"})
        state.apply({"type": "tool_arguments", "call_id": "a", "arguments": {"path": "app/main.py"}})
        state.apply({"type": "tool_result", "call_id": "a", "result": {"content": "secret-value\x1b[2J"}})
        state.apply({"type": "tool_finished", "call_id": "a", "status": "failed"})
        collapsed = transcript(state)
        self.assertIn("read_file app/main.py  Failed", collapsed)
        self.assertEqual(len(collapsed.splitlines()), 1)
        self.assertNotIn("secret-value", collapsed)
        state.expanded.add("a")
        with redaction_secrets("secret-value"):
            expanded = transcript(state)
        self.assertNotIn("secret-value", expanded)
        self.assertNotIn("\x1b", expanded)

    def test_approval_never_invents_timeout_policy_or_risk(self):
        preview = {"operation": {"action": "run_command", "arguments": {"request": {"command": "echo test"}}}}
        self.assertIn("Unknown", approval_summary(preview))
        self.assertNotIn("30", approval_summary(preview))
        view = approval_view(preview, 120)
        self.assertIn("Command\necho test", view)
        self.assertIn("Risk  Unknown", view)
        self.assertIn("Policy decision\nUnknown", view)

    def test_multifile_approval_lists_files_before_unified_diff(self):
        preview = {"operation": {"action": "apply_patch"}, "diff":
                   "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
                   "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-c\n+d\n"}
        view = approval_view(preview, 120)
        self.assertIn("Files\na.py\nb.py", view)
        self.assertLess(view.index("Files"), view.index("Unified diff"))

    def test_footer_preserves_outcome_for_long_path_and_model(self):
        for width in (20, 40, 80, 120):
            line = footer_line("C:/workspace/" + "long/" * 50, "model-" * 30, width,
                               branch="feature/" * 20, status="Failed", elapsed=12.5)
            self.assertLessEqual(cell_width(line), width)
            self.assertIn("Failed", line)
            if width >= 80:
                self.assertIn("Ctx Unknown", line)

    def test_ascii_fallback_keeps_chinese_content_and_theme_is_monochrome(self):
        self.assertEqual(chrome("❯ 中文 → result", True), "> 中文 > result")
        for color in TOKENS.values():
            self.assertEqual(color[1:3], color[3:5])
            self.assertEqual(color[3:5], color[5:7])
            rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
            index = _256_colors[rgb]
            self.assertTrue(index >= 232 or index in {16, 231}, (color, index))


class AnsiRendererTests(unittest.IsolatedAsyncioTestCase):
    async def test_resize_ascii_output_toggle_and_approval_focus(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe, patch.dict("os.environ", {"CODEATLAS_ASCII": "1"}):
            size = Size(rows=24, columns=80)
            stream = StringIO()
            output = Vt100_Output(stream, lambda: size, term="xterm-256color", enable_cpr=False)
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            ui.app.ttimeoutlen, ui.app.timeoutlen = .01, .05
            ui.state.apply({"type": "turn_started", "prompt": "检查中文 " + "x" * 200})
            ui.state.apply({"type": "tool_started", "call_id": "a", "tool_name": "read_file"})
            ui.state.apply({"type": "tool_result", "call_id": "a", "text": json.dumps({"error": {"code": "path_denied"}})})
            ui.state.apply({"type": "tool_finished", "call_id": "a", "status": "denied", "duration_ms": 5})
            ui.state.apply({"type": "turn_completed", "status": "failed"})
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                for columns, rows in ((80, 24), (40, 16), (20, 12)):
                    size = Size(rows=rows, columns=columns)
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 5)
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertIn("Failed", ui._footer())
                    self.assertTrue(all(cell_width(line) <= columns - 2 for line in ui.body.text.splitlines()))
                    self.assertNotIn("❯", ui.body.text)
                    self.assertIn("中文", ui.body.text)
                pipe.send_bytes(b"\x0f")
                await wait_until(lambda: "a" in ui.state.expanded)
                pipe.send_bytes(b"\x0f")
                await wait_until(lambda: "a" not in ui.state.expanded)
                preview = {"operation": {"operation_id": "exact-operation-id", "action": "apply_patch"}}
                ui.controller.events.put({"type": "approval", "preview": preview})
                ui.app.invalidate()
                await wait_until(lambda: ui.app.layout.has_focus(ui.approval))
                await asyncio.sleep(.1)
                screen = ui.app.renderer.last_rendered_screen
                visible = "".join(screen.data_buffer[y][x].char for y in range(size.rows) for x in range(size.columns))
                self.assertNotIn("Window too small", visible)
                self.assertEqual(ui.body.buffer.cursor_position, 0)
                pipe.send_bytes(b"\x0f")
                await asyncio.sleep(.05)
                self.assertEqual(ui.approval.text, "")
                self.assertEqual(ui.state.approval, preview)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.app.layout.has_focus(ui.draft))
                self.assertEqual(ui.state.approval, preview)
                self.assertIn("\x1b[", stream.getvalue())
                self.assertNotIn("\x1b", safe_text(stream.getvalue()))
            finally:
                if not task.done():
                    ui.app.exit()
                await task
