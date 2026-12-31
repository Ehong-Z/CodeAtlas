from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from app.agent.spec import AgentSpec
from app.agent.tasks import RoleSpec, TaskSpec
from app.agent.worktree import verify_worktree
from app.execution.process import run_bounded_process
from app.tools.git_diff import _executable


class WorktreeIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = self.base / "main"
        self.root.mkdir()
        self.executable = _executable()
        self.assertIsNotNone(self.executable, "Git required for identity validation")
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "core.autocrlf", "false")
        for directory in ("app", "tests"):
            (self.root / directory).mkdir()
            (self.root / directory / "sample.py").write_bytes(b"value = 1\n")
        self.git("add", ".")
        self.git("commit", "-m", "fixture")
        self.baseline = self.git("rev-parse", "HEAD").strip()
        self.target = self.base / "linked worktree"
        self.git("worktree", "add", "--detach", str(self.target), self.baseline)
        self.task = TaskSpec(
            task_id="inspect", parent_task_id="parent", goal="Verify candidate",
            acceptance=("Identity matches",), depends_on=(),
            role=RoleSpec("explore", "unused-model", ("read_file",), AgentSpec()),
            read_paths=("app", "tests"), write_paths=(), workspace=str(self.target),
            baseline_commit=self.baseline, plan_version=1, plan_digest="a" * 64,
        )

    def git(self, *arguments, cwd=None):
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_TERMINAL_PROMPT="0")
        completed = subprocess.run(
            [self.executable, "-c", f"safe.directory={cwd or self.root}", *arguments],
            cwd=cwd or self.root, env=environment, capture_output=True, check=True, timeout=10,
        )
        return completed.stdout.decode("utf-8")

    def test_clean_linked_worktree_and_explicit_review_candidate(self):
        verify_worktree(self.task, self.root, clean=True)
        review = replace(self.task, role=replace(self.task.role, name="review"),
                         candidate_commit=self.baseline)
        verify_worktree(review, self.root, clean=True)

    def test_dirty_and_untracked_files_are_rejected(self):
        for relative in ("app/sample.py", "app/untracked.py"):
            target = self.target / relative
            target.write_bytes(b"value = 2\n")
            with self.assertRaisesRegex(ValueError, "clean"):
                verify_worktree(self.task, self.root, clean=True)
            if relative.endswith("untracked.py"):
                target.unlink()
            else:
                target.write_bytes(b"value = 1\n")

    def test_private_index_copy_preserves_racy_timestamp(self):
        marker = (self.target / ".git").read_text(encoding="utf-8").strip()
        original = Path(marker.removeprefix("gitdir: ")) / "index"
        original_bytes = original.read_bytes()
        timestamp = 1_700_000_000_000_000_000
        os.utime(original, ns=(timestamp, timestamp))
        observed = []

        def inspect(command, **options):
            directory = next(value.removeprefix("--git-dir=") for value in command if value.startswith("--git-dir="))
            copied = Path(directory) / "index"
            observed.append(copied.stat().st_mtime_ns)
            self.assertEqual(copied.read_bytes(), original_bytes)
            return run_bounded_process(command, **options)

        with patch("app.agent.worktree.run_bounded_process", side_effect=inspect):
            verify_worktree(self.task, self.root, clean=True)
        self.assertTrue(observed)
        self.assertTrue(all(value == timestamp for value in observed))
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(original.stat().st_mtime_ns, timestamp)

    def test_copied_worktree_backlink_is_rejected(self):
        copied = self.base / "copied"
        shutil.copytree(self.target, copied)
        with self.assertRaisesRegex(ValueError, "backlink"):
            verify_worktree(replace(self.task, workspace=str(copied)), self.root)

    def test_foreign_repository_is_rejected(self):
        foreign = self.base / "foreign"
        foreign.mkdir()
        self.git("init", "-b", "main", cwd=foreign)
        with self.assertRaises(ValueError):
            verify_worktree(replace(self.task, workspace=str(foreign)), self.root)

    def test_changed_candidate_or_baseline_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "changed"):
            verify_worktree(replace(self.task, candidate_commit="f" * 40), self.root)
        self.git("commit", "--allow-empty", "-m", "moved")
        with self.assertRaisesRegex(ValueError, "changed"):
            verify_worktree(self.task, self.root)

    def test_write_task_cannot_use_main_worktree(self):
        writer = replace(self.task, workspace=str(self.root), write_paths=("app",),
                         role=RoleSpec("code", "unused-model", ("read_file", "propose_patch"), AgentSpec()))
        with self.assertRaisesRegex(ValueError, "linked worktree"):
            verify_worktree(writer, self.root)

    def test_test_and_review_require_explicit_candidate(self):
        for role in ("test", "review"):
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, "explicit candidate"):
                verify_worktree(replace(self.task, role=replace(self.task.role, name=role)), self.root)

    def test_candidate_changes_must_fit_allowed_paths(self):
        (self.target / "tests/sample.py").write_bytes(b"value = 2\n")
        self.git("add", "tests/sample.py", cwd=self.target)
        self.git("commit", "-m", "candidate", cwd=self.target)
        candidate = self.git("rev-parse", "HEAD", cwd=self.target).strip()
        task = replace(self.task, candidate_commit=candidate)
        with self.assertRaisesRegex(ValueError, "outside task write scope"):
            verify_worktree(task, self.root, clean=True, allowed_changes=("app",))
        verify_worktree(task, self.root, clean=True, allowed_changes=("tests",))

    def test_clean_crlf_file_uses_safe_repository_configuration(self):
        self.git("config", "core.autocrlf", "true")
        (self.target / "app/sample.py").write_bytes(b"value = 1\r\n")
        self.git("add", "app/sample.py", cwd=self.target)
        self.assertEqual(self.git("status", "--porcelain", cwd=self.target), "")
        verify_worktree(self.task, self.root, clean=True)


if __name__ == "__main__":
    unittest.main()
