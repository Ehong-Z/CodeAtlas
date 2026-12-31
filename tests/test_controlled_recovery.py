from copy import deepcopy
from dataclasses import replace
import unittest

from app.agent.recovery_attempt import RecoveryAttempt
from app.agent.scheduler import TaskScheduler
from app.agent.tasks import TaskSpec
from tests import test_task_scheduler
from app.agent.chat import ChatRunner
from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore
from app.agent.task_commands import TaskCommands
from app.core.config import CodeAtlasConfig
from app.execution.backend import UnavailableBackend
from app.execution.snapshot import capture_snapshot
from tests.fake_model import FakeModel
from tests.test_coding_workflow import response
from unittest.mock import Mock


class RecoveryContractTests(unittest.TestCase):
    setUp = test_task_scheduler.TaskSchedulerTests.setUp
    git = test_task_scheduler.TaskSchedulerTests.git
    task = test_task_scheduler.TaskSchedulerTests.task

    def setup_source(self):
        self.store = SQLiteStore(self.base / "state", workspace=self.root)
        self.addCleanup(self.store.close)
        self.source = ChatConversation(store=self.store, workspace=self.root)
        self.source.plan = self.plan
        task = self.task(candidate=self.commit)
        task = replace(task, role=replace(task.role, model="fixture"))
        record = TaskScheduler._result(task, "interrupted")
        record["snapshot_sha256"] = capture_snapshot(task.workspace, list(task.read_paths)).fingerprint
        self.source.save_task_batch({"contract": "codeatlas-task-batch/v1", "tasks": {task.task_id: record}})
        self.original = deepcopy(self.store.read_session(self.source.session_id))
        self.factory = Mock(side_effect=lambda: FakeModel([response()]))
        self.approve = Mock(return_value=True)
        self.runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
                                 plan_state=self.source.plan, task_batch=self.source.task_batch)
        self.commands = self.commands_for(self.runner, self.source)
        return task

    def commands_for(self, runner, conversation, budget=None):
        return TaskCommands(runner, conversation, config=CodeAtlasConfig(model_name="fixture"),
            backend=UnavailableBackend(), model_factory=self.factory, approve=self.approve, recovery_budget=budget)

    def prepare(self):
        task = self.setup_source()
        preview = self.commands.prepare_recovery(task.task_id)
        new = ChatConversation(store=self.store, workspace=self.root, session_id=preview["session_id"])
        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=new.plan, task_batch=new.task_batch, on_task_change=new.save_task_batch)
        return new, runner

    def test_prepare_persists_independent_identity_without_calls_or_source_mutation(self):
        new, runner = self.prepare()
        self.assertNotEqual(new.session_id, self.source.session_id)
        self.assertEqual(new.recovery_attempt["source_session_id"], self.source.session_id)
        self.assertNotIn("one", runner.task_batch["tasks"])
        self.assertEqual(self.store.read_session(self.source.session_id), self.original)
        self.factory.assert_not_called()
        self.approve.assert_not_called()

    def test_budget_missing_or_rejected_prevents_model_calls(self):
        for budget in (None, Mock(return_value=False)):
            with self.subTest(budget=budget):
                new, runner = self.prepare()
                command = self.commands_for(runner, new, budget)
                entry = new.plan.versions[-1]
                result = command.handle(f"/tasks run {entry['version']} {entry['digest']}")
                self.assertEqual(result.error_code, "invalid_tasks")
                self.factory.assert_not_called()
                self.assertEqual(self.store.read_session(self.source.session_id), self.original)

    def test_fresh_attempt_completes_with_independent_evidence(self):
        new, runner = self.prepare()
        budget = Mock(return_value=True)
        command = self.commands_for(runner, new, budget)
        entry = new.plan.versions[-1]
        result = command.handle(f"/tasks run {entry['version']} {entry['digest']}")
        self.assertEqual(result.status, "completed", result.answer)
        self.assertEqual(self.factory.call_count, 1)
        budget.assert_called_once()
        self.assertEqual(self.store.read_session(self.source.session_id), self.original)
        self.assertEqual([call.args[0]["operation"]["action"] for call in self.approve.call_args_list],
                         ["authorize_recovery_attempt", "accept_task_result"])

    def test_product_budget_reserves_before_dispatch_and_meters_the_actual_model(self):
        import json
        from app.core.recovery_budget import RecoveryBudget
        from tests.test_recovery_budget import budget_ledger
        new, runner = self.prepare()
        directory = self.base / "budget"
        directory.mkdir()
        path = directory / "ledger.json"
        path.write_text(json.dumps(budget_ledger(self.source.session_id)), encoding="utf-8")
        config = CodeAtlasConfig(model_name="fixture", model_endpoint="http://localhost:9000",
                                recovery_budget_file=str(path))
        budget = RecoveryBudget(config, self.root)
        payload = response()
        payload["usage"] = {"prompt_tokens": 100, "completion_tokens": 10}
        self.factory.side_effect = lambda: FakeModel([payload])
        command = self.commands_for(runner, new, budget)
        command.config = config
        entry = new.plan.versions[-1]
        result = command.handle(f"/tasks run 1 {entry['digest']}")
        self.assertEqual(result.status, "completed", result.answer)
        ledger = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(ledger["calls"][0]["charged_usd"], "0.4")
        self.assertEqual(len(ledger["calls"][-1]["requests"]), 1)
        self.assertEqual(ledger["calls"][-1]["requests"][0]["status"], "usage_reported")
        preview = self.approve.call_args_list[0].args[0]
        self.assertEqual(preview["budget"]["currency"], "USD")
        self.assertTrue(preview["budget"]["unknown_reservations_retained"])
        self.assertEqual(self.store.read_session(self.source.session_id), self.original)
        restored = ChatConversation(store=self.store, workspace=self.root, session_id=new.session_id)
        restored_runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=restored.plan, task_batch=restored.task_batch)
        repeated = self.commands_for(restored_runner, restored, RecoveryBudget(config, self.root))
        self.assertEqual(repeated.handle(f"/tasks run 1 {entry['digest']}").error_code, "invalid_tasks")
        self.assertEqual(self.factory.call_count, 1)

    def test_bad_digest_and_approval_time_snapshot_race_fail_closed(self):
        new, runner = self.prepare()
        budget = Mock(return_value=True)
        command = self.commands_for(runner, new, budget)
        self.assertEqual(command.handle("/tasks run 1 wrong").error_code, "invalid_tasks")
        self.approve.assert_not_called()
        def mutate(preview):
            (self.worktrees[0] / "app/sample.py").write_text("changed\n", encoding="utf-8")
            return True
        self.approve.side_effect = mutate
        entry = new.plan.versions[-1]
        self.assertEqual(command.handle(f"/tasks run 1 {entry['digest']}").error_code, "invalid_tasks")
        budget.assert_not_called()
        self.factory.assert_not_called()


    def test_dirty_and_changed_candidate_reject_preparation(self):
        task = self.setup_source()
        target = self.worktrees[0] / "app/sample.py"
        target.write_text("value = 2\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.commands.prepare_recovery(task.task_id)
        self.git("add", ".", cwd=self.worktrees[0])
        self.git("commit", "-m", "drift", cwd=self.worktrees[0])
        with self.assertRaises(ValueError):
            self.commands.prepare_recovery(task.task_id)
        self.factory.assert_not_called()
        self.approve.assert_not_called()

    def test_source_evidence_drift_and_candidate_drift_are_rejected(self):
        new, runner = self.prepare()
        command = self.commands_for(runner, new, Mock(return_value=True))
        source_state = deepcopy(self.source.task_batch)
        source_state["tasks"]["one"]["metrics"]["model_calls"] = 1
        self.source.save_task_batch(source_state)
        with self.assertRaises(ValueError):
            command._verify_recovery()
        self.factory.assert_not_called()

    def test_new_docker_proposal_and_result_have_fresh_approvals(self):
        import json
        from tests.test_coding_workflow import FixtureBackend
        new, runner = self.prepare()
        # Prepare a test-role source so its contract explicitly allows run_tests.
        source_task = TaskSpec.restore(self.source.task_batch["tasks"]["one"]["task"])
        source_task = replace(source_task, role=replace(source_task.role, name="test", tools=("run_tests",)),
                              read_paths=("app", "tests"))
        record = TaskScheduler._result(source_task, "interrupted")
        record["snapshot_sha256"] = capture_snapshot(source_task.workspace, list(source_task.read_paths)).fingerprint
        self.source.save_task_batch({"contract": "codeatlas-task-batch/v1", "tasks": {"one": record}})
        self.runner.task_batch = self.source.task_batch
        preview = self.commands.prepare_recovery("one")
        new = ChatConversation(store=self.store, workspace=self.root, session_id=preview["session_id"])
        runner = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
            plan_state=new.plan, task_batch=new.task_batch, on_task_change=new.save_task_batch)
        self.factory.side_effect = lambda: FakeModel([
            response("run_tests", {"paths": ["app", "tests"], "start_directory": "tests", "pattern": "test*.py"}), response()])
        command = self.commands_for(runner, new, Mock(return_value=True))
        command.backend = FixtureBackend([0])
        entry = new.plan.versions[-1]
        result = command.handle(f"/tasks run 1 {entry['digest']}")
        self.assertEqual(result.status, "completed", result.answer)
        actions = [call.args[0]["operation"]["action"] for call in self.approve.call_args_list]
        self.assertEqual(actions, ["authorize_recovery_attempt", "run_tests", "accept_task_result"])
        report = json.loads(result.answer)
        self.assertTrue(report["operation_sessions"])

    def test_expired_approval_and_claimed_attempt_never_dispatch(self):
        from unittest.mock import patch
        new, runner = self.prepare()
        budget = Mock(return_value=True)
        command = self.commands_for(runner, new, budget)
        entry = new.plan.versions[-1]
        payload = f"/tasks run 1 {entry['digest']}"
        with patch("app.agent.task_commands.time.monotonic", side_effect=[0, 0, 301, 301]):
            self.assertEqual(command.handle(payload).error_code, "invalid_tasks")
        budget.assert_not_called()
        self.factory.assert_not_called()
        claimed = self.store.claim_recovery_attempt(new.session_id)
        new.revision = claimed["revision"]
        self.assertEqual(command.handle(payload).error_code, "invalid_tasks")
        self.factory.assert_not_called()

    def test_metadata_identity_and_source_bindings_are_immutable(self):
        from app.agent.persistence import PersistenceError
        new, runner = self.prepare()
        original = deepcopy(new.recovery_attempt)
        new.recovery_attempt["attempt_id"] = self.source.session_id
        with self.assertRaises(PersistenceError):
            new.save(messages=new.messages, turns=0)
        new.recovery_attempt = original
        new.recovery_attempt["source_task_id"] = "other"
        with self.assertRaises(PersistenceError):
            new.save(messages=new.messages, turns=0)
        self.assertEqual(self.store.read_session(self.source.session_id), self.original)

    def test_stats_separate_source_usage_and_do_not_refund_unknown(self):
        import json
        new, runner = self.prepare()
        result = self.commands_for(runner, new).handle("/tasks stats")
        stats = json.loads(result.answer)
        self.assertEqual(stats["tasks"], 1)
        self.assertEqual(stats["source_statistics"]["tasks"], 1)
        self.assertFalse(stats["source_statistics"]["metrics"]["complete"])
        self.assertTrue(stats["metrics"]["complete"])

    def test_attempt_requires_read_only_interrupted_bound_evidence(self):
        task = self.task(candidate=self.commit)
        record = TaskScheduler._result(task, "interrupted")
        record["snapshot_sha256"] = "a" * 64
        before = deepcopy(record)
        attempt = RecoveryAttempt.prepare(record, source_session_id="source", attempt_session_id="new")
        self.assertEqual(attempt.source_task_id, task.task_id)
        self.assertEqual(record, before)
        self.assertEqual(RecoveryAttempt.restore(attempt.export()), attempt)
        for field, value in [("status", "pending"), ("snapshot_sha256", None)]:
            invalid = deepcopy(record)
            invalid[field] = value
            with self.assertRaises(ValueError):
                RecoveryAttempt.prepare(invalid, source_session_id="source", attempt_session_id="new")
        writer = replace(task, role=replace(task.role, name="code", tools=("propose_patch",)), write_paths=("app",))
        invalid = TaskScheduler._result(writer, "interrupted")
        invalid["snapshot_sha256"] = "a" * 64
        with self.assertRaises(ValueError):
            RecoveryAttempt.prepare(invalid, source_session_id="source", attempt_session_id="new")


if __name__ == "__main__":
    unittest.main()
