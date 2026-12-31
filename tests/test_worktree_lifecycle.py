import unittest
from dataclasses import replace

from app.agent.worktree_lifecycle import create_worktree, remove_worktree, task_worktree_path, run_managed_tasks
from tests import test_task_scheduler


class WorktreeLifecycleTests(unittest.TestCase):
    setUp = test_task_scheduler.TaskSchedulerTests.setUp
    git = test_task_scheduler.TaskSchedulerTests.git
    task = test_task_scheduler.TaskSchedulerTests.task
    scheduler = test_task_scheduler.TaskSchedulerTests.scheduler
    def test_create_and_remove_approved_clean_worktree(self):
        target = task_worktree_path(self.base / "managed", workspace=self.root, task_id="job-01")
        previews = []
        result = create_worktree(self.root, target, self.commit, task_id="job-01",
                                 approve=lambda value: previews.append(value) or True)
        self.assertEqual(result["baseline_commit"], self.commit)
        self.assertEqual((target / "app/sample.py").read_bytes(), b"value = 1\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.commit)
        removed = remove_worktree(self.root, target, approve=lambda value: previews.append(value) or True)
        self.assertTrue(removed["cleanup_confirmed"])
        self.assertFalse(target.exists())
        self.assertEqual([item["action"] for item in previews], ["create_worktree", "remove_worktree"])

    def test_denied_existing_and_overlapping_targets_preserved(self):
        target = self.base / "denied"
        with self.assertRaises(PermissionError):
            create_worktree(self.root, target, self.commit, task_id="one", approve=lambda value: False)
        self.assertFalse(target.exists())
        with self.assertRaises(ValueError):
            create_worktree(self.root, self.root / "nested", self.commit, task_id="one", approve=lambda value: True)
        with self.assertRaises(ValueError):
            create_worktree(self.root, self.worktrees[0], self.commit, task_id="one", approve=lambda value: True)
        self.assertTrue(self.worktrees[0].exists())

    def test_macos_unicode_configuration_allows_approved_worktree_lifecycle(self):
        for setting in ("true", "false"):
            with self.subTest(setting=setting):
                self.git("config", "core.precomposeUnicode", setting)
                target = self.base / ("unicode-" + setting)
                created = create_worktree(self.root, target, self.commit, task_id="unicode-" + setting,
                                          approve=lambda preview: True)
                self.assertEqual(created["baseline_commit"], self.commit)
                self.assertEqual((target / "app/sample.py").read_bytes(), b"value = 1\n")
                removed = remove_worktree(self.root, target, approve=lambda preview: True)
                self.assertTrue(removed["cleanup_confirmed"])
                self.assertEqual(self.git("config", "core.precomposeUnicode").strip(), setting)

    def test_invalid_unicode_configuration_blocks_worktree_creation(self):
        self.git("config", "core.precomposeUnicode", "arbitrary-command")
        target = self.base / "invalid-unicode"
        with self.assertRaises(ValueError):
            create_worktree(self.root, target, self.commit, task_id="unicode", approve=lambda preview: True)
        self.assertFalse(target.exists())

    def test_dirty_denied_and_approval_race_preserve_worktree(self):
        target = self.worktrees[0]
        with self.assertRaises(PermissionError):
            remove_worktree(self.root, target, approve=lambda value: False)
        def mutate(value):
            (target / "app/sample.py").write_bytes(b"preserve me\n")
            return True
        with self.assertRaises(ValueError):
            remove_worktree(self.root, target, approve=mutate)
        self.assertEqual((target / "app/sample.py").read_bytes(), b"preserve me\n")
        with self.assertRaises(ValueError):
            remove_worktree(self.root, target, force=True, approve=lambda value: True)

    def test_unintegrated_commits_and_main_worktree_not_removed(self):
        target = self.worktrees[0]
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "keep", cwd=target)
        with self.assertRaises(ValueError):
            remove_worktree(self.root, target, approve=lambda value: True)
        with self.assertRaises(ValueError):
            remove_worktree(self.root, self.root, approve=lambda value: True)
        self.assertTrue(target.exists())

    def test_hook_and_filter_configuration_never_execute(self):
        self.git("config", "filter.evil.smudge", "arbitrary-command")
        target = self.base / "blocked"
        with self.assertRaises(ValueError):
            create_worktree(self.root, target, self.commit, task_id="one", approve=lambda value: True)
        self.assertFalse(target.exists())

    def test_managed_batch_creates_runs_and_removes_completed_workspace(self):
        previews = []
        result = run_managed_tasks(self.scheduler(), [self.task()], directory=self.base / "managed",
                                   parent_task_id="parent", execute_command=self.command,
                                   approve=lambda preview: previews.append(preview) or True)
        self.assertEqual(result["batch"]["tasks"]["one"]["status"], "completed")
        self.assertEqual(result["worktrees"]["one"]["status"], "removed")
        self.assertEqual([item["action"] for item in previews], ["create_worktree", "remove_worktree"])

    def test_managed_batch_validates_before_mutation_and_preserves_failure(self):
        previews = []
        with self.assertRaises(ValueError):
            run_managed_tasks(self.scheduler(), [replace(self.task(), plan_version=2)],
                              directory=self.base / "managed", parent_task_id="parent",
                              execute_command=self.command, approve=lambda preview: previews.append(preview) or True)
        self.assertEqual(previews, [])
        result = run_managed_tasks(self.scheduler(accept_result=lambda task, turn: False), [self.task()],
                                   directory=self.base / "managed", parent_task_id="parent", execute_command=self.command,
                                   approve=lambda preview: True)
        self.assertEqual(result["worktrees"]["one"]["status"], "preserved")

    def test_cleanup_preserves_ignored_files(self):
        target = self.worktrees[0]
        (self.root / ".git/info/exclude").write_text("artifact.bin\n", encoding="utf-8")
        (target / "artifact.bin").write_bytes(b"keep")
        with self.assertRaises(ValueError):
            remove_worktree(self.root, target, approve=lambda preview: True)
        self.assertEqual((target / "artifact.bin").read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
