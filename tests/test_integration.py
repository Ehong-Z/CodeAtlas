from dataclasses import replace
import unittest
from unittest.mock import patch

from app.agent.integration import checkpoint_candidate, prepare_candidate, integrate_candidate
from app.agent.chat import ChatRunner
from app.execution.snapshot import capture_snapshot
from tests.fake_model import FakeModel
from tests import test_task_scheduler


class IntegrationTests(unittest.TestCase):
    setUp = test_task_scheduler.TaskSchedulerTests.setUp
    git = test_task_scheduler.TaskSchedulerTests.git
    task = test_task_scheduler.TaskSchedulerTests.task
    patch_response = test_task_scheduler.TaskSchedulerTests.patch_response
    controlled = test_task_scheduler.TaskSchedulerTests.controlled
    candidate_tasks = test_task_scheduler.TaskSchedulerTests.candidate_tasks
    candidate_models = test_task_scheduler.TaskSchedulerTests.candidate_models

    def writer(self):
        return self.task(role="code", tools=("propose_patch",), write_paths=("app/sample.py",))


    def checkpoint(self, approve=lambda preview: True):
        (self.worktrees[0] / "app/sample.py").write_bytes(b"value = 2\n")
        return checkpoint_candidate(self.root, self.writer(), approve=approve)

    def batch(self):
        candidate = self.checkpoint()
        tasks = [self.writer()]
        for index, role in enumerate(("test", "review"), 1):
            task = replace(self.task(role, index=index, role=role, depends_on=("one",), candidate=candidate), candidate_from="one")
            prepare_candidate(self.root, task, approve=lambda preview: True)
            tasks.append(task)
        return {"tasks": {task.task_id: {"task": task.export(), "status": "completed",
                                        "candidate_commit": candidate,
                                        "snapshot_sha256": capture_snapshot(task.workspace, list(task.read_paths)).fingerprint}
                          for task in tasks}}

    def integrate(self, batch, **options):
        defaults = dict(writer_id="one", target=self.base / "integration", approve=lambda preview: True,
                        accept_evidence=lambda task, record: True, validate=lambda target, candidate: True,
                        on_state=lambda state: None)
        defaults.update(options)
        return integrate_candidate(self.root, batch, **defaults)

    def test_checkpoint_commits_scope_only_and_preserves_main(self):
        candidate = self.checkpoint()
        self.assertNotEqual(candidate, self.commit)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertEqual(self.git("diff", "--name-only", self.commit, candidate).strip(), "app/sample.py")

    def test_candidate_handoff_retry_reapproves_without_replaying_merge(self):
        from app.agent.integration import _git
        candidate = self.checkpoint()
        task = self.task("test", index=1, role="test", candidate=candidate)
        prepare_candidate(self.root, task, approve=lambda preview: True)
        approvals = []
        with patch("app.agent.integration._git", wraps=_git) as git:
            prepare_candidate(self.root, task, approve=lambda preview: approvals.append(preview) or True)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["candidate_commit"], candidate)
        self.assertFalse(any("merge" in call.args[2:] for call in git.call_args_list))
        with self.assertRaises(PermissionError):
            prepare_candidate(self.root, task, approve=lambda preview: False)
        (self.worktrees[1] / "app/sample.py").write_bytes(b"dirty\n")
        with self.assertRaisesRegex(ValueError, "clean"):
            prepare_candidate(self.root, task, approve=lambda preview: self.fail("dirty retry requested approval"))

    def test_candidate_handoff_retry_rejects_changes_during_approval(self):
        candidate = self.checkpoint()
        task = self.task("test", index=1, role="test", candidate=candidate)
        prepare_candidate(self.root, task, approve=lambda preview: True)
        def mutate(preview):
            (self.worktrees[1] / "app/sample.py").write_bytes(b"preserve\n")
            return True
        with self.assertRaisesRegex(ValueError, "clean"):
            prepare_candidate(self.root, task, approve=mutate)
        self.assertEqual((self.worktrees[1] / "app/sample.py").read_bytes(), b"preserve\n")

    def test_checkpoint_denial_race_scope_and_staged_changes(self):
        with self.assertRaises(PermissionError):
            self.checkpoint(lambda preview: False)
        def mutate(preview):
            (self.worktrees[0] / "app/sample.py").write_bytes(b"value = 3\n")
            return True
        with self.assertRaises(ValueError):
            self.checkpoint(mutate)
        (self.worktrees[0] / "tests/sample.py").write_bytes(b"outside\n")
        with self.assertRaises(ValueError):
            self.checkpoint()
        self.git("add", "tests/sample.py", cwd=self.worktrees[0])
        with self.assertRaises(ValueError):
            self.checkpoint()
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktrees[0]).strip(), self.commit)

    def test_success_validates_isolation_before_main_confirmation(self):
        batch = self.batch()
        states = []
        def validate(target, candidate):
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
            self.assertEqual(self.git("rev-parse", "HEAD", cwd=target).strip(), candidate)
            return True
        result = self.integrate(batch, validate=validate, on_state=lambda state: states.append(state["status"]))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), result["candidate_commit"])
        self.assertEqual(states, ["creating", "integrating", "validating", "awaiting_approval", "applying", "completed"])
        self.assertTrue((self.base / "integration").exists())
        with self.assertRaises(ValueError):
            self.integrate(batch)

    def test_wrong_candidate_missing_review_and_changed_evidence_block(self):
        batch = self.batch()
        batch["tasks"]["review"]["candidate_commit"] = self.commit
        with self.assertRaises(ValueError):
            self.integrate(batch)
        batch["tasks"]["review"]["candidate_commit"] = batch["tasks"]["one"]["candidate_commit"]
        (self.worktrees[1] / "app/sample.py").write_bytes(b"changed\n")
        with self.assertRaises(ValueError):
            self.integrate(batch)
        self.assertFalse((self.base / "integration").exists())

    def test_validation_failure_and_denial_preserve_candidate_without_main_update(self):
        batch = self.batch()
        with self.assertRaises(ValueError):
            self.integrate(batch, validate=lambda target, candidate: False)
        with self.assertRaises(PermissionError):
            self.integrate(batch, target=self.base / "denied", approve=lambda preview: preview["action"] != "integrate_candidate")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertTrue((self.base / "integration").exists())
        self.assertTrue((self.base / "denied").exists())

    def test_dirty_main_and_approval_drift_preserved(self):
        batch = self.batch()
        def mutate(preview):
            if preview["action"] == "integrate_candidate":
                (self.root / "docs/sample.py").write_bytes(b"user change\n")
            return True
        with self.assertRaises(ValueError):
            self.integrate(batch, approve=mutate)
        self.assertEqual((self.root / "docs/sample.py").read_bytes(), b"user change\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)

    def test_persistence_failure_before_mutation_blocks_creation(self):
        batch = self.batch()
        def fail(state):
            raise OSError("disk full")
        with self.assertRaises(OSError):
            self.integrate(batch, on_state=fail)
        self.assertFalse((self.base / "integration").exists())

    def test_new_file_content_is_approved_and_committed(self):
        task = replace(self.writer(), write_paths=("app",))
        (self.worktrees[0] / "app/new.py").write_bytes(b"value = 3\n")
        previews = []
        candidate = checkpoint_candidate(self.root, task, approve=lambda preview: previews.append(preview) or True)
        self.assertEqual(previews[0]["new_files"], {"app/new.py": "value = 3\n"})
        self.assertEqual(self.git("show", candidate + ":app/new.py"), "value = 3\n")

    def test_consumer_denial_preserves_baseline(self):
        candidate = self.checkpoint()
        task = self.task("test", index=1, role="test", candidate=candidate)
        with self.assertRaises(PermissionError):
            prepare_candidate(self.root, task, approve=lambda preview: False)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktrees[1]).strip(), self.commit)

    def test_persistence_callback_drift_blocks_main_mutation(self):
        batch = self.batch()
        def mutate(state):
            if state["status"] == "applying":
                (self.root / "docs/sample.py").write_bytes(b"preserve\n")
        with self.assertRaises(ValueError):
            self.integrate(batch, on_state=mutate)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertEqual((self.root / "docs/sample.py").read_bytes(), b"preserve\n")

    def test_validation_changes_cannot_reuse_candidate_evidence(self):
        batch = self.batch()
        def mutate(target, candidate):
            (target / "app/sample.py").write_bytes(b"unreviewed\n")
            return True
        with self.assertRaises(ValueError):
            self.integrate(batch, validate=mutate)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)

    def test_baseline_drift_blocks_integration_before_creation(self):
        batch = self.batch()
        self.git("commit", "--allow-empty", "-m", "user commit")
        head = self.git("rev-parse", "HEAD").strip()
        with self.assertRaises(ValueError):
            self.integrate(batch)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), head)
        self.assertFalse((self.base / "integration").exists())

    def test_chat_runner_automatic_candidate_callbacks(self):
        parent = ChatRunner(model=FakeModel([]), workspace=self.root, spec=self.host_budget, plan_state=self.plan)
        models = self.candidate_models()
        approvals = []
        batch = parent.run_tasks(self.candidate_tasks(), parent_task_id="parent", execute_command=self.command,
                                 model_factory=lambda name: models[name], registry_factory=self.controlled,
                                 accept_result=lambda task, turn: bool(turn.answer),
                                 approval_handler=lambda task, preview: True,
                                 candidate_approval=lambda preview: approvals.append(preview["action"]) or True)
        self.assertTrue(all(record["status"] == "completed" for record in batch["tasks"].values()), batch)
        self.assertEqual(approvals.count("checkpoint_candidate"), 1)
        self.assertEqual(approvals.count("prepare_candidate"), 2)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)

    def test_unrelated_ignored_main_files_survive_integration(self):
        batch = self.batch()
        (self.root / ".git/info/exclude").write_text(".venv/\n", encoding="utf-8")
        (self.root / ".venv").mkdir()
        (self.root / ".venv/keep.txt").write_bytes(b"keep\n")
        result = self.integrate(batch)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((self.root / ".venv/keep.txt").read_bytes(), b"keep\n")

    def test_candidate_cannot_overwrite_ignored_main_file(self):
        writer = replace(self.writer(), write_paths=("app",))
        (self.worktrees[0] / "app/new.py").write_bytes(b"candidate\n")
        with patch.object(self, "writer", return_value=writer):
            batch = self.batch()
        (self.root / ".git/info/exclude").write_text("app/new.py\n", encoding="utf-8")
        (self.root / "app/new.py").write_bytes(b"user data\n")
        with self.assertRaises(ValueError):
            self.integrate(batch)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        self.assertEqual((self.root / "app/new.py").read_bytes(), b"user data\n")


if __name__ == "__main__":
    unittest.main()
