import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from app.execution.process import ProcessResult
from app.tools.git_diff import git_diff


class GitDiffTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix=".codeatlas-git-test-", dir=Path(__file__).resolve().parent)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        self.environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        self.executable = shutil.which("git") or str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe")

    def command(self, *arguments):
        return subprocess.run([self.executable, "-C", str(self.root), *arguments], env=self.environment, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)

    def repository(self):
        if not Path(self.executable).is_file():
            self.skipTest("需要已安装的 Git。")
        self.command("init", "--quiet")

    def commit(self):
        self.command("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false", "commit", "--no-verify", "--quiet", "-m", "fixture")

    def test_non_repository_and_parent_repository_are_unavailable(self):
        self.assertEqual(git_diff(self.root)["status"], "unavailable")
        (self.root / ".git").mkdir()
        child = self.root / "child"
        child.mkdir()
        self.assertEqual(git_diff(child)["error"]["code"], "not_repository")

    def test_real_staged_unstaged_and_untracked_sources(self):
        self.repository()
        target = self.root / "ordinary.txt"
        target.write_text("staged value\n", encoding="utf-8")
        self.command("add", "ordinary.txt")
        target.write_text("working value\n", encoding="utf-8")
        (self.root / "untracked.txt").write_text("untracked private body", encoding="utf-8")
        (self.root / ".env").write_text("sensitive private body", encoding="utf-8")
        before_index = (self.root / ".git" / "index").read_bytes()
        result = git_diff(self.root)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["source"], "repository_staged_and_unstaged")
        self.assertIn("staged value", result["diff"])
        self.assertIn("working value", result["diff"])
        self.assertEqual(result["untracked_paths"], ["untracked.txt"])
        self.assertNotIn("private body", json.dumps(result))
        self.assertNotIn(".env", json.dumps(result))
        self.assertEqual((self.root / ".git" / "index").read_bytes(), before_index)

    def test_metadata_preserves_safe_line_ending_configuration(self):
        self.repository()
        self.command("config", "core.autocrlf", "true")
        from app.tools.git_diff import _prepare_metadata
        with tempfile.TemporaryDirectory() as directory:
            safe, _ = _prepare_metadata(self.root, directory)
            self.assertIn("autocrlf = true", (safe / "config").read_text(encoding="ascii"))

    def test_metadata_preserves_index_timestamp_and_bytes(self):
        self.repository()
        (self.root / "ordinary.txt").write_text("tracked\n", encoding="utf-8")
        self.command("add", "ordinary.txt")
        original = self.root / ".git/index"
        original_bytes = original.read_bytes()
        timestamp = 1_700_000_000_000_000_000
        os.utime(original, ns=(timestamp, timestamp))
        from app.tools.git_diff import _prepare_metadata
        with tempfile.TemporaryDirectory() as directory:
            safe, _ = _prepare_metadata(self.root, directory)
            self.assertEqual((safe / "index").read_bytes(), original_bytes)
            self.assertEqual((safe / "index").stat().st_mtime_ns, timestamp)
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(original.stat().st_mtime_ns, timestamp)

    def test_sensitive_rename_source_denies_repository_diff(self):
        self.repository()
        (self.root / ".env").write_text("must not disclose\n", encoding="utf-8")
        self.command("add", "-f", ".env")
        self.commit()
        self.command("mv", ".env", "ordinary.txt")
        result = git_diff(self.root)
        self.assertEqual(result, {"status": "denied", "error": {"code": "sensitive_tracked_path"}})
        self.assertNotIn("ordinary.txt", json.dumps(result))
        self.assertNotIn("must not disclose", json.dumps(result))

    def test_safe_rename_reports_deletion_and_addition(self):
        self.repository()
        (self.root / "before.txt").write_text("retained value\n", encoding="utf-8")
        self.command("add", "before.txt")
        self.commit()
        self.command("mv", "before.txt", "after.txt")
        result = git_diff(self.root)
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("-retained value", result["diff"])
        self.assertIn("+retained value", result["diff"])
        self.assertEqual({entry["path"] for entry in result["files"]}, {"before.txt", "after.txt"})

    def test_probe_cancellation_stops_before_diff(self):
        self.repository()
        with patch("app.tools.git_diff.run_bounded_process", return_value=ProcessResult(None, b"", "cancelled")) as run:
            result = git_diff(self.root)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(run.call_count, 1)

    def test_filters_external_diff_pager_and_fsmonitor_are_not_executed(self):
        self.repository()
        target = self.root / "ordinary.txt"
        target.write_text("before\n", encoding="utf-8")
        self.command("add", "ordinary.txt")
        self.commit()
        target.write_text("after\n", encoding="utf-8")
        marker = self.root / "ran.txt"
        dangerous = f'echo unexpected > "{marker.as_posix()}"'
        for key in ("filter.fixture.clean", "filter.fixture.process", "diff.fixture.command", "diff.fixture.textconv", "core.pager", "core.fsmonitor"):
            self.command("config", key, dangerous)
        (self.root / ".gitattributes").write_text("*.txt filter=fixture diff=fixture\n", encoding="utf-8")
        (self.root / ".git" / "info" / "attributes").write_text("*.txt filter=fixture diff=fixture\n", encoding="utf-8")
        result = git_diff(self.root)
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("after", result["diff"])
        self.assertFalse(marker.exists())

    def test_literal_pathspec_does_not_match_another_tracked_path(self):
        self.repository()
        (self.root / "[r]eadme.txt").write_text("bracket body\n", encoding="utf-8")
        (self.root / "readme.txt").write_text("ordinary body\n", encoding="utf-8")
        self.command("add", ".")
        result = git_diff(self.root)
        self.assertEqual(result["status"], "ok", result)
        bracket_fragment = result["diff"].split('[staged] "readme.txt"')[0]
        self.assertIn("bracket body", bracket_fragment)
        self.assertNotIn("ordinary body", bracket_fragment)
        self.assertEqual({entry["path"] for entry in result["files"]}, {"[r]eadme.txt", "readme.txt"})

    def test_sensitive_tracked_path_is_denied_before_content_observation(self):
        self.repository()
        (self.root / ".env").write_text("sensitive before\n", encoding="utf-8")
        self.command("add", "-f", ".env")
        (self.root / ".env").write_text("sensitive after\n", encoding="utf-8")
        (self.root / ".gitattributes").write_text(".env working-tree-encoding=invalid-encoding\n", encoding="utf-8")
        from app.tools.git_diff import run_bounded_process
        with patch("app.tools.git_diff.run_bounded_process", wraps=run_bounded_process) as run:
            result = git_diff(self.root)
        self.assertEqual(result, {"status": "denied", "error": {"code": "sensitive_tracked_path"}})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][-3:], ["ls-files", "--stage", "-z"])
        self.assertNotIn("sensitive before", json.dumps(result))
        self.assertNotIn("sensitive after", json.dumps(result))

    def test_object_alternates_are_denied_before_git_runs(self):
        self.repository()
        for filename in ("alternates", "http-alternates"):
            with self.subTest(filename=filename):
                target = self.root / ".git" / "objects" / "info" / filename
                target.write_text("outside-private-objects\n", encoding="utf-8")
                try:
                    with patch("app.tools.git_diff.run_bounded_process") as run:
                        result = git_diff(self.root)
                    self.assertEqual(result["status"], "unavailable", result)
                    run.assert_not_called()
                finally:
                    target.unlink()

    def test_external_object_store_cannot_disclose_blob(self):
        self.repository()
        with tempfile.TemporaryDirectory(prefix=".codeatlas-git-test-", dir=Path(__file__).resolve().parent) as external_directory:
            external_root = Path(external_directory)
            self.command("-C", str(external_root), "init", "--quiet")
            external_file = external_root / "ordinary.txt"
            external_file.write_text("external private body\n", encoding="utf-8")
            object_id = self.command("-C", str(external_root), "hash-object", "-w", str(external_file)).stdout.decode("ascii").strip()
            alternate = self.root / ".git" / "objects" / "info" / "alternates"
            alternate.write_text(str(external_root / ".git" / "objects") + "\n", encoding="utf-8")
            self.command("update-index", "--add", "--cacheinfo", "100644", object_id, "ordinary.txt")
            result = git_diff(self.root)
        self.assertEqual(result["status"], "unavailable", result)
        self.assertNotIn("external private body", json.dumps(result))

    def test_metadata_diagnostic_pollution_is_an_error(self):
        self.repository()
        with patch("app.tools.git_diff.run_bounded_process", return_value=ProcessResult(0, b"warning: contaminated metadata\n")):
            result = git_diff(self.root)
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("contaminated", json.dumps(result))

    def test_diff_diagnostic_pollution_is_an_error(self):
        self.repository()
        object_id = b"a" * 40
        responses = [
            ProcessResult(0, b"100644 " + object_id + b" 0\tordinary.txt\0"),
            ProcessResult(0, b""),
            ProcessResult(0, object_id + b" blob 5\n"),
            ProcessResult(0, b"diff --git a/ordinary.txt b/ordinary.txt\nwarning: contaminated diff\n"),
        ]
        with patch("app.tools.git_diff.run_bounded_process", side_effect=responses):
            result = git_diff(self.root)
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("contaminated", json.dumps(result))

    def test_invalid_budgets_and_pre_cancel_do_not_spawn(self):
        (self.root / ".git").mkdir()
        with patch("app.tools.git_diff.run_bounded_process") as run:
            for options in ({"max_output_chars": 0}, {"max_output_chars": True}, {"timeout_seconds": float("nan")}, {"deadline": float("inf")}):
                with self.subTest(options=options):
                    self.assertEqual(git_diff(self.root, **options)["status"], "denied")
            self.assertEqual(git_diff(self.root, cancelled=lambda: True)["status"], "cancelled")
        run.assert_not_called()

    def test_deadline_and_output_limits_are_structured(self):
        self.repository()
        self.assertEqual(git_diff(self.root, deadline=time.monotonic() - 1)["error"]["code"], "timeout")
        (self.root / "ordinary.txt").write_text("x" * 10000, encoding="utf-8")
        self.command("add", "ordinary.txt")
        result = git_diff(self.root, max_output_chars=1000)
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertLess(len(json.dumps(result)), 1000)

    def test_mocked_commands_have_safe_flags_and_no_workspace_config(self):
        self.repository()
        (self.root / "ordinary.txt").write_text("safe\n", encoding="utf-8")
        self.command("add", "ordinary.txt")
        self.commit()
        calls = []
        object_id = b"a" * 40
        responses = [
            ProcessResult(0, b"100644 " + object_id + b" 0\tordinary.txt\0"),
            ProcessResult(0, b"100644 blob " + object_id + b"\tordinary.txt\0"),
            ProcessResult(0, b""),
            ProcessResult(0, object_id + b" blob 5\n"),
            ProcessResult(0, b"diff --git a/ordinary.txt b/ordinary.txt\nnew file mode 100644\n--- /dev/null\n+++ b/ordinary.txt\n@@ -0,0 +1 @@\n+safe\n"),
            ProcessResult(0, b""),
        ]

        def execute(command, **options):
            calls.append((command, options))
            return responses.pop(0)

        def callback():
            return False
        deadline = time.monotonic() + 5
        with patch("app.tools.git_diff.run_bounded_process", side_effect=execute):
            result = git_diff(self.root, cancelled=callback, deadline=deadline)
        self.assertEqual(result["status"], "ok", result)
        command, options = calls[4]
        for flag in ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--literal-pathspecs", "--no-pager", "--cached"):
            self.assertIn(flag, command)
        self.assertNotIn(f"--git-dir={self.root / '.git'}", command)
        self.assertEqual(command[-2:], ["--", "ordinary.txt"])
        self.assertIs(options["cancelled"], callback)
        self.assertLessEqual(options["deadline"], deadline)
        self.assertNotIn("HOME", options["environment"])
        self.assertEqual(len(calls), 6)
        self.assertFalse(any("status" in command for command, _ in calls))


if __name__ == "__main__":
    unittest.main()
