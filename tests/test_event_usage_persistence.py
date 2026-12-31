import json
from pathlib import Path
import tempfile
import unittest

from app.agent.persistence import PersistenceError, SQLiteStore
from app.agent.records import _payload
from app.agent.usage import normalize_usage


class EventUsagePersistenceTests(unittest.TestCase):
    def observation(self):
        return dict(request_id="request-1", task_id="task-1", agent="review", model="fixture",
                    protocol="openai_chat", timestamp="2026-12-30T00:00:00+00:00",
                    status="completed", duration_ms=12,
                    **normalize_usage({"prompt_tokens": 10, "completion_tokens": 2}, "openai_chat"))

    def test_usage_wait_and_observation_survive_reopen_without_bodies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            root.mkdir()
            state = Path(directory) / "state"
            observation = self.observation()
            observation["response_body"] = "private-body-sentinel"
            with SQLiteStore(state, workspace=root) as store:
                store.create_session(session_id="session", run_id="run", workspace=str(root), policy_version="test")
                store.append_event("session", "model_finished", payload={
                    "token_usage": dict(input_tokens=10, output_tokens=2, cached_input_tokens=0),
                    "usage_observation": observation, "prompt": "private-body-sentinel"})
                store.append_event("session", "task_approval_requested", payload={"decision": "pending"})
                store.append_event("session", "task_approval_decided", payload={
                    "decision": "approved", "approval_wait_ms": 14.5})
            with SQLiteStore(state, workspace=root) as store:
                saved = store.read_session("session")
            model_event = next(event for event in saved["events"] if event["type"] == "model_finished")
            self.assertEqual(model_event["token_usage"]["input_tokens"], 10)
            self.assertEqual(model_event["usage_observation"]["request_id"], "request-1")
            decision = next(event for event in saved["events"] if event["type"] == "task_approval_decided")
            self.assertEqual(decision["approval_wait_ms"], 14.5)
            self.assertNotIn("private-body-sentinel", json.dumps(saved))
            for path in state.iterdir():
                if path.is_file():
                    self.assertNotIn(b"private-body-sentinel", path.read_bytes())

    def test_invalid_numeric_usage_is_dropped_and_zero_remains_known(self):
        for counts in ((True, 0, 0), (-1, 0, 0), (1, 0, 2), (1, 2**63, 0)):
            with self.subTest(counts=counts):
                usage = dict(zip(("input_tokens", "output_tokens", "cached_input_tokens"), counts))
                self.assertNotIn("token_usage", _payload({"token_usage": usage}))
        zero = dict(input_tokens=0, output_tokens=0, cached_input_tokens=0)
        self.assertEqual(_payload({"token_usage": zero})["token_usage"], zero)
        self.assertNotIn("token_usage", _payload({}))

    def test_invalid_wait_and_observation_are_not_persistable_fields(self):
        for wait in (True, -1, 2**63, "1"):
            with self.subTest(wait=wait):
                self.assertNotIn("approval_wait_ms", _payload({"approval_wait_ms": wait}))
        observation = self.observation()
        observation["request_id"] = "bad\nidentity"
        self.assertNotIn("usage_observation", _payload({"usage_observation": observation}))

    def test_task_operation_link_is_bound_to_resolved_workspace_and_valid_session(self):
        with tempfile.TemporaryDirectory() as directory:
            link = dict(workspace=directory, session_id="operation-session")
            self.assertEqual(_payload({"task_operation": link})["task_operation"],
                             dict(workspace=str(Path(directory).resolve()), session_id="operation-session"))
            for invalid in (dict(link, extra=True), dict(link, session_id="../invalid"), []):
                with self.subTest(invalid=invalid), self.assertRaises(PersistenceError):
                    _payload({"task_operation": invalid})


if __name__ == "__main__":
    unittest.main()
