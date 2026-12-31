import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from app.cli.codeatlas import main
from app.execution.backend import UnavailableBackend
from app.agent.persistence import SQLiteStore
from app.agent.persistence import PersistenceError
from tests.fake_model import FakeModel
from tests.test_coding_workflow import FixtureBackend, response
from tests.test_phase6a_cli import TerminalBuffer


class ChatControlledTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        (self.workspace / "tests").mkdir()
        (self.workspace / "tests" / "test_example.py").write_text("", encoding="utf-8")
        self.target = self.workspace / "module.py"
        self.target.write_bytes(b"value = 1\n")
        self.state = self.root / "state"

    def patch_response(self, before="value = 1\n", after="value = 2\n", identifier="patch"):
        return response("propose_patch", {"changes": [{"path": "module.py", "base_sha256": hashlib.sha256(before.encode()).hexdigest(), "content": after}]}, identifier)

    def invoke(self, responses, *, interactive=False, approve=True, backend=None, changed=None, arguments=None):
        stdout, stderr = TerminalBuffer(tty=interactive), TerminalBuffer(tty=interactive)
        stdin = TerminalBuffer(tty=interactive)
        stdin.write("修改文件\n" if interactive else "")
        stdin.seek(0)
        model = FakeModel(responses)

        def confirmation(prompt=""):
            events = [json.loads(line) for line in stdout.getvalue().splitlines()]
            preview = next(event for event in reversed(events) if event["event_type"] == "approval_preview")
            if changed is not None:
                self.target.write_text(changed, encoding="utf-8")
            return f"approve {preview['operation']['operation_id']}" if approve else "deny"

        with redirect_stdout(stdout), redirect_stderr(stderr), patch("app.cli.codeatlas.sys.stdin", stdin), patch("app.cli.codeatlas.build_chat_model", return_value=model), patch("app.cli.codeatlas.configured_backend", return_value=backend or UnavailableBackend()), patch("builtins.input", side_effect=confirmation) as approval_input:
            command = ["--workspace", str(self.workspace), "--state-dir", str(self.state)]
            command.extend(arguments if arguments is not None else ["--chat", *([] if interactive else ["--prompt", "修改文件"])])
            code = main(command)
        events = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(sum(event["terminal"] for event in events), 1)
        self.assertEqual([event["sequence"] for event in events], list(range(len(events))))
        return code, events, approval_input.call_count

    def test_non_tty_proposal_previews_without_approval_or_writes(self):
        code, events, input_calls = self.invoke([self.patch_response(), response()])
        self.assertEqual(code, 3)
        self.assertEqual(events[-1]["status"], "awaiting_approval")
        self.assertTrue(any(event["event_type"] == "approval_preview" and "+value = 2" in event["diff"] for event in events))
        self.assertEqual(input_calls, 0)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_tty_denial_stops_without_writes(self):
        code, events, input_calls = self.invoke([self.patch_response(), response()], interactive=True, approve=False)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "denied")
        self.assertEqual(input_calls, 1)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_unavailable_backend_blocks_approved_chat_patch(self):
        code, events, input_calls = self.invoke([self.patch_response(), response()], interactive=True)
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "backend_unavailable")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")

    def test_shared_unknown_blocks_approved_chat_without_backend_or_patch(self):
        from app.core.workspace_recovery import WorkspaceRecoveryRegistry
        registry = WorkspaceRecoveryRegistry(self.workspace)
        registry.record_intent("previous-operation", state_dir=self.root / "missing", session_id="previous-session", backend_identity={"action": "run_tests"})
        backend = FixtureBackend([])
        code, events, _ = self.invoke([self.patch_response()], interactive=True, backend=backend)
        self.assertNotEqual(code, 0)
        self.assertEqual(events[-1]["error"]["code"], "workspace_recovery_required")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        self.assertEqual(backend.calls, 0)

    def test_patch_and_test_need_separate_approvals_and_real_evidence(self):
        backend = FixtureBackend([0])
        code, events, input_calls = self.invoke([self.patch_response(), response("run_tests", {"paths": ["module.py", "tests"]}, "test"), response()], interactive=True, backend=backend)
        self.assertEqual(code, 0)
        self.assertEqual(input_calls, 2)
        self.assertEqual(backend.calls, 1)
        turn = next(event for event in events if event["event_type"] == "chat_turn")
        self.assertTrue(turn["completion_report"]["is_complete"])
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            chat = store.read_session(events[-1]["session_id"])
            related = [event["operation_session_id"] for event in chat["events"] if "operation_session_id" in event]
            self.assertTrue(related)
            self.assertEqual(len(store.read_session(related[0])["receipts"]), 2)

    def test_change_after_preview_preserves_external_edit(self):
        code, events, input_calls = self.invoke([self.patch_response(), response()], interactive=True, backend=FixtureBackend([]), changed="user = 'keep'\n")
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "conflict")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "user = 'keep'\n")

    def test_resumed_tests_combine_receipts_without_replaying_patch(self):
        code, first, approvals = self.invoke([self.patch_response(), response()], interactive=True, backend=FixtureBackend([]))
        self.assertEqual(code, 1)
        self.assertEqual(approvals, 1)
        session_id = first[-1]["session_id"]
        backend = FixtureBackend([0])
        code, resumed, approvals = self.invoke(
            [response("run_tests", {"paths": ["module.py", "tests"]}, "resumed-test"), response()],
            interactive=True, backend=backend, arguments=["--resume", session_id, "--prompt", "继续验证"],
        )
        self.assertEqual(code, 0)
        self.assertTrue(resumed[-1]["completion_report"]["is_complete"])
        self.assertEqual(approvals, 1)
        self.assertEqual(backend.calls, 1)
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            chat = store.read_session(session_id)
            related = [event["operation_session_id"] for event in chat["events"] if "operation_session_id" in event]
            operations = [operation for identifier in related for operation in store.read_session(identifier)["operations"]]
            self.assertEqual(sum(operation["action"] == "apply_patch" for operation in operations), 1)
        code, unrelated, _ = self.invoke(
            [response("run_tests", {"paths": ["module.py", "tests"]}, "unrelated-test"), response()],
            interactive=True, backend=FixtureBackend([0]),
        )
        self.assertEqual(code, 1)
        self.assertIn("no_successful_patch", unrelated[-1]["completion_report"]["unverified"])

    def test_crash_after_committed_patch_preserves_full_workspace_checks(self):
        from app.agent.chat import create_chat_gate
        from app.agent.conversation import ChatConversation, ConversationError
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            conversation = ChatConversation(store=store, workspace=self.workspace)
            gate = create_chat_gate(self.workspace, FixtureBackend([]), actor="test", run_id="crash", store=store)
            conversation.link_operation_session(gate.approvals.session_id)
            arguments = json.loads(self.patch_response()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"])
            operation = gate.propose_patch(arguments)["operation_id"]
            gate.preview(operation, emit=lambda preview: None)
            gate.confirm(operation)
            self.assertEqual(gate.execute(operation)["status"], "succeeded")
            gate.propose_tests({"paths": ["module.py", "tests"]})
            gate.close()
            # Simulate process loss: no final conversation.save after the receipt.
            resumed = ChatConversation(store=store, workspace=self.workspace, session_id=conversation.session_id)
            fresh = create_chat_gate(self.workspace, FixtureBackend([]), actor="test", run_id="resumed", store=store)
            resumed.restore_execution_evidence(fresh)
            self.assertEqual(len(fresh.evidence()), 1)
            self.assertEqual(fresh.evidence()[0]["result"]["status"], "succeeded")
            fresh.close()
            (self.workspace / "tests" / "test_example.py").write_text("# external edit\n", encoding="utf-8")
            with self.assertRaises(ConversationError) as raised:
                ChatConversation(store=store, workspace=self.workspace, session_id=conversation.session_id)
            self.assertEqual(raised.exception.code, "workspace_changed")

    def test_restore_rejects_tampered_evidence_and_changed_backend(self):
        _, first, _ = self.invoke([self.patch_response(), response("run_tests", {"paths": ["module.py", "tests"]}, "first-test"), response()], interactive=True, backend=FixtureBackend([0]))
        session_id = first[-1]["session_id"]
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            chat = store.read_session(session_id)
            related = next(event["operation_session_id"] for event in chat["events"] if "operation_session_id" in event)
            records = store.read_session(related)
        from app.execution.gate import ExecutionGate
        from app.policy.authorization import AuthorizationContext
        from app.agent.completion import build_completion_report
        context = AuthorizationContext(actor="test", run_id="restore", workspace=str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
        gate = ExecutionGate(context, UnavailableBackend())
        gate.restore_evidence([records])
        report = build_completion_report("验证", gate)
        self.assertFalse(report["is_complete"])
        self.assertIn("test_backend_changed_or_unavailable", report["unverified"])
        gate.close()
        for field in ("request", "result_json", "originals"):
            with self.subTest(field=field):
                from copy import deepcopy
                changed = deepcopy(records)
                item = changed["session"]["completion_evidence"][0]
                if field == "request":
                    item[field]["changes"][0]["content"] = "forged\n"
                elif field == "originals":
                    item[field]["module.py"] = "forged\n"
                else:
                    item[field] = '{"status":"succeeded"}'
                gate = ExecutionGate(context, FixtureBackend([]))
                with self.assertRaises(PersistenceError):
                    gate.restore_evidence([changed])
                self.assertEqual(gate.evidence(), [])
                gate.close()

    def test_restarting_preview_expires_old_approval_without_replaying(self):
        code, events, input_calls = self.invoke([self.patch_response(), response()])
        self.assertEqual(code, 3)
        session_id = events[-1]["session_id"]
        code, resumed, input_calls = self.invoke([response()], arguments=["--resume", session_id, "--prompt", "继续查看"])
        self.assertEqual(code, 0)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 1\n")
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            chat = store.read_session(session_id)
            related = [event["operation_session_id"] for event in chat["events"] if "operation_session_id" in event]
            self.assertEqual(store.read_session(related[0])["operations"][0]["status"], "cancelled")

    def test_lost_patch_receipt_blocks_chat_resume_without_replaying(self):
        transition = SQLiteStore.transition_operation

        def lose_receipt(store, session_id, operation, **options):
            if options.get("event_type") == "operation_finished":
                raise PersistenceError("injected receipt loss")
            return transition(store, session_id, operation, **options)

        with patch.object(SQLiteStore, "transition_operation", new=lose_receipt):
            code, events, input_calls = self.invoke([self.patch_response(), response()], interactive=True, backend=FixtureBackend([]))
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["status"], "unknown")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")
        session_id = events[-1]["session_id"]
        code, resumed, input_calls = self.invoke([self.patch_response("value = 2\n", "value = 3\n")], arguments=["--resume", session_id, "--prompt", "继续"])
        self.assertEqual(code, 1)
        self.assertEqual(resumed[-1]["status"], "unknown")
        self.assertEqual(resumed[-1]["error"]["code"], "operation_outcome_unknown")
        self.assertFalse(any(event.get("type") == "model_started" for event in resumed))
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 2\n")

    def test_resume_uses_latest_chat_checkpoint_after_legitimate_later_patch(self):
        first_backend = FixtureBackend([0])
        code, events, input_calls = self.invoke([self.patch_response(identifier="patch-one"), response("run_tests", {"paths": ["module.py", "tests"]}, "test-one"), response()], interactive=True, backend=first_backend)
        self.assertEqual(code, 0)
        session_id = events[-1]["session_id"]
        second_backend = FixtureBackend([0])
        code, events, input_calls = self.invoke([self.patch_response("value = 2\n", "value = 3\n", "patch-two"), response("run_tests", {"paths": ["module.py", "tests"]}, "test-two"), response()], interactive=True, backend=second_backend, arguments=["--resume", session_id])
        self.assertEqual(code, 0)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "value = 3\n")
        idle_backend = FixtureBackend([])
        code, events, input_calls = self.invoke([response()], backend=idle_backend, arguments=["--resume", session_id, "--prompt", "继续查看"])
        self.assertEqual(code, 0)
        self.assertEqual(first_backend.calls, 1)
        self.assertEqual(second_backend.calls, 1)
        self.assertEqual(idle_backend.calls, 0)
        self.target.write_bytes(b"value = 4\n")
        code, events, input_calls = self.invoke([response()], backend=idle_backend, arguments=["--resume", session_id, "--prompt", "继续查看"])
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["error"]["code"], "workspace_changed")
        self.assertEqual(idle_backend.calls, 0)

    def test_failed_test_repairs_once_and_requires_each_approval(self):
        backend = FixtureBackend([1, 0])
        responses = [self.patch_response(), response("run_tests", {"paths": ["module.py", "tests"]}, "first-test"), self.patch_response("value = 2\n", "value = 3\n", "repair"), response("run_tests", {"paths": ["module.py", "tests"]}, "second-test"), response()]
        code, events, input_calls = self.invoke(responses, interactive=True, backend=backend)
        self.assertEqual(code, 0)
        self.assertEqual(input_calls, 4)
        self.assertEqual(backend.calls, 2)
        self.assertEqual(events[-1]["completion_report"]["repair_attempts"], 1)
        self.assertTrue(events[-1]["completion_report"]["is_complete"])

    def test_pending_first_call_defers_other_calls_and_restores_valid_history(self):
        batch = self.patch_response()
        second = response("run_tests", {"paths": ["module.py", "tests"]}, "second")
        batch["choices"][0]["message"]["tool_calls"].extend(second["choices"][0]["message"]["tool_calls"])
        code, events, input_calls = self.invoke([batch, response()])
        self.assertEqual(code, 3)
        self.assertEqual(sum(event["event_type"] == "approval_preview" for event in events), 1)
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            chat = store.read_session(events[-1]["session_id"])
            tools = [message for message in chat["session"]["conversation"]["messages"] if message["role"] == "tool"]
            self.assertEqual(len(tools), 2)
            self.assertEqual(json.loads(tools[-1]["content"])["status"], "deferred")


if __name__ == "__main__":
    unittest.main()
