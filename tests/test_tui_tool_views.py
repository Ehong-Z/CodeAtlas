import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.panels import session_panel
from app.tui.state import Entry, TerminalState
from app.tui.text import cell_width
from app.tui.views import _preview, render_view
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class ToolViewTests(unittest.TestCase):
    def test_cli_imports_in_fresh_process_without_agent_gate_cycle(self):
        result = subprocess.run([sys.executable, "-m", "app.cli.codeatlas", "--version"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0.7.0", result.stdout)

    def test_tool_previews_expand_retained_results_and_surface_errors(self):
        state = TerminalState()
        state.apply({"type": "tool_started", "call_id": "call-secret-id", "tool_name": "read_file"})
        state.apply({"type": "tool_arguments", "call_id": "call-secret-id", "text": '{"path":"说明.txt"}'})
        state.apply({"type": "tool_result", "call_id": "call-secret-id", "text": json.dumps({"content": "\n".join(f"line-{i:02}" for i in range(30))})})
        state.apply({"type": "tool_finished", "call_id": "call-secret-id", "status": "ok", "duration_ms": 350})
        collapsed = render_view("tools", state, 80)
        self.assertIn("Arguments", collapsed)
        self.assertIn("Result", collapsed)
        self.assertIn("说明.txt", collapsed)
        self.assertIn("0.3s", collapsed)
        self.assertIn("folded", collapsed)
        self.assertNotIn("call-secret-id", collapsed)
        state.expanded.add("call-secret-id")
        expanded = render_view("tools", state, 80)
        self.assertIn("Call ID  call-secret-id", expanded)
        self.assertIn("line-29", expanded)
        self.assertNotIn("folded", expanded)
        state.details["call-secret-id"]["tool_result"] = {"text": json.dumps({"content": "long\n" * 100,
            "exit_code": 2, "error": {"code": "tool_failed", "message": "Cannot load"}})}
        state.expanded.clear()
        text = render_view("tools", state)
        self.assertLess(text.index("Error  tool_failed"), text.index("long"))
        self.assertIn("Exit code  2", text)

    def test_invalid_truncated_json_is_inert_and_never_claims_complete_content(self):
        state = TerminalState(entries=[Entry("tool", "read_file", "a", "error")])
        state.expanded.add("a")
        state.details["a"] = {"tool_result": {"text": '{"content":"\x1b[31m部分内容\n[truncated]', "truncated": True}}
        text = render_view("tools", state, 80)
        self.assertIn("部分内容", text)
        self.assertIn("Result truncated", text)
        self.assertNotIn("\x1b", text)
        state.details["a"]["tool_result"] = {"text": '{"api_key":"must-hide","nested":{"password":"also-hide"}}'}
        text = render_view("tools", state)
        self.assertNotIn("must-hide", text)
        self.assertNotIn("also-hide", text)
        self.assertIn("<redacted>", text)
        state.details.clear()
        self.assertIn("Result details unavailable or evicted", render_view("tools", state))
        state.entries[0].status = "running"
        self.assertIn("Unknown · No final result recorded", render_view("tools", state))
        state.busy = True
        self.assertIn("Waiting for tool result", render_view("tools", state))

    def test_tail_folding_counts_wrapped_visual_lines_at_both_widths(self):
        for width in (76, 116):
            with self.subTest(width=width):
                text = "中文" * 120 + "\nlast-line"
                lines = _preview(text, width, limit=2, tail=True)
                total = len(_preview(text, width, expanded=True))
                self.assertIn(f"previous {total - 2} lines folded", lines[0])
                self.assertEqual(lines[-1], "    last-line")
                self.assertTrue(all(cell_width(line) <= width for line in lines[1:]))

    def test_run_retains_cancel_exit_unknown_and_distinguishes_log_clipping(self):
        state = TerminalState(status="cancelled")
        state.entries.extend([Entry("tool", "run_tests", "a", "cancelled"), Entry("tool", "run_tests", "b", "running")])
        for index in range(3):
            state.apply({"type": "process_started", "call_id": str(index), "span_id": str(index), "pid": 100 + index})
        state.apply({"type": "process_finished", "call_id": "0", "span_id": "0", "status": "cancelled"})
        state.apply({"type": "process_finished", "call_id": "1", "span_id": "1", "status": "failed", "exit_code": 3})
        state.apply({"type": "process_output", "call_id": "a", "text": "dropped-prefix" + "x" * 24000})
        state.apply({"type": "process_output", "call_id": "a", "text": "\nerror: 实际错误\nlast-line"})
        state.apply({"type": "process_finished", "call_id": "a", "span_id": "p-a", "status": "failed", "truncated": True})
        self.assertTrue(state.details["a"]["process_output_truncated"])
        self.assertLessEqual(len(state.details["a"]["process_output"]), 24000)
        for width in (80, 120):
            text = render_view("run", state, width)
            self.assertIn("previous ", text)
            self.assertIn("Earlier logs truncated", text)
            self.assertIn("Backend logs truncated", text)
            self.assertIn("last-line", text)
            self.assertNotIn("dropped-prefix", text)
            self.assertIn("PID 100 · cancelled", text)
            self.assertIn("PID 101 · failed · Exit code 3", text)
            self.assertIn("PID 102 · No final result recorded", text)
            self.assertIn("02 run_tests · Unknown", text)
            self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
        state.expanded.add("a")
        expanded = render_view("run", state)
        self.assertNotIn("lines folded", expanded)
        self.assertIn("Earlier logs truncated", expanded)
        self.assertIn("Backend logs truncated", render_view("tools", state))
        self.assertIn("COMPLETION REPORT", render_view("run", TerminalState(completion_report={"status": "failed"})))

    def test_session_groups_only_observed_counts_and_latest_run(self):
        data = {"status": "ok", "source": "session_store", "observed_at": "2026-11-27T00:00:00Z", "truncated": True,
            "session": {"session_id": "saved-id", "workspace": "工作区", "status": "completed", "revision": 3},
            "events": [{"type": "tool_started"}, {"type": "tool_finished"},
                {"type": "run_finished", "status": "success", "model_calls": 99},
                {"type": "run_finished", "status": "cancelled", "model_calls": 2, "tool_calls": 0, "error_code": "cancelled"}],
            "operations": [{"status": "unknown", "action": "apply_patch", "operation_id": "op-1"}],
            "checkpoints": [{}], "receipts": []}
        text = session_panel(data)
        self.assertIn("not lifetime totals", text)
        self.assertIn("Earlier or over-limit content not loaded", text)
        self.assertIn("Tool calls 1 · Tools finished 1", text)
        self.assertIn("Model calls 2 · Tool calls 0", text)
        self.assertIn("Repair attempts Unknown", text)
        self.assertIn("[unknown] apply_patch op-1", text)
        self.assertNotIn("99", text)
        self.assertNotIn("tokens", text.lower())
        data["events"] = []
        self.assertIn("No run summary recorded", session_panel(data))
        self.assertIn("session_store_unavailable", session_panel({"status": "unavailable", "error": {"code": "session_store_unavailable"}}))


class ToolViewInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_focus_navigation_expansion_and_escape_preserve_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.buffer.document = Document("保留中文任务草稿", 3)
            for index in range(15):
                key = f"call-{index}"
                ui.state.entries.append(Entry("tool", "read_file", key, "ok"))
                ui.state.details[key] = {"tool_result": {"text": "\n".join(str(i) for i in range(30))}}
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                with patch.object(ui.controller, "submit") as submit, patch.object(ui.controller, "request_view", return_value=True) as request:
                    self.assertTrue(ui.command("/tools"))
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    pipe.send_text("\x1b[B" * 10)
                    await wait_until(lambda: ui.tool_index == 10 and ui.body.window.vertical_scroll > 0)
                    pipe.send_text("\r")
                    await wait_until(lambda: "call-10" in ui.state.expanded and "Call ID  call-10" in ui.body.text)
                    ui.state.apply({"type": "tool_result", "call_id": "call-0", "text": "Added实时详情\n" * 100})
                    ui.app.invalidate()
                    await wait_until(lambda: "Added实时详情" in ui.body.text)
                    self.assertTrue(ui.body.buffer.document.current_line.startswith("› 11 "))
                    for width in (80, 120):
                        ui.app.output.columns = width
                        ui.app.invalidate()
                        await asyncio.sleep(.12)
                        self.assertIn(ui.body.buffer.document.cursor_position_row, ui.body.window.render_info.displayed_lines)
                        self.assertEqual(ui.draft.buffer.document, Document("保留中文任务草稿", 3))
                    pipe.send_text("\x1b")
                    await wait_until(lambda: ui.state.view == "chat")
                    self.assertTrue(ui.app.layout.has_focus(ui.draft))
                    self.assertTrue(ui.command("/run"))
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    self.assertTrue(ui.command("/session saved-id"))
                    request.assert_called_once_with("session", "saved-id")
                    self.assertTrue(ui.app.layout.has_focus(ui.body))
                    ui.state.approval = {"operation": {"operation_id": "pending"}}
                    self.assertFalse(ui.command("/tools"))
                    self.assertFalse(ui.command("/run"))
                    self.assertFalse(ui.command("/session saved-id"))
                    self.assertEqual(ui.draft.buffer.document, Document("保留中文任务草稿", 3))
                    submit.assert_not_called()
            finally:
                await finish(ui, task)
