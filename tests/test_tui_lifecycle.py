import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.agent.persistence import PersistenceError, SQLiteStore
from app.agent.chat import ChatTurn
from app.agent.conversation import ChatConversation, ConversationError
from app.tui.controller import TuiController
from app.tui.state import TerminalState


class TuiLifecycleTests(unittest.TestCase):
    def test_task_timer_resets_on_completion_error_cancellation_and_conversation(self):
        for end in ({"type": "turn_completed", "status": "completed"},
                    {"type": "turn_completed", "status": "cancelled"},
                    {"type": "worker_error", "error_code": "runtime_error"},
                    {"type": "operation_completed", "status": "cancelled"},
                    {"type": "conversation", "messages": []}):
            with self.subTest(end=end):
                state = TerminalState(notice="上一轮的通知")
                with patch("app.tui.state.time.monotonic", return_value=100):
                    state.apply({"type": "turn_started", "prompt": "任务"})
                self.assertEqual(state.busy_started_at, 100)
                self.assertEqual(state.notice, "")
                state.apply(end)
                self.assertIsNone(state.busy_started_at)
                self.assertFalse(state.busy)

    def controller(self, workspace, store=None):
        return TuiController(workspace, CodeAtlasConfig(), UnavailableBackend(), store=store)

    def test_workspace_conflict_stops_worker_and_reports_error(self):
        from app.core.workspace_lock import WorkspaceBusyError
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            with patch("app.tui.controller.workspace_write_scope", side_effect=WorkspaceBusyError("busy")):
                controller.start()
                self.assertTrue(controller.stopped.wait(1))
            controller.shutdown(wait=True)
            self.assertTrue(any(event.get("error_code") == "workspace_busy" for event in controller.drain()))

    def test_initialization_failure_rejects_commands_without_locking_active(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            with patch.object(controller, "_initialize", side_effect=OSError("initialization failed")):
                controller.start()
                self.assertTrue(controller.stopped.wait(3))
                controller._thread.join(timeout=1)
            self.assertFalse(controller._thread.is_alive())
            self.assertFalse(controller.submit("hello"))
            self.assertFalse(controller.new_session())
            self.assertFalse(controller.request_view("files"))
            self.assertFalse(controller.resume("other"))
            self.assertFalse(controller.reconcile("other", "operation"))
            self.assertFalse(controller.apply_conflict_draft("file.py", "ours"))
            self.assertFalse(controller.active.is_set())
            controller.cancel()
            controller.shutdown(wait=True)
            self.assertFalse(controller.active.is_set())
            self.assertTrue(any(event.get("error_code") == "initialization_failed" for event in controller.drain()))

    def test_read_errors_do_not_erase_unresolved_operation(self):
        for status in ("unknown", "conflict"):
            with self.subTest(status=status):
                state = TerminalState()
                state.apply({"type": "turn_completed", "status": status, "operation_session_id": "operation-session"})
                state.apply({"type": "worker_error", "status": "error", "error_code": "session_not_found"})
                self.assertEqual(state.final_payload()["status"], status)
                self.assertEqual(state.final_payload()["operation_session_id"], "operation-session")

    def test_resume_cannot_bypass_unresolved_execution_by_changing_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            controller._conversation = SimpleNamespace(session_id="current")
            controller._blocked = True
            controller._last_status = "unknown"
            self.assertFalse(controller.resume("other"))
            self.assertFalse(controller.resume("current"))
            controller._last_status = "conflict"
            self.assertFalse(controller.resume("other"))
            self.assertTrue(controller.resume("current"))

    def test_historical_storage_time_is_preserved_in_replayed_event(self):
        state = TerminalState()
        state.apply({"type": "run_finished", "created_at": 0.0, "status": "failed"})
        self.assertEqual(state.events[-1]["timestamp"], "1970-01-01T00:00:00.000Z")
        self.assertEqual(state.last_run["timestamp"], "1970-01-01T00:00:00.000Z")

    def test_standalone_draft_outcome_is_saved_and_emitted_even_on_save_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            conversation = SimpleNamespace(messages=[{"role": "system", "content": "system"}], turns=2, link_operation_session=Mock(), restore_execution_evidence=Mock(), save=Mock(side_effect=PersistenceError("disk")))
            controller._conversation = conversation
            gate = SimpleNamespace(approvals=SimpleNamespace(session_id="operation-session"), policy=SimpleNamespace(context=SimpleNamespace(run_id="run-1")), close=Mock())
            registry = Mock()
            registry.execute.return_value = {"status": "unknown"}
            with patch.object(controller.inspection, "conflict_draft", return_value={"status": "draft", "patch": {}}), patch.object(controller, "_gate", return_value=gate), patch("app.tui.controller.ChatToolRegistry", return_value=registry):
                with self.assertRaises(PersistenceError):
                    controller._draft("file.py", "ours")
            conversation.save.assert_called_once_with(messages=conversation.messages, turns=2, status="unknown")
            outcome = [event for event in controller.drain() if event["type"] == "operation_completed"][-1]
            self.assertEqual(outcome["status"], "unknown")
            self.assertEqual(outcome["operation_session_id"], "operation-session")
            gate.close.assert_called_once()

    def test_final_save_failure_keeps_actual_unknown_outcome_and_session(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            conversation = SimpleNamespace(session_id="chat", turns=3, link_operation_session=Mock(), restore_execution_evidence=Mock(), save=Mock(side_effect=[None, PersistenceError("disk failed")]))
            runner = SimpleNamespace(messages=[{"role": "system", "content": "system"}], ask=Mock(return_value=ChatTurn("unknown", error_code="cleanup_unconfirmed")))
            gate = SimpleNamespace(approvals=SimpleNamespace(session_id="operation-session"), policy=SimpleNamespace(context=SimpleNamespace(run_id="run-1")), close=Mock())
            controller._conversation = conversation
            with patch.object(controller, "_runner_for_turn", return_value=runner), patch.object(controller, "_gate", return_value=gate), patch("app.tui.controller.ChatToolRegistry"):
                with self.assertRaises(PersistenceError):
                    controller._ask("run")
            completed = [event for event in controller.drain() if event["type"] == "turn_completed"]
            self.assertEqual(completed[-1]["status"], "unknown")
            self.assertEqual(completed[-1]["operation_session_id"], "operation-session")
            self.assertEqual(completed[-1]["turns"], 4)
            gate.close.assert_called_once()

    def test_history_budget_error_allows_a_new_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            controller._blocked = True
            controller._block_reason = "history_budget_exhausted"
            self.assertFalse(controller.submit("cannot fit"))
            self.assertTrue(controller.new_session())

    def test_worker_classifies_history_budget_and_remains_usable_for_new(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.controller(Path(directory))
            with patch.object(controller, "_ask", side_effect=ConversationError("history_budget_exhausted", "full")):
                controller.start()
                try:
                    self.assertTrue(controller.submit("next"))
                    deadline = time.monotonic() + 3
                    while controller.active.is_set() and time.monotonic() < deadline:
                        time.sleep(.005)
                    self.assertTrue(controller._blocked)
                    self.assertEqual(controller._block_reason, "history_budget_exhausted")
                    self.assertTrue(controller.new_session())
                finally:
                    controller.shutdown(wait=True)


class FailedWorkerInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_exit_still_closes_terminal_after_initialization_failure(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from app.tui.application import TerminalUI
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            with patch.object(ui.controller, "_initialize", side_effect=OSError("initialization failed")):
                ui.controller.start()
                deadline = time.monotonic() + 3
                while not ui.controller.stopped.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(.01)
                self.assertTrue(ui.controller.stopped.is_set())
            task = asyncio.create_task(ui.app.run_async())
            try:
                deadline = time.monotonic() + 3
                while not ui.app.is_running and time.monotonic() < deadline:
                    await asyncio.sleep(.01)
                self.assertTrue(ui.app.is_running)
                self.assertFalse(ui.controller.submit("hello"))
                pipe.send_text("/exit\r")
                await asyncio.wait_for(task, 5)
                self.assertFalse(ui.controller.active.is_set())
                self.assertTrue(ui.state.closing)
                self.assertEqual(ui.state.final_payload()["error"]["code"], "initialization_failed")
            finally:
                ui.controller.shutdown(wait=True)
                if not task.done():
                    ui.app.exit()
                    await task


class BoundedHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        parent = Path(self.directory.name)
        self.workspace = parent / "workspace"
        self.workspace.mkdir()
        self.store = SQLiteStore(parent / "state", workspace=self.workspace)
        self.addCleanup(self.store.close)
        self.conversation = ChatConversation(store=self.store, workspace=self.workspace)

    def test_browsing_reads_only_bounded_latest_records_and_metadata(self):
        session_id = self.conversation.session_id
        for index in range(7):
            self.store.append_event(session_id, "run_finished", payload={"telemetry_version": 1, "turn_id": f"turn-{index}", "status": "failed", "count": index})
        with patch.object(self.store, "read_session", side_effect=AssertionError("unbounded read")):
            page = self.store.read_session_page(session_id, max_events=2, max_records=1)
            events = self.store.read_events(session_id, limit=2, event_type="run_finished")
            sessions = self.store.list_sessions_page(limit=1)
        self.assertEqual([event["count"] for event in page["events"]], [5, 6])
        self.assertTrue(page["truncated"])
        self.assertEqual([event["count"] for event in events["events"]], [5, 6])
        self.assertTrue(events["truncated"])
        self.assertNotIn("conversation", sessions["sessions"][0])

    def test_resume_restores_status_and_last_run_without_replaying_result(self):
        self.conversation.append_event({"type": "run_finished", "status": "failed", "telemetry_version": 1, "turn_id": "turn-last", "model_calls": 2})
        self.conversation.save(messages=self.conversation.messages, turns=1, status="failed")
        controller = TuiController(self.workspace, CodeAtlasConfig(), UnavailableBackend(), store=self.store)
        controller._initialize(self.conversation.session_id)
        state = TerminalState()
        for event in controller.drain():
            state.apply(event)
        self.assertEqual(state.status, "failed")
        self.assertEqual(state.turns, 1)
        self.assertEqual(state.final_payload()["last_run"]["turn_id"], "turn-last")

    def test_oversized_checkpoint_is_omitted_in_sql_but_recovery_stays_complete(self):
        session_id = self.conversation.session_id
        checkpoint = self.store.read_session(session_id)["checkpoints"][-1]
        checkpoint["files"] = [{"path": f"item-{index}.py", "sha256": "a" * 64, "size_bytes": 1, "mode": 420} for index in range(300)]
        self.store.append_event(session_id, "checkpoint_created", payload={}, checkpoint=checkpoint)
        page = self.store.read_session_page(session_id, max_events=1, max_records=1)
        self.assertTrue(page["checkpoints"][0]["data_truncated"])
        self.assertNotIn("files", page["checkpoints"][0])
        self.assertEqual(len(self.store.read_session(session_id)["checkpoints"][-1]["files"]), 300)

    def test_activity_uses_utc_storage_time_for_legacy_events_and_is_bounded(self):
        self.conversation.append_event({"type": "run_finished", "status": "failed"})
        created = self.store.read_session(self.conversation.session_id)["events"][-1]["created_at"]
        controller = TuiController(self.workspace, CodeAtlasConfig(), UnavailableBackend(), store=self.store)
        with patch.object(self.store, "read_session", side_effect=AssertionError("unbounded read")), patch.object(self.store, "list_sessions", side_effect=AssertionError("unbounded list")):
            activity = controller._activity()
        self.assertEqual(len(activity["events"]), 1)
        timestamp = datetime.fromisoformat(activity["events"][0]["timestamp"].replace("Z", "+00:00"))
        self.assertAlmostEqual(timestamp.timestamp(), created, places=2)
        self.assertEqual(timestamp.utcoffset().total_seconds(), 0)
        controller.cancel()
        self.assertEqual(controller._activity()["status"], "cancelled")


class TerminalMemoryBoundsTests(unittest.TestCase):
    def test_old_transcript_is_trimmed_by_count_with_a_visible_marker(self):
        from app.tui.views import transcript
        state = TerminalState()
        for index in range(700):
            state.apply({"type": "tool_started", "call_id": f"call-{index}", "tool_name": "read_file"})
        self.assertLessEqual(len(state.entries), 600)
        self.assertEqual(state.entries[-1].key, "call-699")
        self.assertTrue(state.transcript_truncated)
        self.assertIn("truncated", transcript(state).splitlines()[0])
        self.assertIn("truncated", state.notice)

    def test_oversized_stream_keeps_recent_text_under_total_display_budget(self):
        state = TerminalState()
        state.apply({"type": "turn_started", "prompt": "old prompt"})
        for _ in range(6):
            state.apply({"type": "model_delta", "text": "x" * 220000 + "recent tail"})
        self.assertLessEqual(sum(len(entry.text) for entry in state.entries), 1024 * 1024)
        self.assertTrue(state.entries[-1].text.endswith("recent tail"))
        state.apply({"type": "model_delta", "text": " continues"})
        self.assertTrue(state.entries[-1].text.endswith("recent tail continues"))
        self.assertLessEqual(sum(len(entry.text) for entry in state.entries), 1024 * 1024)
        state.apply({"type": "conversation", "messages": [], "turns": 0})
        self.assertFalse(state.transcript_truncated)

    def test_inspection_lru_keeps_configuration_and_completion_evidence(self):
        state = TerminalState()
        configuration = {"model_name": "local", "model_configured": True, "persistence": True, "budgets": {"max_tool_calls": 8}}
        state.views.update(configuration)
        state.completion_report = {"is_complete": False, "unverified": ["tests_not_executed"]}
        state.last_run = {"status": "unknown"}
        state.approval = {"operation": {"operation_id": "pending"}}
        for index in range(32):
            state.apply({"type": "view_loaded", "key": f"file:{index}", "data": {"path": str(index)}})
        self.assertEqual(state.views.get("file:0"), {"path": "0"})
        state.apply({"type": "view_loaded", "key": "file:32", "data": {"path": "32"}})
        self.assertIn("file:0", state.views)
        self.assertNotIn("file:1", state.views)
        self.assertLessEqual(len(state.views), 36)
        self.assertEqual({key: state.views[key] for key in configuration}, configuration)
        self.assertEqual(state.completion_report["unverified"], ["tests_not_executed"])
        self.assertEqual(state.last_run["status"], "unknown")
        self.assertEqual(state.approval["operation"]["operation_id"], "pending")
        self.assertIn("cached", state.notice)


if __name__ == "__main__":
    unittest.main()
