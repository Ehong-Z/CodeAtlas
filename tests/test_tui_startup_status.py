import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.agent.persistence import SQLiteStore
from app.tui.controller import TuiController
from app.tui.state import TerminalState
from app.tui.startup_status import startup_labels


class StartupStatusTests(unittest.TestCase):
    def test_missing_configuration_and_no_running_session_do_not_gain_sample_values(self):
        labels = startup_labels(session_status="not_started")
        self.assertEqual(labels, {"model": "Not configured", "session": "Not started", "execution": "Unverified"})
        self.assertNotIn("Docker", " ".join(labels.values()))
        self.assertNotIn("示例", " ".join(labels.values()))

    def test_configured_model_is_not_reported_connected_without_a_response(self):
        labels = startup_labels(model_name="actual-model", model_configured=True)
        self.assertEqual(labels["model"], "actual-model · Unverified")
        self.assertEqual(startup_labels(model_name="actual-model", model_configured=True, model_status="success")["model"], "actual-model · Responded")
        self.assertEqual(startup_labels(model_name="actual-model", model_configured=True, model_status="error")["model"], "actual-model · Request failed")

    def test_execution_name_and_success_require_an_observed_check(self):
        identity = {"name": "docker-linux-v1"}
        self.assertEqual(startup_labels(backend={"identity": identity, "checked": False, "status": "unchecked"})["execution"], "Unverified")
        self.assertEqual(startup_labels(backend={"identity": identity, "checked": True, "status": "ready", "execution_enabled": True})["execution"], "Docker · Available")
        self.assertEqual(startup_labels(backend={"identity": identity, "checked": True, "status": "ready"})["execution"], "Docker · Unknown")
        self.assertEqual(startup_labels(backend={"identity": identity, "checked": True, "status": "unavailable", "error": {"code": "docker_not_installed"}})["execution"], "Docker · Unavailable · Not installed")
        self.assertEqual(startup_labels(backend={"identity": {"name": "unavailable"}, "checked": False})["execution"], "Unavailable · Not configured")

    def test_events_update_actual_observations_and_new_session_keeps_backend_result(self):
        state = TerminalState()
        state.apply({"type": "model_finished", "status": "success"})
        self.assertEqual(state.model_status, "success")
        state.apply({"type": "model_finished", "status": "error"})
        self.assertEqual(state.model_status, "error")
        backend = {"identity": {"name": "observed-backend"}, "checked": True, "status": "ready", "execution_enabled": True}
        state.apply({"type": "view_loaded", "key": "status:check", "data": backend})
        state.apply({"type": "conversation", "session_id": "saved-session", "messages": [], "session_status": "saved"})
        self.assertEqual(state.backend_status, backend)
        self.assertEqual(state.session_status, "saved")
        state.apply({"type": "worker_error", "error_code": "persistence_error"})
        self.assertEqual(state.session_status, "save_failed")
        state.apply({"type": "worker_error", "error_code": "initialization_failed"})
        self.assertEqual(state.session_status, "error")
        state.apply({"type": "model_started"})
        state.apply({"type": "worker_error", "error_code": "persistence_error"})
        self.assertEqual(state.model_status, "unknown")

    def test_welcome_displays_live_observations_instead_of_constructor_defaults(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from app.tui.application import TerminalUI
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
            ui = TerminalUI(Path(directory), CodeAtlasConfig(), UnavailableBackend(), input=pipe, output=DummyOutput())
            ui.state.apply({"type": "conversation", "session_status": "memory", "messages": [],
                "backend_status": {"identity": {"name": "unavailable"}, "checked": False}})
            text = ui._welcome(120, 40)
            self.assertIn("Model  Not configured", text)
            self.assertIn("Session  Memory only", text)
            self.assertIn("Execution  Unavailable · Not configured", text)
            self.assertNotIn("示例", text)
            self.assertNotIn("Docker", text)

    def wait_for_conversation(self, controller):
        events = []
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            events.extend(controller.drain())
            if any(event["type"] == "conversation" for event in events):
                return next(event for event in events if event["type"] == "conversation")
            time.sleep(.01)
        self.fail("conversation did not initialize")

    def test_worker_observes_memory_session_without_model_or_backend_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            model_factory = Mock()
            backend = Mock()
            backend.identity.return_value = {"name": "configured-backend"}
            controller = TuiController(Path(directory), CodeAtlasConfig(), backend, model_factory=model_factory)
            controller.start()
            try:
                event = self.wait_for_conversation(controller)
                self.assertEqual(event["session_status"], "memory")
                self.assertFalse(event["backend_status"]["checked"])
                self.assertEqual(event["backend_status"]["identity"]["name"], "configured-backend")
                model_factory.assert_not_called()
                backend.check.assert_not_called()
            finally:
                controller.shutdown(wait=True)

    def test_saved_status_follows_successful_real_store_initialization(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            workspace.mkdir()
            store = SQLiteStore(Path(directory) / "state", workspace=workspace)
            controller = TuiController(workspace, CodeAtlasConfig(), UnavailableBackend(), store=store)
            controller.start()
            try:
                event = self.wait_for_conversation(controller)
                self.assertEqual(event["session_status"], "saved")
                self.assertIsNotNone(event["session_id"])
                self.assertIsNotNone(store.read_session(event["session_id"])["session"]["conversation"])
            finally:
                controller.shutdown(wait=True)
                store.close()

    def test_failed_initialization_does_not_emit_saved_status(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = TuiController(Path(directory), CodeAtlasConfig(), UnavailableBackend(), store=Mock())
            with patch("app.tui.controller.ChatConversation", side_effect=OSError("cannot open store")):
                controller.start()
                self.assertTrue(controller.stopped.wait(3))
                controller.shutdown(wait=True)
            state = TerminalState()
            for event in controller.drain():
                state.apply(event)
            self.assertEqual(state.session_status, "error")
            self.assertEqual(startup_labels(session_status=state.session_status)["session"], "Initialization failed")


if __name__ == "__main__":
    unittest.main()
