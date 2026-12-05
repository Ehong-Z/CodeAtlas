import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from app.execution.process import ProcessResult
from app.tools.git_diff import _executable
from app.tools.git_history import conflict_patch_draft, git_conflicts, git_history


class GitHistoryTests(unittest.TestCase):
    """Create object/index fixtures directly; tests never init or commit a repo."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="codeatlas-inspection-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def repository(self):
        if _executable() is None:
            self.skipTest("Git is unavailable")
        marker = self.root / ".git"
        (marker / "objects").mkdir(parents=True)
        (marker / "refs" / "heads").mkdir(parents=True)
        (marker / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
        (marker / "config").write_text("[core]\nrepositoryformatversion = 0\nbare = false\n", encoding="ascii")

    def object(self, kind, body):
        raw = kind.encode("ascii") + b" " + str(len(body)).encode("ascii") + b"\0" + body
        oid = hashlib.sha1(raw).hexdigest()
        folder = self.root / ".git" / "objects" / oid[:2]
        folder.mkdir(exist_ok=True)
        (folder / oid[2:]).write_bytes(zlib.compress(raw))
        return oid

    def commit_object(self, subject, parents=()):
        tree = self.object("tree", b"")
        body = "tree " + tree + "\n" + "".join("parent " + parent + "\n" for parent in parents)
        body += "author Fixture <fixture@example.invalid> 1700000000 +0000\ncommitter Fixture <fixture@example.invalid> 1700000000 +0000\n\n" + subject + "\n"
        oid = self.object("commit", body.encode("utf-8"))
        (self.root / ".git" / "refs" / "heads" / "main").write_text(oid + "\n", encoding="ascii")
        return oid

    def index(self, records):
        content = b"DIRC" + struct.pack("!II", 2, len(records))
        for path, stage, oid in sorted(records):
            name = path.encode("utf-8")
            entry = struct.pack("!10I20sH", 0, 0, 0, 0, 0, 0, 0o100644, 0, 0, 0, bytes.fromhex(oid), (stage << 12) | len(name)) + name + b"\0"
            content += entry + b"\0" * (-len(entry) % 8)
        (self.root / ".git" / "index").write_bytes(content + hashlib.sha1(content).digest())

    def conflict(self, path="ordinary.txt"):
        values = {"base": b"base\n", "ours": b"ours\n", "theirs": b"theirs\n"}
        records = [(path, stage, self.object("blob", values[side])) for stage, side in enumerate(values, start=1)]
        self.index(records)
        (self.root / path).write_text("<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> other\n", encoding="utf-8", newline="\n")

    def test_nonrepository_and_git_file_have_honest_empty_states(self):
        self.assertEqual(git_history(self.root)["error"]["code"], "not_repository")
        (self.root / ".git").write_text("gitdir: external\n", encoding="ascii")
        self.assertEqual(git_history(self.root)["error"]["code"], "unsupported_repository_layout")
        self.assertEqual(git_conflicts(self.root)["status"], "unavailable")

    def test_unborn_head_history_and_no_conflicts(self):
        self.repository()
        result = git_history(self.root)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["commits"], [])
        self.assertEqual(result["empty_reason"], "unborn_head")
        result = git_conflicts(self.root)
        self.assertEqual(result["files"], [])
        self.assertEqual(result["empty_reason"], "no_conflicts")

    def test_history_reports_head_parents_and_bounds(self):
        self.repository()
        first = self.commit_object("first")
        second = self.commit_object("second", [first])
        head = self.commit_object("merge", [first, second])
        result = git_history(self.root, limit=2)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["head"], head)
        self.assertEqual(result["commits"][0]["parents"], [first, second])
        self.assertEqual(result["commits"][0]["subject"], "merge")
        self.assertEqual(len(result["commits"]), 2)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["source"], "git_head_history")
        self.assertIn("observed_at", result)

    def test_conflict_stages_and_draft_leave_index_and_file_unchanged(self):
        self.repository()
        self.conflict()
        before_index = (self.root / ".git" / "index").read_bytes()
        before_file = (self.root / "ordinary.txt").read_bytes()
        listing = git_conflicts(self.root)
        self.assertEqual(listing["status"], "ok", listing)
        self.assertEqual(set(listing["files"][0]["available_sides"]), {"base", "ours", "theirs"})
        self.assertNotIn("content", json.dumps(listing))
        detail = git_conflicts(self.root, "ordinary.txt")
        self.assertEqual(detail["files"][0]["stages"]["base"]["content"], "base\n")
        drafted = conflict_patch_draft(self.root, "ordinary.txt", "theirs")
        self.assertEqual(drafted["status"], "draft", drafted)
        self.assertEqual(drafted["patch"]["changes"][0]["content"], "theirs\n")
        self.assertEqual(drafted["patch"]["changes"][0]["base_sha256"], hashlib.sha256(before_file).hexdigest())
        self.assertIn("-<<<<<<< HEAD", drafted["diff"])
        self.assertIn("->>>>>>> other", drafted["diff"])
        self.assertEqual((self.root / ".git" / "index").read_bytes(), before_index)
        self.assertEqual((self.root / "ordinary.txt").read_bytes(), before_file)

    def test_sensitive_and_traversal_conflict_paths_are_denied(self):
        self.repository()
        self.conflict(".env")
        with patch("app.tools.git_history.run_bounded_process") as run:
            result = git_conflicts(self.root, "../outside.txt")
        self.assertEqual(result["status"], "denied")
        run.assert_not_called()
        result = git_conflicts(self.root)
        self.assertEqual(result["error"]["code"], "sensitive_tracked_path")
        self.assertNotIn("ours", json.dumps(result))
        self.assertEqual(git_conflicts(self.root, ".env")["error"]["code"], "sensitive_path")

    def test_large_and_binary_conflicts_do_not_return_contents(self):
        self.repository()
        large = self.object("blob", b"large body" * 1000)
        binary = self.object("blob", b"private\0body")
        self.index([("ordinary.txt", 2, large), ("ordinary.txt", 3, binary)])
        (self.root / "ordinary.txt").write_text("working\n", encoding="ascii")
        result = git_conflicts(self.root, "ordinary.txt", max_bytes=100)
        stages = result["files"][0]["stages"]
        self.assertEqual(stages["ours"]["status"], "budget_exhausted")
        self.assertEqual(stages["theirs"]["error"]["code"], "binary_file")
        self.assertTrue(result["truncated"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(conflict_patch_draft(self.root, "ordinary.txt", "base")["error"]["code"], "conflict_stage_missing")

    def test_malicious_configs_and_environment_are_excluded(self):
        self.repository()
        self.commit_object("safe history")
        self.conflict()
        marker = self.root / "ran.txt"
        dangerous = 'echo unexpected > "' + marker.as_posix() + '"'
        config = self.root / ".git" / "config"
        config.write_text('[core]\nrepositoryformatversion = 0\nfsmonitor = ' + dangerous + '\npager = ' + dangerous + '\n[diff "fixture"]\ncommand = ' + dangerous + '\n[filter "fixture"]\nprocess = ' + dangerous + '\n[include]\npath = external-private-config\n', encoding="utf-8")
        original_config = config.read_bytes()
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": dangerous, "GIT_EXTERNAL_DIFF": dangerous}):
            self.assertEqual(git_history(self.root)["status"], "ok")
            self.assertEqual(git_conflicts(self.root, "ordinary.txt")["status"], "ok")
        self.assertFalse(marker.exists())
        self.assertEqual(config.read_bytes(), original_config)

    def test_alternates_and_untrusted_executable_are_rejected(self):
        self.repository()
        info = self.root / ".git" / "objects" / "info"
        info.mkdir()
        (info / "alternates").write_text("external-private-store\n", encoding="ascii")
        with patch("app.tools.git_history.run_bounded_process") as run:
            self.assertEqual(git_history(self.root)["status"], "unavailable")
        run.assert_not_called()
        with patch("app.tools.git_history._executable", return_value=str(self.root / "git.exe")):
            self.assertEqual(git_history(self.root)["error"]["code"], "untrusted_git_executable")

    def test_invalid_metadata_diagnostics_and_budgets_are_structured(self):
        self.repository()
        self.commit_object("first")
        with patch("app.tools.git_history.run_bounded_process", return_value=ProcessResult(0, b"warning: polluted output\n")):
            result = git_history(self.root)
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("polluted", json.dumps(result))
        for limit in (0, 101, True):
            self.assertEqual(git_history(self.root, limit=limit)["status"], "denied")
        self.assertEqual(git_history(self.root, cancelled=lambda: True)["status"], "cancelled")
        self.assertEqual(git_history(self.root, timeout_seconds=float("nan"))["status"], "denied")
        self.assertEqual(conflict_patch_draft(self.root, "ordinary.txt", "invalid")["status"], "denied")

    def test_conflict_draft_cancellation_never_reads_or_writes_content(self):
        self.repository()
        self.conflict()
        before_index = (self.root / ".git" / "index").read_bytes()
        before_file = (self.root / "ordinary.txt").read_bytes()
        with patch("app.tools.git_history.run_bounded_process") as process:
            result = conflict_patch_draft(self.root, "ordinary.txt", "ours", cancelled=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        process.assert_not_called()
        self.assertEqual((self.root / ".git" / "index").read_bytes(), before_index)
        self.assertEqual((self.root / "ordinary.txt").read_bytes(), before_file)

    def test_cancellation_after_metadata_preparation_does_not_spawn(self):
        self.repository()
        from app.tools.git_history import _prepare_metadata
        cancelled = [False]

        def prepare_then_cancel(*args):
            result = _prepare_metadata(*args)
            cancelled[0] = True
            return result

        with patch("app.tools.git_history._prepare_metadata", side_effect=prepare_then_cancel), patch("app.tools.git_history.run_bounded_process") as process:
            result = git_history(self.root, cancelled=lambda: cancelled[0])
        self.assertEqual(result["status"], "cancelled")
        process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
