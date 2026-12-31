from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.agent.chat import ChatRunner, ChatTurn
from app.agent.chat import create_chat_gate
from app.agent.conversation import ChatConversation, ConversationError
from app.agent.persistence import SQLiteStore, PersistenceError
from app.agent.plan import PLAN_EXAMPLE
from app.agent.scheduler import TaskScheduler
from app.agent.spec import AgentSpec
from app.agent.task_commands import TaskCommands
from app.agent.tasks import RoleSpec, TaskSpec
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.models.redaction import redaction_secrets
from tests import test_task_scheduler, test_chat_controlled
from tests.fake_model import FakeModel
from tests.test_coding_workflow import FixtureBackend, response


class TaskCommandTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "main"
        self.root.mkdir()
        (self.root / "app").mkdir()
        (self.root / "app/sample.py").write_text("value = 1\n", encoding="utf-8")
        self.target = self.base / "child"
        self.target.mkdir()
        (self.target / "app").mkdir()
        self.config = CodeAtlasConfig(model_name="fixture")
        self.conversation = ChatConversation(store=None, workspace=self.root)
        self.runner = ChatRunner(model=FakeModel([]), workspace=self.root,
                                 plan_state=self.conversation.plan,
                                 on_task_change=self.conversation.save_task_batch)
        document = deepcopy(PLAN_EXAMPLE)
        document["paths"] = ["app"]
        document["budget"] = {"max_model_turns": 8, "max_tool_calls": 16,
                              "max_output_chars": 12000, "max_repair_attempts": 2}
        self.runner.plan.publish(json.dumps(document), reason="test", workspace=self.root, spec=self.runner.spec)
        self.task = TaskSpec("inspect", "parent", "Inspect sample", ("Report observed value",), (),
            RoleSpec("explore", "fixture", ("read_file",), AgentSpec(2, 2, 2000, 0)),
            ("app",), (), str(self.target), "a" * 40, 1, self.runner.plan.versions[-1]["digest"])
        self.factory = Mock(side_effect=lambda: FakeModel([response()]))
        self.approve = Mock(return_value=True)
        self.commands = TaskCommands(self.runner, self.conversation, config=self.config,
            backend=UnavailableBackend(), model_factory=self.factory, approve=self.approve)

    def create(self, tasks=None):
        return self.commands.handle("/tasks create " + json.dumps([task.export() for task in tasks or [self.task]]))

    def saved_delivery(self):
        store = SQLiteStore(self.base / "saved-state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        conversation.plan = self.runner.plan
        task = replace(self.task, role=replace(self.task.role, name="code", tools=("read_file", "propose_patch")),
                       write_paths=("app",))
        original = TaskScheduler._result(task, "running")
        state = {"contract": "codeatlas-task-batch/v1", "tasks": {task.task_id: original}}
        conversation.save_task_batch(state)
        turn = ChatTurn(status="incomplete", answer="Coding only", model_calls=2)
        self.source_payload = {"type": "task_approval_requested", "preview": {
            "operation": {"operation_id": "old-preview", "action": "accept_task_result"},
            "task": task.export(), "evidence": asdict(turn)}}
        conversation.append_event(self.source_payload)
        self.archive = Mock(return_value=True)
        self.runner.task_batch = state
        commands = TaskCommands(self.runner, conversation, config=self.config,
            backend=UnavailableBackend(), model_factory=self.factory, approve=self.approve)
        return commands, conversation, original

    @patch("app.execution.snapshot.capture_snapshot")
    @patch("app.agent.worktree.verify_worktree")
    def test_saved_delivery_preserves_source_and_rejects_replay(self, verify, snapshot):
        commands, conversation, original = self.saved_delivery()
        snapshot.return_value.fingerprint = "b" * 64
        result = commands.accept_saved_delivery("inspect", source_payload=self.source_payload,
            candidate_commit="c" * 40, snapshot_sha256="b" * 64, archive=self.archive)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["turn_status"], "incomplete")
        self.assertEqual(result["usage"]["model_calls"], 2)
        self.assertEqual(result["candidate_commit"], "c" * 40)
        audit = self.archive.call_args.args[0]
        self.assertEqual(audit["original_record"], original)
        self.assertEqual(audit["original_record"]["status"], "running")
        self.assertEqual(verify.call_count, 3)
        with self.assertRaisesRegex(ValueError, "Only interrupted"):
            commands.accept_saved_delivery("inspect", source_payload=self.source_payload,
                candidate_commit="c" * 40, snapshot_sha256="b" * 64, archive=self.archive)
        self.factory.assert_not_called()

    @patch("app.execution.snapshot.capture_snapshot")
    @patch("app.agent.worktree.verify_worktree")
    def test_saved_delivery_denial_and_changed_snapshot_preserve_state(self, verify, snapshot):
        commands, conversation, original = self.saved_delivery()
        snapshot.return_value.fingerprint = "b" * 64
        self.approve.return_value = False
        with self.assertRaisesRegex(ValueError, "not approved"):
            commands.accept_saved_delivery("inspect", source_payload=self.source_payload,
                candidate_commit="c" * 40, snapshot_sha256="b" * 64, archive=self.archive)
        self.approve.return_value = True
        snapshot.side_effect = [SimpleNamespace(fingerprint="b" * 64), SimpleNamespace(fingerprint="d" * 64)]
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            commands.accept_saved_delivery("inspect", source_payload=self.source_payload,
                candidate_commit="c" * 40, snapshot_sha256="b" * 64, archive=self.archive)
        saved = conversation.store.read_session(conversation.session_id)
        self.assertEqual(saved["session"]["task_batch"]["tasks"]["inspect"], original)
        self.archive.assert_not_called()
        with self.assertRaisesRegex(ValueError, "unique durable"):
            commands.accept_saved_delivery("inspect", source_payload={"type": "forged-preview"},
                candidate_commit="c" * 40, snapshot_sha256="b" * 64, archive=self.archive)
        self.factory.assert_not_called()

    def test_create_show_and_cancel_preserve_contract_without_model_calls(self):
        result = self.create()
        self.assertIsNone(result.error_code)
        record = json.loads(result.answer)["tasks"]["inspect"]
        self.assertEqual(record["task"]["depends_on"], [])
        self.assertEqual(record["status"], "pending")
        self.assertEqual(self.conversation.task_batch, self.runner.task_batch)
        self.assertEqual(self.commands.handle("/tasks show").answer, result.answer)
        cancelled = json.loads(self.commands.handle("/tasks cancel").answer)
        self.assertEqual(cancelled["tasks"]["inspect"]["status"], "cancelled")
        self.assertEqual(self.conversation.task_batch, cancelled)
        self.factory.assert_not_called()
        self.approve.assert_not_called()
        self.assertIsNone(self.commands.handle("ordinary prompt"))

    def test_invalid_scope_model_cycle_and_budget_do_not_persist(self):
        invalid = [replace(self.task, role=replace(self.task.role, model="other")),
                   replace(self.task, read_paths=("missing",)),
                   replace(self.task, depends_on=("missing",)),
                   replace(self.task, plan_digest="b" * 64),
                   replace(self.task, role=replace(self.task.role, budget=AgentSpec(9, 2, 2000, 0)))]
        for task in invalid:
            with self.subTest(task=task):
                self.assertEqual(self.create([task]).error_code, "invalid_tasks")
                self.assertIsNone(self.runner.task_batch)
        self.factory.assert_not_called()

    def test_stats_are_read_only_and_require_explicit_decimal_pricing(self):
        self.create()
        before = deepcopy(self.runner.task_batch)
        statistics = json.loads(self.commands.handle("/tasks stats").answer)
        self.assertTrue(statistics["metrics"]["complete"])
        self.assertIsNone(statistics["cost"])
        self.assertEqual(self.commands.handle('/tasks stats {"budget_usd": 6}').error_code, "invalid_tasks")
        self.assertEqual(self.runner.task_batch, before)
        self.factory.assert_not_called()
        self.approve.assert_not_called()

    def test_legacy_completed_metrics_stay_unknown_without_losing_call_counts(self):
        from app.agent.chat import ChatTurn
        record = TaskScheduler._result(self.task, "completed", ChatTurn(status="incomplete", model_calls=2))
        record["snapshot_sha256"] = "a" * 64
        del record["metrics"]
        state = TaskScheduler.restore_state({"contract": "codeatlas-task-batch/v1", "tasks": {self.task.task_id: record}})
        metrics = state["tasks"][self.task.task_id]["metrics"]
        self.assertEqual(metrics["model_calls"], 2)
        self.assertFalse(metrics["complete"])
        metrics["model_calls"] = 0
        with self.assertRaises(ValueError):
            TaskScheduler.restore_state(state)

    def test_disabled_tools_and_existing_batch_rejected(self):
        self.commands.config = replace(self.config, enabled_tools=())
        self.assertEqual(self.create().error_code, "invalid_tasks")
        self.commands.config = self.config
        self.create()
        previous = deepcopy(self.runner.task_batch)
        self.assertEqual(self.create().error_code, "invalid_tasks")
        self.assertEqual(self.runner.task_batch, previous)

    def test_run_checks_version_before_registry_and_never_falls_back_to_chat(self):
        self.create()
        with patch.object(self.commands, "_registry") as registry:
            self.assertEqual(self.commands.handle("/tasks run 1 wrong").error_code, "invalid_tasks")
            registry.assert_not_called()
        self.assertEqual(self.runner.model.requests, [])
        self.assertEqual(self.commands.handle("/tasks run").error_code, "invalid_tasks")

    def test_save_failure_does_not_publish_new_batch(self):
        with patch.object(self.conversation, "save_task_batch", side_effect=PersistenceError("save failed")):
            with self.assertRaises(PersistenceError):
                self.create()
        self.assertIsNone(self.runner.task_batch)

    def test_keyboard_interrupt_at_approval_unblocks_dispatch_without_replay(self):
        self.create()
        owner = threading.get_ident()
        observed = []

        def approve(preview):
            observed.append(threading.get_ident())
            raise KeyboardInterrupt

        self.commands.approve = approve
        with patch.object(self.runner, "run_tasks", side_effect=lambda *args, **kwargs: self.commands._approve({"action": "test"})) as dispatch:
            with self.assertRaises(KeyboardInterrupt):
                self.commands.handle("/tasks run 1 " + self.task.plan_digest)
        self.assertEqual(observed, [owner])
        self.assertEqual(dispatch.call_count, 1)
        self.assertFalse(any(thread.name == "codeatlas-task-host" and thread.is_alive() for thread in threading.enumerate()))

    def test_cancel_does_not_reset_started_budget_or_completed_evidence(self):
        self.create()
        record = self.runner.task_batch["tasks"]["inspect"]
        record.update(status="running", usage_known=False)
        record["usage"]["model_calls"] = 1
        result = json.loads(self.commands.handle("/tasks cancel").answer)["tasks"]["inspect"]
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(result["usage"]["model_calls"], 1)
        self.assertFalse(result["usage_known"])
        self.assertEqual(self.commands.handle("/tasks run 1 x").error_code, "invalid_tasks")

    def test_approval_is_strict_logged_and_git_action_has_visible_identity(self):
        self.approve.return_value = "approve"
        self.assertFalse(self.commands._approve({"action": "checkpoint_candidate"}))
        preview = self.approve.call_args.args[0]
        self.assertEqual(preview["operation"]["action"], "checkpoint_candidate")
        self.assertTrue(preview["operation"]["operation_id"])
        self.commands.cancelled = lambda: True
        self.approve.reset_mock()
        self.assertFalse(self.commands._approve({}))
        self.approve.assert_not_called()

    def test_tui_active_cancel_signals_worker_without_queueing_command(self):
        from app.tui.controller import TuiController
        controller = TuiController(self.root, self.config, UnavailableBackend(), model_factory=self.factory)
        controller.active.set()
        controller._active_kind = "ask"
        controller._active_tasks = True
        self.assertTrue(controller.submit("/tasks cancel"))
        self.assertTrue(controller.cancelled.is_set())
        self.assertTrue(controller.jobs.empty())

    def test_tui_show_uses_shared_command_and_no_model_request(self):
        from app.tui.controller import TuiController
        controller = TuiController(self.root, self.config, UnavailableBackend(), model_factory=self.factory)
        controller._initialize()
        self.assertTrue(controller._ask("/tasks show"))
        completed = [event for event in controller.drain() if event["type"] == "turn_completed"]
        self.assertEqual(len(completed), 1)
        self.assertIn("No subtasks yet.", completed[0]["answer"])
        self.assertEqual(controller._runner.model.requests, [])

    def test_tui_passes_shared_budget_without_spending_on_show(self):
        from app.core.recovery_budget import RecoveryBudget
        from app.tui.controller import TuiController
        path = self.base / "budget.json"
        config = replace(self.config, recovery_budget_file=str(path))
        controller = TuiController(self.root, config, UnavailableBackend(), model_factory=self.factory)
        controller._initialize()
        with patch("app.agent.task_commands.TaskCommands", wraps=TaskCommands) as commands:
            self.assertTrue(controller._ask("/tasks show"))
        self.assertIsInstance(commands.call_args.kwargs["recovery_budget"], RecoveryBudget)
        self.assertFalse(path.exists())

    def test_tui_task_view_updates_dependencies_and_unknown_usage(self):
        from app.tui.state import TerminalState
        from app.tui.views import COMMANDS, render_view
        self.create()
        record = self.runner.task_batch["tasks"]["inspect"]
        record.update(status="interrupted", usage_known=False)
        record["usage"]["model_calls"] = 1
        state = TerminalState()
        state.apply({"type": "task_batch_changed", "batch": self.runner.task_batch})
        for index in range(40):
            state.views[str(index)] = {"status": "ok"}
        text = render_view("tasks", state, 100)
        self.assertIn("inspect", text)
        self.assertIn("Dependencies", text)
        self.assertIn("Unknown", text)
        self.assertIn("Interrupted", text)
        self.assertIn("/tasks", [name for name, description in COMMANDS])

    def test_tui_show_opens_live_view_without_submitting_worker_job(self):
        from app.tui.application import TerminalUI
        from app.tui.state import TerminalState
        ui = SimpleNamespace(state=TerminalState(), controller=Mock(), body=object(),
                             app=SimpleNamespace(layout=Mock()))
        self.assertTrue(TerminalUI.command(ui, "/tasks show"))
        self.assertEqual(ui.state.view, "tasks")
        ui.controller.submit.assert_not_called()

    def test_parallel_approval_cannot_replace_pending_preview(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def approve(preview):
            entered.set()
            self.assertTrue(release.wait(3))
            return True

        self.commands.approve = approve
        first = threading.Thread(target=lambda: self.commands._approve({"action": "first"}))
        first.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(self.commands._approval_lock.acquire(blocking=False))
            second = threading.Thread(target=lambda: (self.commands._approve({"action": "second"}), finished.set()))
            second.start()
            self.assertFalse(finished.wait(.05))
        finally:
            release.set()
            first.join(3)
        second.join(3)
        self.assertTrue(finished.is_set())

    def test_child_operation_unknown_blocks_parent_recovery(self):
        store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        child_store = conversation.task_operation_store(self.target)
        self.addCleanup(child_store.close)
        gate = create_chat_gate(self.target, UnavailableBackend(), actor="user", run_id="test", store=child_store)
        self.addCleanup(gate.close)
        conversation.link_task_operation_session(child_store, gate.approvals.session_id)
        with patch("app.agent.conversation.RecoveryManager.resume", return_value={"status": "unknown", "requires_reconciliation": True}) as resume:
            with self.assertRaises(ConversationError) as caught:
                ChatConversation(store=store, workspace=self.root, session_id=conversation.session_id)
        self.assertEqual(caught.exception.code, "operation_outcome_unknown")
        self.assertEqual(caught.exception.operation_session_id, gate.approvals.session_id)
        self.assertIn(str(child_store.state_directory), str(caught.exception))
        resume.assert_called_once_with(gate.approvals.session_id)

    def test_missing_child_database_is_not_silently_recreated(self):
        store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        with self.assertRaises(ConversationError) as caught:
            conversation.task_operation_store(self.target, existing=True)
        self.assertEqual(caught.exception.code, "operation_outcome_unknown")
        self.assertFalse(conversation.task_operation_directory(self.target).exists())


class TaskCommandGitTests(unittest.TestCase):
    setUp = test_task_scheduler.TaskSchedulerTests.setUp
    git = test_task_scheduler.TaskSchedulerTests.git
    task = test_task_scheduler.TaskSchedulerTests.task
    patch_response = test_task_scheduler.TaskSchedulerTests.patch_response

    def test_saved_delivery_checks_real_candidate_scope_before_acceptance(self):
        from app.execution.snapshot import capture_snapshot
        store = SQLiteStore(self.base / "saved-state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        conversation.plan = self.plan
        task = self.task("code", role="code", tools=("read_file", "propose_patch"), write_paths=("app",))
        original = TaskScheduler._result(task, "running")
        conversation.save_task_batch({"contract": "codeatlas-task-batch/v1", "tasks": {"code": original}})
        payload = {"type": "task_approval_requested", "preview": {
            "operation": {"operation_id": "saved-preview", "action": "accept_task_result"},
            "task": task.export(), "evidence": asdict(ChatTurn(status="incomplete", model_calls=1))}}
        conversation.append_event(payload)
        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=self.plan, task_batch=conversation.task_batch)
        factory, approve, archive = Mock(), Mock(return_value=True), Mock(return_value=True)
        commands = TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="code"),
            backend=UnavailableBackend(), model_factory=factory, approve=approve)
        target = self.worktrees[0]
        (target / "tests/sample.py").write_bytes(b"value = 2\n")
        self.git("add", ".", cwd=target)
        self.git("commit", "-m", "outside scope", cwd=target)
        outside = self.git("rev-parse", "HEAD", cwd=target).strip()
        fingerprint = capture_snapshot(target, ["app"]).fingerprint
        with self.assertRaisesRegex(ValueError, "outside task write scope"):
            commands.accept_saved_delivery("code", source_payload=payload, candidate_commit=outside,
                snapshot_sha256=fingerprint, archive=archive)
        approve.assert_not_called()
        self.git("checkout", "--detach", self.commit, cwd=target)
        (target / "app/sample.py").write_bytes(b"value = 2\n")
        self.git("add", ".", cwd=target)
        self.git("commit", "-m", "coding candidate", cwd=target)
        candidate = self.git("rev-parse", "HEAD", cwd=target).strip()
        fingerprint = capture_snapshot(target, ["app"]).fingerprint
        archive.return_value = False
        with self.assertRaisesRegex(ValueError, "archive was not confirmed"):
            commands.accept_saved_delivery("code", source_payload=payload, candidate_commit=candidate,
                snapshot_sha256=fingerprint, archive=archive)
        self.assertEqual(store.read_session(conversation.session_id)["session"]["task_batch"]["tasks"]["code"], original)
        archive.return_value = True
        accepted = commands.accept_saved_delivery("code", source_payload=payload, candidate_commit=candidate,
            snapshot_sha256=fingerprint, archive=archive)
        self.assertEqual(accepted["candidate_commit"], candidate)
        self.assertEqual(accepted["turn_status"], "incomplete")
        self.assertEqual(archive.call_args.args[0]["original_record"], original)
        factory.assert_not_called()

    def test_parallel_usage_checkpoints_survive_sqlite_and_are_not_double_counted(self):
        barrier = threading.Barrier(2)

        class MeasuredModel(FakeModel):
            def complete(self, messages, tools=None, *, max_tokens=None):
                barrier.wait(timeout=20)
                return super().complete(messages, tools, max_tokens=max_tokens)

        store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        conversation.plan = self.plan
        checkpoints = []

        def persist(state):
            conversation.save_task_batch(state)
            checkpoints.append(deepcopy(state))

        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
                            plan_state=self.plan, on_task_change=persist)
        payload = {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 17, "completion_tokens": 3}}
        commands = TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="fixture"),
            backend=UnavailableBackend(), model_factory=lambda: MeasuredModel([deepcopy(payload)]), approve=lambda preview: True)
        tasks = [replace(self.task("one"), role=replace(self.task("one").role, model="fixture")),
                 replace(self.task("two", index=1), role=replace(self.task("two", index=1).role, model="fixture"))]
        self.assertIsNone(commands.handle("/tasks create " + json.dumps([task.export() for task in tasks])).error_code)
        result = commands.handle("/tasks run " + self.command.removeprefix("execute "))
        self.assertEqual(result.status, "completed", result.answer)
        records = store.read_session(conversation.session_id)["session"]["task_batch"]["tasks"]
        self.assertEqual(sum(record["metrics"]["input_tokens"] for record in records.values()), 34)
        self.assertTrue(any(record["metrics"]["model_calls"] == 1 and not record["metrics"]["complete"]
                            for state in checkpoints for record in state["tasks"].values()))

    def test_patch_checkpoint_and_review_handoff_keep_individual_approvals(self):
        store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        conversation.plan = self.plan
        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=self.plan, on_task_change=conversation.save_task_batch)
        models = iter([FakeModel([self.patch_response(), response()]), FakeModel([response()])])
        approvals = []
        commands = TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="fixture"),
            backend=FixtureBackend([0]), model_factory=lambda: next(models),
            approve=lambda preview: approvals.append(preview) or True)
        writer = self.task("write", role="code", tools=("read_file", "propose_patch"), write_paths=("app",))
        writer = replace(writer, role=replace(writer.role, model="fixture"))
        reviewer = self.task("review", index=1, role="review", depends_on=("write",))
        reviewer = replace(reviewer, candidate_from="write", role=replace(reviewer.role, model="fixture"))
        self.assertIsNone(commands.handle("/tasks create " + json.dumps([writer.export(), reviewer.export()])).error_code)
        result = commands.handle("/tasks run " + self.command.removeprefix("execute "))
        self.assertEqual(result.status, "completed", result.answer)
        batch = json.loads(result.answer)
        candidate = batch["tasks"]["write"]["candidate_commit"]
        self.assertNotEqual(candidate, self.commit)
        self.assertEqual(candidate, batch["tasks"]["review"]["candidate_commit"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertEqual([preview["operation"]["action"] for preview in approvals],
                         ["apply_patch", "accept_task_result", "checkpoint_candidate", "prepare_candidate", "accept_task_result"])
        self.assertEqual(len(batch["operation_sessions"]), 2)
        statistics = json.loads(commands.handle("/tasks stats").answer)
        self.assertEqual(statistics["host_approvals"]["recorded_decisions"], 5)
        self.assertGreaterEqual(statistics["host_approvals"]["wait_ms"], 0)
        child = conversation.task_operation_store(writer.workspace, existing=True)
        try:
            operation_session = next(link["session_id"] for link in batch["operation_sessions"] if link["workspace"] == writer.workspace)
            self.assertEqual(child.read_session(operation_session)["operations"][0]["status"], "succeeded")
        finally:
            child.close()

    def test_real_scheduler_sqlite_recovery_never_replays_completed_models(self):
        store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(store.close)
        conversation = ChatConversation(store=store, workspace=self.root)
        conversation.plan = self.plan
        models, approvals, approval_threads = [], [], []

        def approve(preview):
            approvals.append(preview)
            approval_threads.append(threading.get_ident())
            return True

        def model_factory():
            model = FakeModel([{"choices": [{"message": {"role": "assistant", "content": "private-test-marker-123"}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 100, "completion_tokens": 20}}])
            models.append(model)
            return model

        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=self.plan, on_task_change=conversation.save_task_batch)
        commands = TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="fixture"),
            backend=UnavailableBackend(), model_factory=model_factory,
            approve=approve)
        tasks = [replace(self.task("one"), role=replace(self.task("one").role, model="fixture")),
                 replace(self.task("two", index=1, depends_on=("one",)),
                         role=replace(self.task("two").role, model="fixture"))]
        self.assertIsNone(commands.handle("/tasks create " + json.dumps([task.export() for task in tasks])).error_code)
        with redaction_secrets("private-test-marker-123"):
            result = commands.handle("/tasks run " + self.command.removeprefix("execute "))
        self.assertEqual(result.status, "completed", result.answer)
        self.assertEqual(len(models), 2)
        self.assertEqual(len(approvals), 2)
        self.assertEqual(approval_threads, [threading.get_ident()] * 2)
        self.assertNotIn("private-test-marker-123", str(approvals))
        self.assertNotIn("private-test-marker-123", result.answer)
        restored = ChatConversation(store=store, workspace=self.root, session_id=conversation.session_id)
        recovered_runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=restored.plan, task_batch=restored.task_batch, on_task_change=restored.save_task_batch)
        recovered = TaskCommands(recovered_runner, restored, config=commands.config,
            backend=UnavailableBackend(), model_factory=model_factory,
            approve=lambda preview: approvals.append(preview) or True)
        self.assertEqual(recovered.handle("/tasks resume " + self.command.removeprefix("execute ")).status, "completed")
        self.assertEqual(len(models), 2)
        self.assertEqual([item["operation"]["action"] for item in approvals[2:]],
                         ["accept_recovered_task", "accept_recovered_task"])
        self.assertTrue(store.read_session(restored.session_id)["events"])
        statistics = json.loads(recovered.handle("/tasks stats").answer)
        self.assertEqual(statistics["metrics"]["input_tokens"], 200)
        self.assertEqual(statistics["metrics"]["model_calls"], 2)
        self.assertTrue(statistics["metrics"]["complete"])
        self.assertEqual(statistics["host_approvals"]["recorded_decisions"], 4)

    def test_interrupted_dependency_blocks_pending_task_without_model_replay(self):
        conversation = ChatConversation(store=None, workspace=self.root)
        conversation.plan = self.plan
        first = self.task("one")
        second = self.task("two", index=1, depends_on=("one",))
        first = replace(first, role=replace(first.role, model="fixture"))
        second = replace(second, role=replace(second.role, model="fixture"))
        state = {"contract": "codeatlas-task-batch/v1", "tasks": {
            "one": TaskScheduler._result(first, "running"), "two": TaskScheduler._result(second, "pending")}}
        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=self.plan, task_batch=state, on_task_change=conversation.save_task_batch)
        factory = Mock()
        commands = TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="fixture"),
            backend=UnavailableBackend(), model_factory=factory, approve=lambda preview: True)
        result = commands.handle("/tasks resume " + self.command.removeprefix("execute "))
        self.assertEqual(result.error_code, "tasks_not_completed")
        state = json.loads(result.answer)
        self.assertEqual(state["tasks"]["one"]["status"], "interrupted")
        self.assertEqual(state["tasks"]["two"]["status"], "blocked")
        factory.assert_not_called()


class TaskCommandCliTests(unittest.TestCase):
    setUp = test_chat_controlled.ChatControlledTests.setUp
    invoke = test_chat_controlled.ChatControlledTests.invoke

    def test_cli_passes_shared_budget_authority_without_creating_or_spending_ledger(self):
        from app.core.recovery_budget import RecoveryBudget
        path = self.root / "budget.json"
        with patch("app.agent.task_commands.TaskCommands", wraps=TaskCommands) as commands:
            code, _, _ = self.invoke([], arguments=["--chat", "--prompt", "/tasks show",
                                                     "--recovery-budget-file", str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(commands.call_count, 1)
        self.assertIsInstance(commands.call_args.kwargs["recovery_budget"], RecoveryBudget)
        self.assertEqual(commands.call_args.kwargs["config"].recovery_budget_file, str(path))
        self.assertFalse(path.exists())

    def test_noninteractive_show_and_invalid_command_are_local_jsonl(self):
        code, events, approval_count = self.invoke([], arguments=["--chat", "--prompt", "/tasks show"])
        self.assertEqual(code, 0)
        self.assertEqual(approval_count, 0)
        self.assertIn("No subtasks yet.", next(event["answer"] for event in events if event["event_type"] == "chat_turn"))
        code, events, _ = self.invoke([], arguments=["--chat", "--prompt", "/tasks unknown"])
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["error"]["code"], "invalid_tasks")


if __name__ == "__main__":
    unittest.main()
