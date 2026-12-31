from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from app.agent.chat import ChatRunner, create_chat_gate
from app.agent.conversation import ChatConversation
from app.agent.persistence import SQLiteStore, PersistenceConflict
from app.agent.plan import PLAN_EXAMPLE, PlanState
from app.agent.scheduler import TaskScheduler, task_scope_check
from app.agent.spec import AgentSpec
from app.agent.tasks import RoleSpec, TaskSpec
from app.agent.worktree import verify_worktree
from app.tools.controlled import ControlledToolRegistry
from app.tools.git_diff import _executable
from app.tools.registry import ReadOnlyToolRegistry
from tests.fake_model import FakeModel
from tests.test_coding_workflow import FixtureBackend, response


class TaskSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.root = self.base / "main"
        self.root.mkdir()
        for name in ("app", "tests", "docs"):
            (self.root / name).mkdir()
            (self.root / name / "sample.py").write_bytes(b"value = 1\n")
        self.executable = _executable()
        self.assertIsNotNone(self.executable, "Git required for worktree identity tests")
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("add", ".")
        self.git("commit", "-m", "fixture")
        self.commit = self.git("rev-parse", "HEAD").strip()
        self.worktrees = []
        for index in range(3):
            target = self.base / f"work {index}"
            self.git("worktree", "add", "--detach", str(target), self.commit)
            self.worktrees.append(target)
        self.host_budget = AgentSpec(16, 32, 40000, 4)
        document = deepcopy(PLAN_EXAMPLE)
        document["paths"] = ["app", "tests", "docs"]
        document["budget"] = dict(max_model_turns=16, max_tool_calls=32, max_output_chars=40000, max_repair_attempts=4)
        self.plan = PlanState()
        self.plan.publish(json.dumps(document), reason="fixture", workspace=self.root, spec=self.host_budget)
        self.command = "execute 1 " + self.plan.versions[-1]["digest"]

    def git(self, *args, cwd=None):
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith("GIT_"):
                del environment[name]
        environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
        result = subprocess.run([self.executable, "-c", "safe.directory=" + str(cwd or self.root), *args],
                                cwd=cwd or self.root, env=environment, capture_output=True, timeout=10, check=True)
        return result.stdout.decode("utf-8")

    def task(self, identifier="one", *, index=0, role="explore", tools=("read_file",), read_paths=("app",), write_paths=(), depends_on=(), candidate=None):
        return TaskSpec(task_id=identifier, parent_task_id="parent", goal="Inspect sample and report",
                        acceptance=("Host verifies evidence",), depends_on=depends_on,
                        role=RoleSpec(role, identifier, tools, AgentSpec(4, 6, 8000, 1)),
                        read_paths=read_paths, write_paths=write_paths, workspace=str(self.worktrees[index]),
                        baseline_commit=self.commit, candidate_commit=candidate,
                        plan_version=1, plan_digest=self.plan.versions[-1]["digest"])

    def scheduler(self, models=None, **options):
        models = models or {"one": FakeModel([response()])}
        defaults = dict(workspace=self.root, plan=self.plan, host_budget=self.host_budget,
                        model_factory=lambda name: models[name],
                        registry_factory=lambda task: ReadOnlyToolRegistry(task.workspace, enabled_tools=task.role.tools),
                        accept_result=lambda task, turn: bool(turn.answer))
        defaults.update(options)
        return TaskScheduler(**defaults)

    def run_batch(self, scheduler, *tasks):
        return scheduler.run(list(tasks or (self.task(),)), parent_task_id="parent", execute_command=self.command)

    def controlled(self, task):
        backend = FixtureBackend([0])
        gate = create_chat_gate(task.workspace, backend, actor="user", run_id=task.task_id)
        return ControlledToolRegistry(gate, enabled_tools=task.role.tools)

    def patch_response(self, path="app/sample.py"):
        return response("propose_patch", {"changes": [{"path": path,
                        "base_sha256": hashlib.sha256(b"value = 1\n").hexdigest(), "content": "value = 2\n"}]})

    def test_real_linked_worktree_and_clean_candidate_verified(self):
        task = self.task()
        verify_worktree(task, self.root, clean=True)
        verify_worktree(replace(task, role=replace(task.role, name="review"), candidate_commit=self.commit), self.root, clean=True)
        with self.assertRaises(ValueError):
            verify_worktree(replace(task, role=replace(task.role, name="review")), self.root)

    def test_usage_observer_receives_verified_task_without_replacing_runner(self):
        from app.agent.usage import ObservedModel, summarize
        events = []
        def observe(model, task):
            return ObservedModel(model, lambda event: events.append(deepcopy(event)), lambda: {
                "task_id": task.parent_task_id, "agent": task.task_id,
                "model": task.role.model, "protocol": "openai_chat"})
        scheduler = self.scheduler(observe_model=observe)
        result = self.run_batch(scheduler)
        self.assertEqual(result["tasks"]["one"]["status"], "completed")
        recorded = summarize(event["usage_observation"] for event in events)
        self.assertEqual(recorded["requests"], 1)
        self.assertEqual(recorded["records"][0]["agent"], "one")

    def test_clean_crlf_worktree_preserves_repository_configuration(self):
        self.git("config", "core.autocrlf", "true")
        task = self.task()
        target = self.worktrees[0] / "app/sample.py"
        target.write_bytes(b"value = 1\r\n")
        self.git("add", "app/sample.py", cwd=self.worktrees[0])
        self.assertEqual(self.git("status", "--porcelain", cwd=self.worktrees[0]), "")
        verify_worktree(task, self.root, clean=True)
        target.write_bytes(b"value = 2\r\n")
        with self.assertRaisesRegex(ValueError, "clean"):
            verify_worktree(task, self.root, clean=True)

    def test_copy_foreign_repository_backlink_and_dirty_candidate_rejected(self):
        task = self.task()
        copied = self.base / "copy"
        shutil.copytree(self.worktrees[0], copied)
        with self.assertRaises(ValueError):
            verify_worktree(replace(task, workspace=str(copied)), self.root, clean=True)
        (self.worktrees[0] / "app/sample.py").write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "clean"):
            verify_worktree(task, self.root, clean=True)
        foreign = self.base / "foreign"
        foreign.mkdir()
        self.git("init", "-b", "main", cwd=foreign)
        with self.assertRaises(ValueError):
            verify_worktree(replace(task, workspace=str(foreign)), self.root)

    def test_candidate_commit_and_baseline_changes_rejected(self):
        task = self.task()
        with self.assertRaises(ValueError):
            verify_worktree(replace(task, candidate_commit="f" * 40), self.root)
        self.git("commit", "--allow-empty", "-m", "moved")
        with self.assertRaisesRegex(ValueError, "changed"):
            verify_worktree(task, self.root)

    def test_shared_tool_loop_and_scope_denies_reads_search_lists_rules_and_git(self):
        attempts = [("read_file", {"path": "tests/sample.py"}), ("list_files", {}),
                    ("search_text", {"query": "value"}), ("rules", {"target": "tests"}), ("git_diff", {})]
        for name, args in attempts:
            with self.subTest(name=name):
                check = task_scope_check(self.task(tools=(name,)), verify=lambda: None)
                self.assertFalse(check(name, args))
        model = FakeModel([response("read_file", {"path": "tests/sample.py"}), response()])
        scheduler = self.scheduler({"one": model})
        result = self.run_batch(scheduler)
        self.assertEqual(result["tasks"]["one"]["status"], "failed")
        self.assertEqual(result["tasks"]["one"]["turn_status"], "denied")
        self.assertEqual(result["tasks"]["one"]["error_code"], "plan_scope_denied")
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(result["tasks"]["one"]["usage"]["model_calls"], 1)

    def test_scope_denial_blocks_acceptance_checkpoint_and_dependent_dispatch(self):
        writer = self.task(role="code", tools=("read_file", "propose_patch"),
                           write_paths=("app/sample.py",))
        consumer = self.task("two", index=1, depends_on=("one",))
        first = response("read_file", {"path": "tests/sample.py"}, "out_of_scope")
        first["choices"][0]["message"]["tool_calls"].extend(
            self.patch_response()["choices"][0]["message"]["tool_calls"])
        models = {"one": FakeModel([first, response()]), "two": FakeModel([response()])}
        approvals, acceptances, checkpoints = [], [], []
        scheduler = self.scheduler(models, registry_factory=self.controlled,
            approval_handler=lambda task, preview: approvals.append(preview) or True,
            accept_result=lambda task, turn: acceptances.append(task.task_id) or True,
            checkpoint_candidate=lambda task, turn: checkpoints.append(task.task_id) or self.commit)
        result = self.run_batch(scheduler, writer, consumer)
        record = result["tasks"]["one"]
        self.assertEqual((record["status"], record["turn_status"], record["error_code"]),
                         ("failed", "denied", "plan_scope_denied"))
        self.assertEqual((record["usage"]["model_calls"], record["usage"]["tool_calls"]), (1, 1))
        self.assertTrue(record["usage_known"])
        self.assertEqual(result["tasks"]["two"]["status"], "blocked")
        self.assertEqual(len(models["one"].requests), 1)
        self.assertEqual(models["two"].requests, [])
        self.assertEqual((approvals, acceptances, checkpoints), ([], [], []))
        self.assertEqual((self.worktrees[0] / "app/sample.py").read_bytes(), b"value = 1\n")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktrees[0]).strip(), self.commit)

    def test_patch_requires_real_independent_approval_and_preserves_main(self):
        task = self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))
        model = FakeModel([self.patch_response(), response()])
        previews = []
        scheduler = self.scheduler({"one": model}, registry_factory=self.controlled,
                                   approval_handler=lambda task, preview: previews.append(preview) or True)
        result = self.run_batch(scheduler, task)
        self.assertEqual(result["tasks"]["one"]["status"], "completed", result)
        self.assertEqual(len(previews), 1)
        self.assertEqual((self.worktrees[0] / "app/sample.py").read_text(), "value = 2\n")
        self.assertEqual((self.root / "app/sample.py").read_text(), "value = 1\n")

    def test_denied_patch_and_out_of_scope_patch_never_write(self):
        task = self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))
        model = FakeModel([self.patch_response("tests/sample.py"), response()])
        previews = []
        scheduler = self.scheduler({"one": model}, registry_factory=self.controlled,
                                   approval_handler=lambda task, preview: previews.append(preview) or True)
        self.run_batch(scheduler, task)
        self.assertEqual(previews, [])
        self.assertEqual((self.worktrees[0] / "tests/sample.py").read_text(), "value = 1\n")
        scheduler = self.scheduler({"one": FakeModel([self.patch_response()])}, registry_factory=self.controlled,
                                   approval_handler=lambda task, preview: False)
        self.run_batch(scheduler, task)
        self.assertEqual((self.worktrees[0] / "app/sample.py").read_text(), "value = 1\n")

    def test_changed_head_while_approval_pending_prevents_patch(self):
        task = self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))

        def approve(task, preview):
            self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "moved", cwd=Path(task.workspace))
            return True

        scheduler = self.scheduler({"one": FakeModel([self.patch_response()])}, registry_factory=self.controlled, approval_handler=approve)
        result = self.run_batch(scheduler, task)
        self.assertEqual(result["tasks"]["one"]["status"], "failed")
        self.assertEqual((self.worktrees[0] / "app/sample.py").read_text(), "value = 1\n")

    def test_unapproved_and_stale_batches_make_no_model_calls(self):
        model = FakeModel([response()])
        scheduler = self.scheduler({"one": model})
        with self.assertRaises(ValueError):
            scheduler.run([self.task()], parent_task_id="parent", execute_command="execute 1 bad")
        self.assertEqual(model.requests, [])
        task = replace(self.task(), plan_version=2)
        with self.assertRaises(ValueError):
            self.run_batch(self.scheduler({"one": model}), task)
        self.assertEqual(model.requests, [])

    def test_failure_blocks_dependents_and_batch_is_not_replayed(self):
        model = FakeModel([response()])
        scheduler = self.scheduler({"one": model}, accept_result=lambda task, turn: False)
        tasks = (self.task(), self.task("two", index=1, depends_on=("one",)))
        result = self.run_batch(scheduler, *tasks)
        self.assertEqual(result["tasks"]["two"]["status"], "blocked")
        with self.assertRaises(ValueError):
            self.run_batch(scheduler)

    def test_cancel_before_dispatch_and_failed_persistence_stop_models(self):
        model = FakeModel([response()])
        scheduler = self.scheduler({"one": model})
        scheduler.cancel()
        self.assertEqual(self.run_batch(scheduler)["tasks"]["one"]["status"], "cancelled")
        self.assertEqual(model.requests, [])

        def fail(state):
            raise OSError("persistence failed")

        with self.assertRaises(OSError):
            self.run_batch(self.scheduler({"one": model}, on_state=fail))
        self.assertEqual(model.requests, [])

    def test_max_two_concurrent_independent_models(self):
        lock = threading.Lock()
        counters = {"active": 0, "maximum": 0}
        barrier = threading.Barrier(2, timeout=10)

        class ConcurrentModel(FakeModel):
            def complete(inner, *args, **kwargs):
                with lock:
                    counters["active"] += 1
                    counters["maximum"] = max(counters["maximum"], counters["active"])
                try:
                    if inner is not models["three"]:
                        barrier.wait()
                    time.sleep(0.02)
                    return super().complete(*args, **kwargs)
                finally:
                    with lock:
                        counters["active"] -= 1

        models = {name: ConcurrentModel([response()]) for name in ("one", "two", "three")}
        result = self.run_batch(self.scheduler(models), self.task(), self.task("two", index=1), self.task("three", index=2))
        self.assertEqual(counters["maximum"], 2)
        self.assertTrue(all(item["status"] == "completed" for item in result["tasks"].values()))

    def test_host_chat_runner_dispatch_and_plan_change_callback(self):
        parent = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget, plan_state=self.plan)
        results = parent.run_tasks([self.task()], parent_task_id="parent", execute_command=self.command,
                                   model_factory=lambda name: FakeModel([response()]),
                                   registry_factory=lambda task: ReadOnlyToolRegistry(task.workspace),
                                   accept_result=lambda task, turn: True)
        self.assertEqual(results["tasks"]["one"]["status"], "completed")
        self.assertEqual(parent.plan.phase, "review")

    def test_readonly_candidate_changed_during_model_request_is_rejected(self):
        target = self.worktrees[0] / "app/sample.py"

        class MutatingModel(FakeModel):
            def complete(inner, *args, **kwargs):
                target.write_bytes(b"changed externally\n")
                return super().complete(*args, **kwargs)

        result = self.run_batch(self.scheduler({"one": MutatingModel([response()])}))
        self.assertEqual(result["tasks"]["one"]["status"], "failed")

    def test_cancel_during_approval_prevents_write(self):
        task = self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))
        scheduler = self.scheduler({"one": FakeModel([self.patch_response()])}, registry_factory=self.controlled)

        def approve(task, preview):
            scheduler.cancel()
            return True

        scheduler.approval_handler = approve
        result = self.run_batch(scheduler, task)
        self.assertEqual(result["tasks"]["one"]["status"], "cancelled")
        self.assertEqual((self.worktrees[0] / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_test_only_task_uses_gate_approval_and_snapshot_scope(self):
        task = self.task(role="test", tools=("run_tests",), read_paths=("app", "tests"), candidate=self.commit)
        previews = []
        model = FakeModel([response("run_tests", {"paths": ["app", "tests"], "start_directory": "tests", "pattern": "test*.py"}), response()])
        result = self.run_batch(self.scheduler({"one": model}, registry_factory=self.controlled,
                               approval_handler=lambda task, preview: previews.append(preview) or True), task)
        self.assertEqual(result["tasks"]["one"]["status"], "completed", result)
        self.assertEqual(len(previews), 1)
        self.assertEqual(result["tasks"]["one"]["turn_status"], "completed")
        self.assertTrue(result["tasks"]["one"]["completion_report"]["is_complete"])
        check = task_scope_check(task, verify=lambda: None)
        self.assertFalse(check("run_tests", {"paths": ["."], "start_directory": "tests"}))
        self.assertFalse(check("run_tests", {"paths": ["app"], "start_directory": "docs"}))

    def test_registry_disabled_tool_and_reused_registry_rejected(self):
        model = FakeModel([response()])
        registry = ReadOnlyToolRegistry(self.worktrees[0], enabled_tools=[])
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.run_batch(self.scheduler({"one": model}, registry_factory=lambda task: registry))
        registry = ReadOnlyToolRegistry(self.worktrees[0])
        with self.assertRaisesRegex(ValueError, "reused"):
            self.run_batch(self.scheduler({"one": model}, registry_factory=lambda task: registry),
                           self.task(), replace(self.task("two"), depends_on=("one",)))
        self.assertEqual(model.requests, [])

    def test_host_cancellation_callback_stops_dispatch(self):
        model = FakeModel([response()])
        scheduler = self.scheduler({"one": model}, cancelled=lambda: True)
        result = self.run_batch(scheduler)
        self.assertEqual(result["tasks"]["one"]["status"], "cancelled")
        self.assertEqual(model.requests, [])

    def candidate_tasks(self):
        writer = self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))
        test = replace(self.task("two", index=1, role="test", tools=("run_tests",),
                                 read_paths=("app", "tests"), depends_on=("one",)), candidate_from="one")
        review = replace(self.task("three", index=2, role="review", depends_on=("one",)), candidate_from="one")
        return writer, test, review

    def checkpoint(self, task, turn):
        self.git("add", "app/sample.py", cwd=Path(task.workspace))
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "candidate", cwd=Path(task.workspace))
        return self.git("rev-parse", "HEAD", cwd=Path(task.workspace)).strip()

    def prepare(self, task):
        self.git("checkout", "--detach", task.candidate_commit, cwd=Path(task.workspace))

    def candidate_models(self):
        return {"one": FakeModel([self.patch_response(), response()]),
                "two": FakeModel([response("run_tests", {"paths": ["app", "tests"], "start_directory": "tests", "pattern": "test*.py"}), response()]),
                "three": FakeModel([response("read_file", {"path": "app/sample.py"}), response()])}

    def test_checkpoint_hands_same_commit_to_test_and_review(self):
        approvals = []
        scheduler = self.scheduler(self.candidate_models(), registry_factory=self.controlled,
                                   approval_handler=lambda task, preview: approvals.append(task.task_id) or True,
                                   checkpoint_candidate=self.checkpoint, prepare_candidate=self.prepare)
        result = self.run_batch(scheduler, *self.candidate_tasks())
        records = result["tasks"]
        self.assertTrue(all(record["status"] == "completed" for record in records.values()), result)
        candidate = records["one"]["candidate_commit"]
        self.assertNotEqual(candidate, self.commit)
        self.assertEqual({record["candidate_commit"] for record in records.values()}, {candidate})
        self.assertEqual(approvals, ["one", "two"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_missing_or_wrong_candidate_blocks_consumers_before_model(self):
        for mode in ("missing", "mismatch", "unprepared"):
            with self.subTest(mode=mode):
                tasks = self.candidate_tasks()
                # Each subcase uses the clean initial worktrees.
                models = self.candidate_models()
                checkpoint = (lambda task, turn: self.commit) if mode != "missing" else None
                if mode == "mismatch":
                    tasks = (tasks[0], replace(tasks[1], candidate_commit="f" * 40), tasks[2])
                if mode == "unprepared":
                    checkpoint = self.checkpoint
                result = self.run_batch(self.scheduler(models, checkpoint_candidate=checkpoint,
                                       registry_factory=self.controlled, approval_handler=lambda task, preview: True), *tasks)
                self.assertIn(result["tasks"]["two"]["status"], {"blocked", "failed"})
                self.assertEqual(models["two"].requests, [])
                self.git("reset", "--hard", self.commit, cwd=self.worktrees[0])
                self.git("reset", "--hard", self.commit, cwd=self.worktrees[1])
                self.git("reset", "--hard", self.commit, cwd=self.worktrees[2])

    def interrupted_state(self):
        tasks = [self.task(), self.task("two", index=1, depends_on=("one",)), self.task("three", index=2)]
        state = {"contract": "codeatlas-task-batch/v1", "tasks": {
            task.task_id: TaskScheduler._result(task, "pending") for task in tasks}}
        state["tasks"]["one"]["status"] = "running"
        return state

    def test_restore_never_replays_started_task_and_blocks_dependents(self):
        state = self.interrupted_state()
        models = {name: FakeModel([response()]) for name in ("one", "two", "three")}
        scheduler = self.scheduler(models)
        with self.assertRaises(ValueError):
            scheduler.resume(state, parent_task_id="parent", execute_command="execute 1 bad", accept_recovered=lambda task, record: True)
        self.assertTrue(all(not model.requests for model in models.values()))
        result = self.scheduler(models).resume(state, parent_task_id="parent", execute_command=self.command,
                                               accept_recovered=lambda task, record: True)
        self.assertEqual(result["tasks"]["one"]["status"], "interrupted")
        self.assertFalse(result["tasks"]["one"]["usage_known"])
        self.assertEqual(result["tasks"]["two"]["status"], "blocked")
        self.assertEqual(result["tasks"]["three"]["status"], "completed")
        self.assertEqual(models["one"].requests, [])
        self.assertEqual(models["two"].requests, [])
        self.assertEqual(len(models["three"].requests), 1)

    def test_recovery_continues_pending_candidate_after_host_revalidation(self):
        states = []

        def crash(state):
            states.append(deepcopy(state))
            if state["tasks"]["one"]["status"] == "completed":
                raise OSError("simulated crash after checkpoint")

        with self.assertRaises(OSError):
            self.run_batch(self.scheduler(self.candidate_models(), registry_factory=self.controlled,
                           approval_handler=lambda task, preview: True, checkpoint_candidate=self.checkpoint,
                           prepare_candidate=self.prepare, on_state=crash), *self.candidate_tasks())
        state = states[-1]
        self.assertEqual(state["tasks"]["two"]["status"], "pending")
        restored_plan = PlanState(self.plan.export())
        restored_plan.phase = "awaiting_approval"
        models = self.candidate_models()
        result = self.scheduler(models, plan=restored_plan, registry_factory=self.controlled,
                                approval_handler=lambda task, preview: True, prepare_candidate=self.prepare).resume(
            state, parent_task_id="parent", execute_command=self.command,
            accept_recovered=lambda task, record: record["candidate_commit"] is not None)
        self.assertTrue(all(record["status"] == "completed" for record in result["tasks"].values()), result)
        self.assertEqual(models["one"].requests, [])
        self.assertEqual(result["tasks"]["one"]["usage"], state["tasks"]["one"]["usage"])

    def test_recovery_rejects_changed_snapshot_and_keeps_reserved_budget(self):
        task = self.task()
        completed = self.run_batch(self.scheduler(), task)
        state = deepcopy(completed)
        state["tasks"]["two"] = TaskScheduler._result(self.task("two", index=1, depends_on=("one",)), "pending")
        (self.worktrees[0] / "app/sample.py").write_bytes(b"drift\n")
        models = {"one": FakeModel([]), "two": FakeModel([response()])}
        result = self.scheduler(models).resume(state, parent_task_id="parent", execute_command=self.command,
                                               accept_recovered=lambda task, record: True)
        self.assertEqual(result["tasks"]["one"]["error_code"], "recovered_evidence_rejected")
        self.assertEqual(result["tasks"]["two"]["status"], "blocked")
        self.assertTrue(all(not model.requests for model in models.values()))
        self.host_budget = AgentSpec(4, 6, 8000, 1)
        with self.assertRaises(ValueError):
            self.scheduler(models).resume(state, parent_task_id="parent", execute_command=self.command,
                                           accept_recovered=lambda task, record: True)

    def test_sqlite_batch_and_plan_save_atomically_restore_without_authority(self):
        with SQLiteStore(self.base / "state", workspace=self.root) as store:
            conversation = ChatConversation(store=store, workspace=self.root)
            conversation.plan = self.plan
            conversation.plan.phase = "executing"
            state = self.interrupted_state()
            conversation.save_task_batch(state)
            stale = ChatConversation(store=store, workspace=self.root, session_id=conversation.session_id)
            restored = ChatConversation(store=store, workspace=self.root, session_id=conversation.session_id)
            self.assertEqual(restored.plan.phase, "awaiting_approval")
            self.assertEqual(restored.task_batch["tasks"]["one"]["status"], "interrupted")
            self.assertEqual(restored.task_batch["tasks"]["three"]["status"], "pending")
            restored.save_task_batch(restored.task_batch)
            with self.assertRaises(PersistenceConflict):
                stale.save_task_batch(stale.task_batch)
            persisted = store.read_session(conversation.session_id)["session"]
            self.assertEqual(persisted["plan"]["phase"], "awaiting_approval")

    def test_invalid_persisted_contract_and_candidate_source_rejected(self):
        state = self.interrupted_state()
        for mutate in (lambda value: value["tasks"]["one"].update(usage_known="yes"),
                       lambda value: value["tasks"]["one"]["usage"].update(model_calls=-1),
                       lambda value: value["tasks"]["one"].update(candidate_commit="bad"),
                       lambda value: value["tasks"]["one"].update(approval=True),
                       lambda value: value["tasks"]["one"]["task"].update(task_id="forged")):
            invalid = deepcopy(state)
            mutate(invalid)
            with self.assertRaises(ValueError):
                TaskScheduler.restore_state(invalid)
        with self.assertRaises(ValueError):
            replace(self.task(), candidate_from="missing")

    def test_canonical_json_reorders_keys_without_losing_dependency_order(self):
        producer = self.task("z-producer")
        consumer = self.task("a-consumer", index=1, depends_on=("z-producer",))
        state = {"contract": "codeatlas-task-batch/v1", "tasks": {
            task.task_id: TaskScheduler._result(task, "pending") for task in (producer, consumer)}}
        canonical = json.loads(json.dumps(state, sort_keys=True))
        self.assertEqual(list(canonical["tasks"]), ["a-consumer", "z-producer"])
        self.assertEqual(list(TaskScheduler.restore_state(canonical)["tasks"]), ["z-producer", "a-consumer"])
        canonical["tasks"]["z-producer"]["task"]["depends_on"] = ["a-consumer"]
        with self.assertRaises(ValueError):
            TaskScheduler.restore_state(canonical)

    def test_checkpoint_outside_write_scope_blocks_all_consumers(self):
        def bad_checkpoint(task, turn):
            (Path(task.workspace) / "tests/sample.py").write_bytes(b"unapproved change\n")
            self.git("add", "tests/sample.py", cwd=Path(task.workspace))
            return self.checkpoint(task, turn)

        models = self.candidate_models()
        result = self.run_batch(self.scheduler(models, registry_factory=self.controlled,
                               approval_handler=lambda task, preview: True,
                               checkpoint_candidate=bad_checkpoint, prepare_candidate=self.prepare), *self.candidate_tasks())
        self.assertEqual(result["tasks"]["one"]["status"], "failed")
        self.assertEqual(result["tasks"]["two"]["status"], "blocked")
        self.assertEqual(result["tasks"]["three"]["status"], "blocked")
        self.assertEqual(models["two"].requests, [])
        self.assertEqual(models["three"].requests, [])

    def test_chat_runner_sqlite_checkpoint_recovery_without_writer_replay(self):
        with SQLiteStore(self.base / "state", workspace=self.root) as store:
            conversation = ChatConversation(store=store, workspace=self.root)
            conversation.plan = self.plan

            def persist_then_crash(state):
                conversation.save_task_batch(state)
                if state["tasks"]["one"]["status"] == "completed":
                    raise OSError("process stopped after durable checkpoint")

            parent = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
                                plan_state=conversation.plan, on_task_change=persist_then_crash)
            with self.assertRaises(OSError):
                parent.run_tasks(self.candidate_tasks(), parent_task_id="parent", execute_command=self.command,
                                 model_factory=lambda name: self.candidate_models()[name], registry_factory=self.controlled,
                                 accept_result=lambda task, turn: True, approval_handler=lambda task, preview: True,
                                 checkpoint_candidate=self.checkpoint, prepare_candidate=self.prepare)
            recovered = ChatConversation(store=store, workspace=self.root, session_id=conversation.session_id)
            self.assertEqual(recovered.plan.phase, "awaiting_approval")
            models = self.candidate_models()
            parent = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget,
                                plan_state=recovered.plan, task_batch=recovered.task_batch,
                                on_task_change=recovered.save_task_batch)
            result = parent.run_tasks(None, resume=True, parent_task_id="parent", execute_command=self.command,
                                      model_factory=lambda name: models[name], registry_factory=self.controlled,
                                      accept_result=lambda task, turn: True, accept_recovered=lambda task, record: True,
                                      approval_handler=lambda task, preview: True, prepare_candidate=self.prepare)
            self.assertTrue(all(record["status"] == "completed" for record in result["tasks"].values()), result)
            self.assertEqual(models["one"].requests, [])
            saved = store.read_session(recovered.session_id)["session"]["task_batch"]
            self.assertEqual(store.read_session(recovered.session_id)["session"]["plan"]["phase"], "review")
            self.assertEqual({record["candidate_commit"] for record in saved["tasks"].values()},
                             {result["tasks"]["one"]["candidate_commit"]})


if __name__ == "__main__":
    unittest.main()
