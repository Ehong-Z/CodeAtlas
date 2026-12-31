import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app.tools.git import discover_repository, git_status


class GitToolTests(unittest.TestCase):
    def setUp(self):
        self.environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        self.environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

    def metadata(self, root):
        marker = root / ".git"
        marker.mkdir()
        (marker / "objects").mkdir()
        (marker / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")

    @contextmanager
    def python_git(self, source):
        original_popen = subprocess.Popen
        commands = []
        processes = []

        def launch(command, **options):
            commands.append(command)
            process = original_popen([sys.executable, "-u", "-c", source], **options)
            processes.append(process)
            return process

        with patch("app.tools.git.subprocess.Popen", side_effect=launch):
            try:
                yield commands, processes
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=2)

    def test_non_repository_is_structured_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            result = discover_repository(Path(directory))
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["error"]["code"], "not_repository")
            self.assertEqual(git_status(Path(directory))["status"], "unavailable")

    def test_parent_repository_is_not_used(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            (parent / ".git").mkdir()
            child = parent / "child"
            child.mkdir()
            result = discover_repository(child)
            self.assertEqual(result["status"], "unavailable")

    def test_cancelled_git_does_not_spawn_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            with patch("app.tools.git.subprocess.Popen") as popen:
                result = git_status(root, cancelled=lambda: True)
            self.assertEqual(result["status"], "cancelled")
            popen.assert_not_called()

    def test_git_process_is_bound_to_authorized_repository(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            self.metadata(root)
            with self.python_git("import sys; sys.stdout.buffer.write(b'## main\\0?? README.md\\0')") as (commands, processes):
                result = git_status(root)
            self.assertEqual(result["status"], "ok")
            self.assertIn("README.md", result["porcelain"])
            self.assertNotIn(f"--git-dir={root / '.git'}", commands[0])
            self.assertTrue(any(argument.startswith("--git-dir=") for argument in commands[0]))
            self.assertIn(f"--work-tree={root}", commands[0])
            self.assertIn("-z", commands[0])
            self.assertEqual(processes[0].returncode, 0)

    def test_output_limit_stops_large_running_process(self):
        source = "import sys, time; sys.stdout.buffer.write(b'?? ordinary.txt\\0' * 131072); sys.stdout.buffer.flush(); time.sleep(10)"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            started = time.monotonic()
            with self.python_git(source) as (_, processes):
                result = git_status(root, timeout_seconds=3)
                self.assertIsNotNone(processes[0].poll())
            self.assertLess(time.monotonic() - started, 2.5)
            self.assertEqual(result["status"], "ok")
            self.assertTrue(result["truncated"])
            self.assertLessEqual(len(result["porcelain"]), 20000)
            self.assertNotIn("\0", result["porcelain"])

    def test_cancelled_running_process_is_reaped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            started = time.monotonic()
            with self.python_git("import time; time.sleep(10)") as (_, processes):
                result = git_status(root, cancelled=lambda: bool(processes))
                self.assertIsNotNone(processes[0].poll())
            self.assertEqual(result["status"], "cancelled")
            self.assertLess(time.monotonic() - started, 2.5)

    def test_timeout_reaps_running_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            started = time.monotonic()
            with self.python_git("import time; time.sleep(10)") as (_, processes):
                result = git_status(root, timeout_seconds=0.1)
                self.assertIsNotNone(processes[0].poll())
            self.assertEqual(result["error"]["code"], "timeout")
            self.assertLess(time.monotonic() - started, 2.5)

    def test_deadline_interrupts_running_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            started = time.monotonic()
            with self.python_git("import time; time.sleep(10)") as (_, processes):
                with patch("app.tools.git.time") as clock:
                    clock.monotonic.side_effect = lambda: started + (1 if processes else 0)
                    result = git_status(root, timeout_seconds=3, deadline=started + 0.1)
                self.assertEqual(len(processes), 1)
                self.assertIsNotNone(processes[0].poll())
            self.assertEqual(result["error"]["code"], "timeout")
            self.assertLess(time.monotonic() - started, 2.5)

    def test_expired_deadline_does_not_spawn_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            with patch("app.tools.git.subprocess.Popen") as popen:
                result = git_status(root, timeout_seconds=3, deadline=time.monotonic() - 1)
            self.assertEqual(result["error"]["code"], "timeout")
            popen.assert_not_called()

    def test_nonfinite_timeout_is_rejected_before_spawning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            for timeout in (float("nan"), float("inf"), -float("inf")):
                with self.subTest(timeout=timeout), patch("app.tools.git.subprocess.Popen") as popen:
                    result = git_status(root, timeout_seconds=timeout)
                self.assertEqual(result["error"]["code"], "invalid_timeout")
                popen.assert_not_called()

    def test_sensitive_rename_paths_and_special_filenames(self):
        output = (
            b"## main\0"
            b"R  README.md\0secrets.txt\0"
            b"R  .env\0ordinary.txt\0"
            b"?? secret note.txt\0"
            b"?? notes/secret\nreport.txt\0"
            b"?? ordinary note.txt\0"
            b'?? quotation"mark.txt\0'
            b"?? line\nbreak.txt\0"
            + "?? 中文笔记.md\0".encode("utf-8")
        )
        source = f"import sys; sys.stdout.buffer.write({output!r})"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.metadata(root)
            with self.python_git(source):
                result = git_status(root)
            self.assertEqual(result["status"], "ok")
            self.assertNotIn("secrets.txt", result["porcelain"])
            self.assertNotIn("README.md", result["porcelain"])
            self.assertNotIn(".env", result["porcelain"])
            self.assertNotIn("ordinary.txt", result["porcelain"])
            self.assertNotIn("secret", result["porcelain"])
            self.assertIn("ordinary note.txt", result["porcelain"])
            self.assertIn("quotation", result["porcelain"])
            self.assertIn("break.txt", result["porcelain"])
            self.assertIn("中文笔记.md", result["porcelain"])
            self.assertFalse(result["truncated"])

    def test_real_git_reports_safe_paths(self):
        executable = shutil.which("git")
        if executable is None:
            self.skipTest("Git executable is unavailable.")
        original_popen = subprocess.Popen

        def launch(command, **options):
            return original_popen([executable, *command[1:]], **options)

        with tempfile.TemporaryDirectory(prefix=".codeatlas-git-test-", dir=Path(__file__).resolve().parent) as directory:
            root = Path(directory)
            subprocess.run([executable, "init", "--quiet", str(root)], env=self.environment, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
            (root / "README.md").write_text("project\n", encoding="utf-8")
            (root / "secret note.txt").write_text("private\n", encoding="utf-8")
            (root / "中文 笔记.md").write_text("文档\n", encoding="utf-8")
            with patch("app.tools.git.subprocess.Popen", side_effect=launch):
                result = git_status(root)
            self.assertEqual(result["status"], "ok")
            self.assertIn("README.md", result["porcelain"])
            self.assertIn("中文 笔记.md", result["porcelain"])
            self.assertNotIn("secret", result["porcelain"])
            self.assertFalse(result["truncated"])

    def test_repository_clean_and_process_filters_are_not_executed(self):
        executable = shutil.which("git") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe")
        if not Path(executable).is_file():
            self.skipTest("Git executable is unavailable.")
        for driver in ("clean", "process"):
            with self.subTest(driver=driver), tempfile.TemporaryDirectory(prefix=".codeatlas-git-test-", dir=Path(__file__).resolve().parent) as directory:
                root = Path(directory)

                def command(*arguments):
                    return subprocess.run([executable, "-C", str(root), *arguments], env=self.environment, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)

                command("init", "--quiet")
                target = root / "ordinary.txt"
                target.write_text("before\n", encoding="utf-8")
                command("add", "ordinary.txt")
                command("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false", "commit", "--no-verify", "--quiet", "-m", "fixture")
                target.write_text("after content\n", encoding="utf-8")
                marker = root / "filter-ran.txt"
                command("config", f"filter.fixture.{driver}", f'echo unexpected > "{marker.as_posix()}"')
                (root / ".gitattributes").write_text("*.txt filter=fixture\n", encoding="utf-8")
                index_before = (root / ".git" / "index").read_bytes()
                result = git_status(root)
                self.assertEqual(result["status"], "ok", result)
                self.assertIn("ordinary.txt", result["porcelain"])
                self.assertFalse(marker.exists())
                self.assertEqual((root / ".git" / "index").read_bytes(), index_before)


if __name__ == "__main__":
    unittest.main()
