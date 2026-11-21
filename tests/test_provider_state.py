import copy
import json
from pathlib import Path
import tempfile
import unittest

from app.harness.persistence import SQLiteStore
from app.runtime import messages as protocol
from app.runtime.chat import ChatRunner
from app.runtime.conversation import ChatConversation, ConversationError, safe_messages
from app.runtime.redaction import redaction_secrets


STATE = {"protocol": "openai_responses", "data": {"output": [{"type": "reasoning", "id": "rs_fixture", "summary": [], "encrypted_content": "opaque-signed-state"}]}}


class ProviderStateTests(unittest.TestCase):
    def validator(self):
        self.assertTrue(callable(getattr(protocol, "checked_provider_state", None)))
        return protocol.checked_provider_state

    def test_assistant_normalization_preserves_independent_provider_state(self):
        message = {"role": "assistant", "content": "answer", "provider_state": copy.deepcopy(STATE)}
        checked = protocol.checked_messages([{"role": "user", "content": "question"}, message])
        self.assertEqual(checked[-1].get("provider_state"), STATE)
        message["provider_state"]["data"]["output"].clear()
        self.assertEqual(checked[-1]["provider_state"], STATE)

    def test_only_known_protocols_and_bounded_strict_json_are_accepted(self):
        validate = self.validator()
        for name in ("openai_responses", "openai_chat", "anthropic_messages", "gemini"):
            self.assertEqual(validate({"protocol": name, "data": [None, True, 2, 1.5]})["protocol"], name)
        cycle = []
        cycle.append(cycle)
        deep = None
        for _ in range(70):
            deep = [deep]
        for value in (None, {}, {"protocol": "unknown", "data": {}}, {**STATE, "extra": 1},
                      {"protocol": "openai_responses", "data": {1: "not-json-key"}},
                      {"protocol": "openai_responses", "data": float("nan")},
                      {"protocol": "openai_responses", "data": (1, 2)},
                      {"protocol": "openai_responses", "data": cycle},
                      {"protocol": "openai_responses", "data": deep},
                      {"protocol": "openai_responses", "data": "中" * 90000}):
            with self.subTest(kind=type(value).__name__), self.assertRaises(protocol.ProtocolError):
                validate(value)

    def test_exact_utf8_byte_limit_is_inclusive(self):
        validate = self.validator()
        state = {"protocol": "openai_responses", "data": ""}
        overhead = len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode())
        state["data"] = "x" * (256 * 1024 - overhead)
        self.assertEqual(validate(state), state)
        state["data"] += "x"
        with self.assertRaises(protocol.ProtocolError):
            validate(state)

    def test_stream_state_survives_history_without_visible_events(self):
        class Model:
            def stream(self, messages, tools=None):
                yield {"type": "delta", "text": "answer"}
                yield {"type": "done", "finish_reason": "stop", "provider_state": STATE}
        observed, details = [], []
        runner = ChatRunner(model=Model(), workspace=".", on_event=observed.append, on_detail=details.append)
        result = runner.ask("question")
        self.assertEqual(result.answer, "answer")
        self.assertEqual(runner.messages[-1].get("provider_state"), STATE)
        self.assertNotIn("opaque-signed-state", json.dumps([observed, details, result.events]))
        restored = ChatRunner(model=Model(), workspace=".")
        restored.restore_history(runner.messages)
        self.assertEqual(restored.messages[-1]["provider_state"], STATE)

    def test_invalid_stream_state_stops_and_closes_model(self):
        closed = []
        class Model:
            def stream(self, messages, tools=None):
                try:
                    yield {"type": "delta", "text": "answer"}
                    yield {"type": "done", "finish_reason": "stop", "provider_state": {"protocol": "wrong", "data": {}}}
                finally:
                    closed.append(True)
        result = ChatRunner(model=Model(), workspace=".").ask("question")
        self.assertEqual(result.error_code, "protocol_error")
        self.assertEqual(closed, [True])

    def test_sqlite_save_and_reopen_restore_state_without_event_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / "module.py").write_text("value = 1\n", encoding="utf-8")
            with SQLiteStore(root / "state", workspace=workspace) as store:
                conversation = ChatConversation(store=store, workspace=workspace)
                conversation.save(messages=[*conversation.messages, {"role": "user", "content": "question"},
                    {"role": "assistant", "content": "answer", "provider_state": STATE}], turns=1)
                session_id = conversation.session_id
            with SQLiteStore(root / "state", workspace=workspace) as store:
                restored = ChatConversation(store=store, workspace=workspace, session_id=session_id)
                self.assertEqual(restored.messages[-1].get("provider_state"), STATE)
                self.assertNotIn("opaque-signed-state", json.dumps(store.read_session(session_id)["events"]))

    def test_saved_provider_state_masks_credentials_and_rejects_invalid_metadata(self):
        state = {"protocol": "openai_responses", "data": {"output": [], "api_key": "fixture-state-key", "note": "fixture-memory-key"}}
        history = [{"role": "user", "content": "question"}, {"role": "assistant", "content": "answer", "provider_state": state}]
        with redaction_secrets("fixture-memory-key"):
            saved = safe_messages(history)
        self.assertNotIn("fixture-state-key", json.dumps(saved))
        self.assertNotIn("fixture-memory-key", json.dumps(saved))
        self.assertIn("provider_state", saved[-1])
        history[-1]["provider_state"] = {"protocol": "wrong", "data": {}}
        with self.assertRaises(ConversationError):
            safe_messages(history)


if __name__ == "__main__":
    unittest.main()
