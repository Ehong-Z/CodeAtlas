import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from app.cli.codeatlas import main
from app.agent.persistence import SQLiteStore, PersistenceConflict, PersistenceError
from tests.fake_model import FakeModel
from app.agent.conversation import ChatConversation
from app.agent.skills import SkillStore


def response(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}


class ConversationPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.py").write_text("print('hello')\n", encoding="utf-8")
        self.state = self.root / "state"
        skills = patch("app.tools.registry.SkillStore", side_effect=lambda workspace: SkillStore(workspace, home=self.root / "home"))
        skills.start()
        self.addCleanup(skills.stop)

    def invoke(self, *arguments, model=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.build_chat_model", return_value=model), patch("app.cli.codeatlas.sys.stdin.isatty", return_value=False):
            code = main(["--workspace", str(self.workspace), "--state-dir", str(self.state), *arguments])
        records = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([record["sequence"] for record in records], list(range(len(records))))
        self.assertEqual(sum(record["terminal"] for record in records), 1)
        self.assertEqual(stderr.getvalue(), "")
        return code, records

    def create(self, prompt="第一问", answer="第一答"):
        code, events = self.invoke("--chat", "--prompt", prompt, model=FakeModel([response(answer)]))
        self.assertEqual(code, 0)
        return events[-1]["session_id"]

    def test_resume_restores_history_and_same_session_without_replaying(self):
        session_id = self.create()
        model = FakeModel([response("第二答")])
        code, events = self.invoke("--resume", session_id, "--prompt", "第二问", model=model)
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["session_id"], session_id)
        self.assertEqual(events[-1]["turns"], 2)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual([message["content"] for message in model.requests[0][1:]], ["第一问", "第一答", "第二问"])
        code, inspection = self.invoke("--inspect", session_id)
        self.assertEqual(code, 0)
        self.assertEqual(inspection[-1]["session"]["conversation"]["turns"], 2)
        self.assertTrue(inspection[-1]["checkpoints"])
        self.assertTrue(any(event["type"] == "model_started" for event in inspection[-1]["events"]))

    def test_changed_workspace_blocks_resume_before_model_call(self):
        session_id = self.create()
        (self.workspace / "main.py").write_text("print('changed')\n", encoding="utf-8")
        model = FakeModel([response("不应调用")])
        code, events = self.invoke("--resume", session_id, "--prompt", "继续", model=model)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["outcome"], "conflict")
        self.assertEqual(events[-1]["error"]["code"], "workspace_changed")
        self.assertEqual(model.requests, [])

    def test_credentials_are_redacted_from_database_events_and_restored_history(self):
        secret = "private-key-sentinel-6a"
        (self.workspace / ".env").write_text("private file", encoding="utf-8")
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": secret}):
            session_id = self.create(prompt=f"api_key={secret}", answer=f"Authorization: Bearer {secret}")
            model = FakeModel([response("继续")])
            code, events = self.invoke("--resume", session_id, "--prompt", "继续", model=model)
            self.assertEqual(code, 0)
            self.assertNotIn(secret, json.dumps(events))
            self.assertNotIn(secret, json.dumps(model.requests))
        for target in self.state.iterdir():
            if target.is_file():
                self.assertNotIn(secret.encode(), target.read_bytes())

    def test_sessions_are_listed_and_bound_to_workspace(self):
        session_id = self.create()
        code, events = self.invoke("--sessions")
        self.assertEqual(code, 0)
        self.assertIn(session_id, [session["session_id"] for session in events[-1]["sessions"]])
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            records = store.read_session(session_id)
            revision = records["session"]["revision"]
            with self.assertRaises(PersistenceConflict):
                store.save_conversation(session_id, messages=[], turns=0, checkpoint=records["checkpoints"][-1], expected_revision=revision - 1)

    def test_json_credentials_are_redacted_in_saved_and_restored_tool_history(self):
        credentials = '{"api_key": "fixture-json-secret", "Authorization": "Bearer fixture-json-bearer"}'
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            conversation = ChatConversation(store=store, workspace=self.workspace)
            messages = [*conversation.messages,
                {"role": "user", "content": credentials},
                {"role": "assistant", "content": None, "tool_calls": [{"id": "read", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "main.py"}'}}]},
                {"role": "tool", "tool_call_id": "read", "content": json.dumps({"status": "success", "content": credentials})},
                {"role": "assistant", "content": "已查看"},
            ]
            conversation.save(messages=messages, turns=1)
            session_id = conversation.session_id
        model = FakeModel([response("继续")])
        code, events = self.invoke("--resume", session_id, "--prompt", "继续", model=model)
        self.assertEqual(code, 0)
        for secret in ("fixture-json-secret", "fixture-json-bearer"):
            self.assertNotIn(secret, json.dumps(model.requests))
            self.assertNotIn(secret, json.dumps(events))
            for target in self.state.iterdir():
                if target.is_file():
                    self.assertNotIn(secret.encode(), target.read_bytes())
        saved_tool = next(message for message in model.requests[0] if message["role"] == "tool")
        self.assertEqual(json.loads(json.loads(saved_tool["content"])["content"])["api_key"], "<redacted>")

    def test_read_file_json_credentials_do_not_reach_followup_model_or_database(self):
        credentials = {"api_key": "fixture-read-secret", "Authorization": "Bearer fixture-read-bearer"}
        (self.workspace / "example.txt").write_text(json.dumps(credentials), encoding="utf-8")
        tool_response = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{"id": "read-credentials", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "example.txt"}'}}]}, "finish_reason": "tool_calls"}]}
        model = FakeModel([tool_response, response("已查看")])
        code, events = self.invoke("--chat", "--prompt", "查看示例", model=model)
        self.assertEqual(code, 0)
        self.assertEqual(len(model.requests), 2)
        restored_model = FakeModel([response("继续")])
        code, restored_events = self.invoke("--resume", events[-1]["session_id"], "--prompt", "继续", model=restored_model)
        self.assertEqual(code, 0)
        for secret in ("fixture-read-secret", "fixture-read-bearer"):
            self.assertNotIn(secret, json.dumps(model.requests))
            self.assertNotIn(secret, json.dumps(restored_model.requests))
            self.assertNotIn(secret, json.dumps([events, restored_events]))
            for target in self.state.iterdir():
                if target.is_file():
                    self.assertNotIn(secret.encode(), target.read_bytes())

    def test_sensitive_tool_identifiers_remain_distinct_and_bound_after_redaction(self):
        secrets = ("private-call-one", "private-call-two")
        with patch.dict(os.environ, dict(zip(("CODEATLAS_MODEL_API_KEY", "CODING_MODEL_API_KEY"), secrets))):
            with SQLiteStore(self.state, workspace=self.workspace) as store:
                conversation = ChatConversation(store=store, workspace=self.workspace)
                messages = [*conversation.messages, {"role": "user", "content": "查看"},
                    {"role": "assistant", "content": None, "tool_calls": [{"id": secret, "type": "function", "function": {"name": secret, "arguments": "{}"}} for secret in secrets]},
                    *[{"role": "tool", "tool_call_id": secret, "content": "denied"} for secret in secrets],
                    {"role": "assistant", "content": "已停止"},
                ]
                conversation.save(messages=messages, turns=1)
                restored = ChatConversation(store=store, workspace=self.workspace, session_id=conversation.session_id)
                calls = restored.messages[2]["tool_calls"]
                self.assertNotEqual(calls[0]["id"], calls[1]["id"])
                self.assertEqual([call["id"] for call in calls], [message["tool_call_id"] for message in restored.messages if message["role"] == "tool"])
                conversation.save(messages=restored.messages, turns=1)
                self.assertEqual(conversation.messages, restored.messages)
                for secret in secrets:
                    self.assertNotIn(secret, json.dumps(restored.messages))
            for target in self.state.iterdir():
                if target.is_file():
                    for secret in secrets:
                        self.assertNotIn(secret.encode(), target.read_bytes())

    def test_persistence_failure_stops_before_model_request(self):
        model = FakeModel([response("不应调用")])
        with patch.object(SQLiteStore, "append_event", side_effect=PersistenceError("injected")):
            code, events = self.invoke("--chat", "--prompt", "查看", model=model)
        self.assertEqual(code, 2)
        self.assertEqual(events[-1]["error"]["code"], "persistence_error")
        self.assertEqual(model.requests, [])

    def test_resume_without_prompt_only_checks_and_does_not_request_model(self):
        session_id = self.create()
        code, events = self.invoke("--resume", session_id)
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["workspace_check"], "unchanged")
        self.assertFalse(events[-1]["replayed"])


if __name__ == "__main__":
    unittest.main()
