import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.diagrams import sequence_diagram
from app.tui.panels import git_panel
from app.tui.state import TerminalState
from app.tui.text import cell_width
from app.tui.views import approval_view, render_view
from tests.fake_model import FakeModel
from tests.test_coding_workflow import FixtureBackend, response
from tests.test_tui_input import wait_until
from tests.test_tui_sessions import Output, finish


class CommandPresentationTests(unittest.TestCase):
    def test_projection_uses_recorded_deltas_strict_warning_and_no_fake_usage(self):
        state = TerminalState(busy=True)
        state.events.extend([
            {"type": "run_started", "max_model_turns": 10, "turn_duration_ms": 0, "model_calls": 0},
            {"type": "model_finished", "turn_duration_ms": 60000, "model_calls": 8},
        ])
        text = render_view("metrics", state)
        self.assertIn("Observed rate 8.0/min", text)
        self.assertIn("15 s remaining", text)
        self.assertNotIn("Budget warning", text)
        state.events.append({"type": "model_finished", "turn_duration_ms": 90000, "model_calls": 9})
        self.assertIn("Budget warning", render_view("metrics", state))
        state.events[-1]["model_calls"] = 11
        self.assertIn("Over budget", render_view("metrics", state))
        state.busy = False
        self.assertNotIn("remaining", render_view("metrics", state))
        self.assertNotIn("tokens", text)
        state.events[-1]["model_calls"] = 2
        self.assertNotIn("Observed rate", render_view("metrics", state))

    def test_sequence_arrows_are_directed_and_narrow_layout_names_endpoints(self):
        messages = [("RUNNER", "MODEL", "Requesting文"), ("MODEL", "RUNNER", "返回中文")]
        text = sequence_diagram(messages, 100)
        self.assertIn("┬", text)
        self.assertIn("►", text)
        self.assertIn("◄", text)
        self.assertIn("│", text)
        for width in (12, 36, 76, 116):
            text = sequence_diagram(messages, width)
            self.assertTrue(all(cell_width(line) <= width for line in text.splitlines()))
        self.assertIn("RUNNER → MODEL", sequence_diagram(messages, 20))
        self.assertEqual(sequence_diagram([], 80), "No recorded calls")

    def test_architecture_and_sequence_use_actual_bounded_records(self):
        state = TerminalState(view="explain", argument="architecture")
        state.views["architecture"] = {"status": "ok", "nodes": [{"id": "app/main.py"}, {"id": "app/tools/read.py"}],
            "edges": [{"source": "app/main.py", "target": "app/tools/read.py"}], "truncated": True}
        for width in (40, 80, 120):
            text = render_view("explain", state, width)
            self.assertNotIn("┌", text)
            self.assertIn("app/tools", text)
            self.assertIn("Truncated", text)
            self.assertTrue(all(cell_width(line) <= width - 4 for line in text.splitlines()))
        state.argument = "sequence"
        state.events.extend({"type": "model_started", "tool_name": "实际调用"} for _ in range(122))
        text = render_view("explain", state)
        self.assertIn("Last 120", text)
        self.assertEqual(text.count("实际调用"), 120)
        self.assertNotIn("tool_finished", text)

    def test_conflicts_compare_base_to_each_side_and_mark_hidden_content(self):
        data = {"status": "ok", "files": [{"path": "中文.py", "stages": {
            side: {"status": "ok", "content": text} for side, text in
            (("base", "same\nold\n"), ("ours", "same\nours\n"), ("theirs", "same\ntheirs\n"))}}]}
        text = git_panel(data, "conflicts", 80)
        for fragment in ("BASE → OURS", "BASE → THEIRS", "-old", "+ours", "+theirs", "full approval"):
            self.assertIn(fragment, text)
        stages = data["files"][0]["stages"]
        stages["ours"]["content"] = "line\n" * 230
        stages.pop("theirs")
        text = git_panel(data, "conflicts", 120)
        self.assertIn("Large file: text preview only; diff", text)
        self.assertIn("not computed", text)
        self.assertIn("Next 206 lines folded", text)
        self.assertIn("Absent on this side", text)

    def test_approval_leads_with_diff_and_keeps_all_metadata(self):
        preview = {"operation": {"operation_id": "full-id", "action": "apply_patch", "workspace": "工作区", "extra": "保留字段"},
                   "diff": "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new", "custom": {"value": "保留元信息"}}
        for width in (36, 76, 116):
            text = approval_view(preview, width)
            for value in ("full-id", "保留字段", "保留元信息", "-old", "+new"):
                self.assertIn(value, text)
            self.assertLess(text.index("Unified diff"), text.index("Operation details"))
            self.assertTrue(all(cell_width(line) <= width for line in text.splitlines()))

    def test_reconciliation_links_receipt_and_checkpoint_by_real_event(self):
        state = TerminalState(view="reconciliation", argument="ops")
        state.views["reconciliation:ops"] = {"status": "ok", "operations": [{"operation_id": "op", "status": "unknown"}],
            "events": [{"event_id": "ev", "operation_id": "op"}], "checkpoints": [{"event_id": "ev", "snapshot_sha256": "actual-snapshot"}],
            "receipts": [{"operation_id": "op", "status": "unknown"}]}
        state.views["reconciliation-result:ops"] = {"operation_id": "op", "status": "unknown", "current_snapshot_sha256": "new-snapshot", "replayed": False, "requires_reconciliation": True}
        text = render_view("reconciliation", state)
        self.assertIn("actual-snapshot", text)
        self.assertIn("new-snapshot", text)
        self.assertIn("Not replayed", text)
        self.assertIn("Outcome remains unknown", text)


class CommandInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_denial_can_return_and_confirm_without_touching_task_draft(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            ui.draft.buffer.document = Document("保留任务", 2)
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                ui.controller._emit({"type": "approval", "preview": {"operation": {"operation_id": "full-id", "action": "apply_patch"}}})
                await wait_until(lambda: ui.app.layout.has_focus(ui.approval))
                with patch.object(ui.controller, "deny_approval", return_value=True) as deny:
                    self.assertTrue(ui.command("/deny"))
                    pipe.send_text("请只改测试")
                    await wait_until(lambda: ui.denial.text == "请只改测试")
                    pipe.send_bytes(b"\x1b")
                    await wait_until(lambda: not ui.denying)
                    deny.assert_not_called()
                    self.assertTrue(ui.app.layout.has_focus(ui.approval))
                    ui.command("/deny")
                    ui.denial.text = "x" * 2001
                    with patch.object(ui.controller, "deny_approval", wraps=ui.controller.__class__.deny_approval.__get__(ui.controller)):
                        self.assertFalse(ui.controller.deny_approval(ui.denial.text))
                    ui.denial.text = "请只改测试"
                    pipe.send_text("\r")
                    await wait_until(lambda: deny.called)
                    deny.assert_called_once_with("请只改测试")
                    self.assertIn("Denial submitted", ui.state.notice)
                self.assertEqual(ui.draft.buffer.document, Document("保留任务", 2))
                with patch.object(ui.controller, "apply_conflict_draft", return_value=False):
                    self.assertFalse(ui.command("/resolve ours a.py"))
                    self.assertEqual(ui.state.view, "approval")
            finally:
                await finish(ui, task)

    async def test_loader_timer_only_runs_while_animated_work_is_active(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=Output())
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                self.assertIsNone(ui.app.refresh_interval)
                self.assertIsNone(ui._activity_task)
                ui.draft.buffer.document = Document("草稿", 1)
                ui.controller.active.set()
                ui.app.invalidate()
                await wait_until(lambda: ui._activity_task is not None)
                timer = ui._activity_task
                await asyncio.sleep(.17)
                self.assertEqual(ui.draft.buffer.document, Document("草稿", 1))
                ui.command("/motion")
                ui.app.invalidate()
                await wait_until(lambda: ui._activity_task is None)
                self.assertTrue(timer.cancelled() or timer.done())
                self.assertIn("· Running", str(ui._header()))
                ui.command("/motion")
                ui.app.invalidate()
                await wait_until(lambda: ui._activity_task is not None)
                ui.state.approval = {"operation": {"operation_id": "op"}}
                ui.app.invalidate()
                await wait_until(lambda: ui._activity_task is None)
                self.assertIn("Awaiting approval", str(ui._header()))
                ui.state.approval = None
                ui.controller.active.clear()
                ui.app.invalidate()
                await asyncio.sleep(.1)
                self.assertIsNone(ui._activity_task)
            finally:
                await finish(ui, task)

    async def test_real_denial_preserves_file_and_passes_reason_to_model(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            root = Path(directory)
            target = root / "module.py"
            target.write_bytes(b"value = 1\n")
            backend = FixtureBackend([])
            model = FakeModel([response("propose_patch", {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(target.read_bytes()).hexdigest(), "content": "value = 2\n"}]}, "patch"), response()])
            ui = TerminalUI(root, CodeAtlasConfig(), backend, input=pipe, output=Output(), model_factory=lambda: model)
            ui.controller.start()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: ui.app.is_running)
                pipe.send_text("Modified代码\r")
                await wait_until(lambda: ui.state.approval is not None)
                ui.command("/deny")
                pipe.send_text("只检查，不Modified\r")
                await wait_until(lambda: ui.state.turns == 1)
                self.assertEqual(target.read_bytes(), b"value = 1\n")
                self.assertEqual(backend.calls, 0)
                result = next(message for message in ui.controller._runner.messages if message["role"] == "tool")
                self.assertEqual(json.loads(result["content"])["rejection_reason"], "只检查，不Modified")
                self.assertIsNone(ui.state.approval)
                self.assertFalse(ui.controller.deny_approval("重复提交"))
                self.assertTrue(any(event.get("decision") == "denied" for event in ui.state.events))
            finally:
                await finish(ui, task)
