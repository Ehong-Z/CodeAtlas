import asyncio
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from app.agent.chat import ChatTurn
from app.agent.persistence import PersistenceError
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from app.tui.controller import TuiController
from app.tui.state import TerminalState
from app.tui.text import cell_width
from tests.test_tui_input import wait_until


def idle(controller):
    deadline = time.monotonic() + 3
    while controller.active.is_set() and time.monotonic() < deadline:
        time.sleep(.005)
    if controller.active.is_set():
        raise AssertionError("worker did not become idle")


class QueueControllerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.controller = TuiController(Path(directory.name), CodeAtlasConfig(), UnavailableBackend())

    def start_worker(self, ask=None):
        self.enterContext(patch("app.tui.controller.workspace_write_scope", return_value=nullcontext()))
        self.enterContext(patch.object(self.controller, "_initialize"))
        if ask is not None:
            self.enterContext(patch.object(self.controller, "_ask", side_effect=ask))
        self.addCleanup(self.controller.shutdown, wait=True)
        self.controller.start()

    def pending(self, *messages):
        self.assertTrue(self.controller.submit("first"))
        for message in messages:
            self.assertTrue(self.controller.submit(message))

    def test_fifo_messages_are_claimed_only_when_the_worker_starts_them(self):
        calls = []
        self.pending("第二条", "third")
        self.assertEqual(self.controller.jobs.qsize(), 1)
        self.start_worker(lambda prompt: calls.append(prompt) or True)
        idle(self.controller)
        self.assertEqual(calls, ["first", "第二条", "third"])
        self.assertEqual(self.controller.queued_messages(), [])

    def test_cleanup_and_final_save_finish_before_next_message(self):
        cleanup_started, cleanup_done = threading.Event(), threading.Event()
        save_started, save_done = threading.Event(), threading.Event()
        calls = []

        def ask(prompt, **kwargs):
            calls.append(prompt)
            return ChatTurn("incomplete", answer=prompt)

        def close():
            if calls == ["first"]:
                cleanup_started.set()
                if not cleanup_done.wait(3):
                    raise AssertionError("cleanup was not released")

        def save(**kwargs):
            if kwargs.get("status") == "incomplete" and calls == ["first"]:
                save_started.set()
                if not save_done.wait(3):
                    raise AssertionError("save was not released")

        self.controller._conversation = SimpleNamespace(session_id="chat", turns=0,
            save=Mock(side_effect=save), link_operation_session=Mock(), restore_execution_evidence=Mock())
        runner = SimpleNamespace(messages=[{"role": "system", "content": "system"}], ask=ask)
        gate = SimpleNamespace(approvals=SimpleNamespace(session_id="operation"),
            policy=SimpleNamespace(context=SimpleNamespace(run_id="run")), close=close)
        self.enterContext(patch.object(self.controller, "_runner_for_turn", return_value=runner))
        self.enterContext(patch.object(self.controller, "_gate", return_value=gate))
        self.enterContext(patch("app.tools.artifacts.ArtifactStore"))
        self.enterContext(patch("app.tui.controller.ChatToolRegistry"))
        self.pending("second")
        self.start_worker()
        self.addCleanup(cleanup_done.set)
        self.addCleanup(save_done.set)
        self.assertTrue(cleanup_started.wait(3))
        self.assertEqual(calls, ["first"])
        self.assertEqual(len(self.controller.queued_messages()), 1)
        cleanup_done.set()
        self.assertTrue(save_started.wait(3))
        self.assertEqual(calls, ["first"])
        save_done.set()
        idle(self.controller)
        self.assertEqual(calls, ["first", "second"])

    def test_unsuccessful_task_pauses_until_explicit_continue(self):
        calls = []

        def ask(prompt):
            calls.append(prompt)
            return prompt != "first"

        self.pending("second")
        inspect = self.enterContext(patch.object(self.controller, "_inspect"))
        self.start_worker(ask)
        idle(self.controller)
        self.assertEqual(calls, ["first"])
        self.assertTrue(self.controller._queue_paused)
        self.assertTrue(self.controller.request_view("files"))
        idle(self.controller)
        inspect.assert_called_once()
        self.assertEqual(calls, ["first"])
        self.assertTrue(self.controller.submit("third"))
        self.assertFalse(self.controller.new_session())
        self.assertFalse(self.controller.resume("other"))
        self.assertTrue(self.controller.continue_queue())
        idle(self.controller)
        self.assertEqual(calls, ["first", "second", "third"])

    def test_cancelled_reservation_retains_message_and_needs_explicit_continue(self):
        calls = []
        self.pending("second")
        self.controller.jobs.get_nowait()
        self.controller.active.clear()
        self.assertTrue(self.controller.continue_queue())
        self.controller.cancel()
        self.start_worker(lambda prompt: calls.append(prompt) or True)
        idle(self.controller)
        self.assertEqual(calls, [])
        self.assertEqual([item["text"] for item in self.controller.queued_messages()], ["second"])
        self.assertTrue(self.controller.continue_queue())
        idle(self.controller)
        self.assertEqual(calls, ["second"])

    def test_cancelling_running_task_pauses_even_if_it_returns_normally(self):
        started, released = threading.Event(), threading.Event()
        calls = []

        def ask(prompt):
            calls.append(prompt)
            if prompt == "first":
                started.set()
                if not released.wait(3):
                    raise AssertionError("task was not released")
            return True

        self.pending("second")
        self.start_worker(ask)
        self.addCleanup(released.set)
        self.assertTrue(started.wait(3))
        self.controller.cancel()
        released.set()
        idle(self.controller)
        self.assertEqual(calls, ["first"])
        self.assertEqual(len(self.controller.queued_messages()), 1)
        self.assertTrue(self.controller.continue_queue())
        idle(self.controller)
        self.assertEqual(calls, ["first", "second"])

    def test_deleting_reserved_message_cannot_execute_it_or_duplicate_the_next(self):
        calls = []
        self.pending("second", "third")
        self.controller.jobs.get_nowait()
        self.controller.active.clear()
        identifier = self.controller.queued_messages()[0]["id"]
        self.assertTrue(self.controller.continue_queue())
        self.assertEqual(self.controller.take_queued(identifier), "second")
        self.start_worker(lambda prompt: calls.append(prompt) or True)
        idle(self.controller)
        self.assertEqual(calls, ["third"])

    def test_save_error_pauses_and_preserves_pending_messages(self):
        self.controller._conversation = SimpleNamespace(session_id="chat", turns=0,
            save=Mock(side_effect=[None, PersistenceError("disk failed")]), link_operation_session=Mock(), restore_execution_evidence=Mock())
        runner = SimpleNamespace(messages=[{"role": "system", "content": "system"}],
            ask=Mock(return_value=ChatTurn("completed", answer="done")))
        gate = SimpleNamespace(approvals=SimpleNamespace(session_id="operation"),
            policy=SimpleNamespace(context=SimpleNamespace(run_id="run")), close=Mock())
        self.enterContext(patch.object(self.controller, "_runner_for_turn", return_value=runner))
        self.enterContext(patch.object(self.controller, "_gate", return_value=gate))
        self.enterContext(patch("app.tools.artifacts.ArtifactStore"))
        self.enterContext(patch("app.tui.controller.ChatToolRegistry"))
        self.pending("second")
        self.start_worker()
        idle(self.controller)
        self.assertEqual(runner.ask.call_count, 1)
        self.assertTrue(self.controller._blocked)
        self.assertFalse(self.controller.continue_queue())
        self.assertEqual(len(self.controller.queued_messages()), 1)
        self.assertTrue(any(event.get("error_code") == "persistence_error" for event in self.controller.drain()))

    def test_only_normal_final_outcomes_advance_queue(self):
        runner = SimpleNamespace(messages=[{"role": "system", "content": "system"}], ask=Mock())
        gate = SimpleNamespace(approvals=SimpleNamespace(session_id="operation"),
            policy=SimpleNamespace(context=SimpleNamespace(run_id="run")), close=Mock())
        self.controller._conversation = SimpleNamespace(session_id="chat", turns=0, save=Mock(), link_operation_session=Mock(), restore_execution_evidence=Mock())
        with patch.object(self.controller, "_runner_for_turn", return_value=runner), \
            patch.object(self.controller, "_gate", return_value=gate), \
            patch("app.tools.artifacts.ArtifactStore"), patch("app.tui.controller.ChatToolRegistry"):
            for status, code, expected in (("completed", None, True), ("incomplete", None, True),
                ("incomplete", "model_error", False), ("cancelled", "cancelled", False),
                ("failed", "model_error", False), ("unknown", None, False), ("conflict", None, False),
                ("budget_exhausted", None, False), ("truncated", None, False)):
                with self.subTest(status=status, code=code):
                    runner.ask.return_value = ChatTurn(status, error_code=code)
                    self.assertEqual(self.controller._ask("task"), expected)
                    self.assertEqual(self.controller._blocked, status in {"unknown", "conflict"})

    def test_limits_slash_rejection_and_stable_snapshot_ids(self):
        self.pending("中文\n第二行")
        snapshot = self.controller.queued_messages()
        identifier = snapshot[0]["id"]
        snapshot[0]["text"] = "changed"
        self.assertFalse(self.controller.submit("/approve anything"))
        for index in range(19):
            self.assertTrue(self.controller.submit(str(index)))
        self.assertFalse(self.controller.submit("overflow"))
        self.assertEqual(self.controller.take_queued(identifier), "中文\n第二行")
        self.assertIsNone(self.controller.take_queued(identifier))
        self.assertEqual(len(self.controller.queued_messages()), 19)
        for item in self.controller.queued_messages():
            self.controller.take_queued(item["id"])
        self.assertTrue(self.controller.submit("x" * 64000))
        self.assertFalse(self.controller.submit("x"))

    def test_inspection_and_blocked_states_never_queue_or_approve(self):
        self.assertTrue(self.controller.request_view("files"))
        self.assertFalse(self.controller.submit("task"))
        self.assertEqual(self.controller.queued_messages(), [])
        self.controller.active.clear()
        self.pending("approve full-id")
        self.controller._preview = {"operation": {"operation_id": "full-id"}}
        self.assertIsNone(self.controller._decision)
        self.controller.active.clear()
        self.assertFalse(self.controller.continue_queue())
        self.controller._preview = None
        self.controller._blocked = True
        self.assertFalse(self.controller.continue_queue())
        self.assertFalse(self.controller.submit("other"))

    def test_queue_snapshots_do_not_enter_history_and_restart_empty(self):
        self.pending("private pending text")
        state = TerminalState()
        for event in self.controller.drain():
            state.apply(event)
        self.assertEqual(len(state.pending_messages), 1)
        self.assertEqual(state.entries, [])
        self.assertEqual(list(state.events), [])
        self.assertIsNone(self.controller._conversation)
        replacement = TuiController(self.controller.workspace, CodeAtlasConfig(), UnavailableBackend())
        self.assertEqual(replacement.queued_messages(), [])


class QueueInputTests(unittest.IsolatedAsyncioTestCase):
    def populate(self, ui):
        ui.controller.submit("running")
        ui.controller.submit("中文\n第二行")
        ui.controller.submit("next")
        ui.controller.jobs.get_nowait()
        ui.controller.active.clear()
        ui.controller.cancel()

    async def test_take_back_preserves_draft_delete_and_return_keep_focus(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            self.populate(ui)
            ui.draft.text = "已有草稿"
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: len(ui.state.pending_messages) == 2)
                self.assertTrue(ui.command("/queue"))
                ui.app.invalidate()
                await wait_until(lambda: "中文 ↵ 第二行" in ui.body.text)
                pipe.send_text("\r")
                await wait_until(lambda: ui.state.view == "chat" and len(ui.state.pending_messages) == 1)
                self.assertEqual(ui.draft.text, "中文\n第二行\n已有草稿")
                self.assertEqual(ui.draft.buffer.cursor_position, len("中文\n第二行"))
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                ui.command("/queue")
                pipe.send_bytes(b"\x1b[3~")
                await wait_until(lambda: not ui.state.pending_messages)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.state.view == "chat")
                self.assertTrue(ui.app.layout.has_focus(ui.draft))
                self.assertEqual(ui._queue_height(), 0)
            finally:
                ui.app.exit()
                await task

    async def test_running_escape_retains_draft_queue_and_subview_priority(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            self.populate(ui)
            ui.controller.active.set()
            ui.controller.cancelled.clear()
            ui.draft.text = "保留输入"
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: len(ui.state.pending_messages) == 2)
                ui.command("/queue")
                pipe.send_bytes(b"\x1b[B")
                await wait_until(lambda: ui.row_index == 1)
                pipe.send_bytes(b"\x1b[A")
                await wait_until(lambda: ui.row_index == 0)
                pipe.send_bytes(b"\x1b")
                await wait_until(lambda: ui.state.view == "chat")
                self.assertFalse(ui.controller.cancelled.is_set())
                pipe.send_bytes(b"\x1b")
                await wait_until(ui.controller.cancelled.is_set)
                self.assertEqual(ui.draft.text, "保留输入")
                self.assertEqual(len(ui.controller.queued_messages()), 2)
                pipe.send_bytes(b"\x1b\r")
                await wait_until(lambda: "\n" in ui.draft.text)
                self.assertEqual(len(ui.controller.queued_messages()), 2)
                ui.controller.active.clear()
                ui.draft.text = ""
                pipe.send_text("/queue\r")
                await wait_until(lambda: ui.state.view == "queue" and not ui.palette_open)
                with patch.object(ui.controller, "continue_queue", return_value=True) as resume:
                    pipe.send_bytes(b"\x12")
                    await wait_until(lambda: resume.called)
                    resume.assert_called_once()
            finally:
                ui.controller.active.clear()
                ui.app.exit()
                await task

    async def test_queue_preview_resizes_without_moving_editor_cursor(self):
        class Output(DummyOutput):
            columns, rows = 120, 32

            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            output = Output()
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=output)
            self.populate(ui)
            ui.draft.text = "中文草稿"
            ui.draft.buffer.cursor_position = 2
            rendered = asyncio.Event()
            ui.app.after_render += lambda _: rendered.set()
            task = asyncio.create_task(ui.app.run_async())
            try:
                await wait_until(lambda: len(ui.state.pending_messages) == 2)
                for columns, rows in ((120, 32), (80, 24), (40, 12), (20, 8)):
                    output.columns, output.rows = columns, rows
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 3)
                    self.assertTrue(all(cell_width(line) <= ui._size()[0] for line in ui._queue_preview().splitlines()))
                    screen = ui.app.renderer.last_rendered_screen
                    self.assertEqual(screen.cursor_positions[ui.draft.window].y, rows - 3)
                    self.assertEqual(ui.draft.buffer.cursor_position, 2)
                    self.assertEqual(ui.draft.text, "中文草稿")
                output.columns, output.rows = 40, 14
                ui.state.welcome = False
                ui.state.view = "approval"
                ui.state.approval = {"operation": {"operation_id": "operation-" + "a" * 64, "action": "apply_patch"}}
                ui.app.layout.focus(ui.approval)
                rendered.clear()
                ui.app.invalidate()
                await asyncio.wait_for(rendered.wait(), 3)
                self.assertEqual(ui.draft.window.render_info.window_height, 1)
                self.assertEqual(len(ui.controller.queued_messages()), 2)
                self.assertEqual(ui.draft.text, "中文草稿")
                ui.state.approval = None
                ui.state.view = "chat"
                ui.app.layout.focus(ui.draft)
                output.rows = 12
                entries = {f"project:skill-{index}": {"name": f"project:skill-{index}", "description": "说明", "manual_only": False} for index in range(12)}
                with patch("app.tui.application.SkillStore", return_value=SimpleNamespace(entries=entries)):
                    ui.draft.text = "/skills "
                    rendered.clear()
                    ui.app.invalidate()
                    await asyncio.wait_for(rendered.wait(), 3)
                    screen = ui.app.renderer.last_rendered_screen
                    self.assertEqual(screen.cursor_positions[ui.draft.window].y, output.rows - 3)
                    self.assertEqual(ui.draft.text, "/skills ")
            finally:
                ui.app.exit()
                await task

    async def test_full_queue_preserves_rejected_draft_and_exit_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.controller.submit("running")
            for index in range(20):
                ui.controller.submit(str(index))
            ui.draft.text = "不要丢失草稿"
            ui._send()
            self.assertEqual(ui.draft.text, "不要丢失草稿")
            self.assertIn("draft preserved", ui.state.notice)
            ui.controller.active.clear()
            self.assertFalse(ui.command("/new"))
            self.assertFalse(ui.command("/resume"))
            with patch.object(ui.controller, "shutdown") as shutdown:
                self.assertFalse(ui.command("/exit"))
                shutdown.assert_not_called()
                self.assertIn("20 unsent messages", ui.state.notice)
                ui.command("/queue")
                self.assertFalse(ui.command("/exit"))
                shutdown.assert_not_called()
                self.assertTrue(ui.command("/exit"))
                shutdown.assert_called_once()

    async def test_double_control_c_warns_then_exits_with_pending_queue(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            self.populate(ui)
            with patch.object(ui.controller, "shutdown") as shutdown:
                ui._interrupt(SimpleNamespace(is_repeat=False))
                shutdown.assert_not_called()
                self.assertIn("unsent messages", ui.state.notice)
                ui._interrupt(SimpleNamespace(is_repeat=True))
                shutdown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
