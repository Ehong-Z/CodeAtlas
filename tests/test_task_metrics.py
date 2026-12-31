from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from app.agent.chat import ChatRunner
from app.agent.persistence import SQLiteStore
from app.agent.records import _payload
from app.agent.task_metrics import turn_metrics
from tests.fake_model import FakeModel


class TaskMetricsTests(unittest.TestCase):
    def test_runner_reports_real_provider_usage_without_detail_callback(self):
        response = {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 5, "prompt_cache_hit_tokens": 20,
                              "private": "must-not-persist"}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "workspace"
            root.mkdir()
            with SQLiteStore(Path(temporary) / "state", workspace=root) as store:
                session = store.create_session(session_id="metrics-session", run_id="metrics", workspace=str(root), policy_version="test")
                runner = ChatRunner(model=FakeModel([response]), workspace=root,
                    on_event=lambda event: store.append_event(session["session_id"], event["type"], payload=event))
                turn = runner.ask("report")
                metrics = turn_metrics(turn)
                self.assertTrue(metrics["complete"])
                self.assertEqual(metrics["input_tokens"], 100)
                self.assertEqual(metrics["cached_input_tokens"], 20)
                records = store.read_session(session["session_id"])
                event = next(event for event in records["events"] if event["type"] == "model_finished")
                self.assertEqual(event["token_usage"]["output_tokens"], 5)
                self.assertNotIn("must-not-persist", json.dumps(records))

    def test_projection_preserves_only_valid_numeric_usage_and_wait(self):
        event = {"token_usage": {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 3},
                 "approval_wait_ms": 14.5, "secret": "discard"}
        projected = _payload(event)
        self.assertEqual(projected["approval_wait_ms"], 14.5)
        self.assertEqual(projected["token_usage"], event["token_usage"])
        invalid = deepcopy(event)
        invalid["token_usage"]["cached_input_tokens"] = 20
        self.assertNotIn("token_usage", _payload(invalid))

    def test_stream_final_usage_is_counted_once(self):
        class StreamingModel:
            def stream(self, messages, tools=None):
                yield {"type": "delta", "text": "done"}
                yield {"type": "done", "finish_reason": "stop",
                       "usage": {"prompt_tokens": 23, "completion_tokens": 4}}

        with tempfile.TemporaryDirectory() as temporary:
            turn = ChatRunner(model=StreamingModel(), workspace=Path(temporary)).ask("report")
        self.assertEqual(turn.model_calls, 1)
        self.assertEqual(turn_metrics(turn)["input_tokens"], 23)
        self.assertTrue(turn_metrics(turn)["complete"])


if __name__ == "__main__":
    unittest.main()
