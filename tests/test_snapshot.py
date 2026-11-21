import hashlib
import io
import os
from pathlib import Path
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

from app.execution.snapshot import SnapshotError, capture_snapshot


class SnapshotTests(unittest.TestCase):
    def test_capture_is_deterministic_and_archive_uses_cached_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src" / "main.py").write_bytes(b"print('hello')\n")
            (root / "tests").mkdir()
            first = capture_snapshot(root, ["src", "tests"])
            second = capture_snapshot(root, ["tests", "src"])
            self.assertEqual(first.fingerprint, second.fingerprint)
            manifest = first.manifest()
            self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256(b"print('hello')\n").hexdigest())
            self.assertIn("tests", manifest["directories"])
            manifest["files"][0]["path"] = "mutated"
            self.assertEqual(first.manifest()["files"][0]["path"], "src/main.py")
            (root / "src" / "main.py").write_bytes(b"changed")
            self.assertNotEqual(first.fingerprint, capture_snapshot(root, ["src", "tests"]).fingerprint)
            with tarfile.open(fileobj=io.BytesIO(first.as_tar())) as archive:
                self.assertEqual(archive.extractfile("workspace/src/main.py").read(), b"print('hello')\n")
                self.assertTrue(archive.getmember("workspace/tests").isdir())
                self.assertTrue(all(member.name == "workspace" or member.name.startswith("workspace/") for member in archive.getmembers()))
                self.assertTrue(all(member.uid == member.gid == member.mtime == 0 for member in archive.getmembers()))
            self.assertEqual(first.as_tar(), first.as_tar())

    def test_explicit_file_does_not_copy_siblings_and_adds_parent_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / "src" / "one.py").write_text("one", encoding="utf-8")
            (root / "src" / "two.py").write_text("two", encoding="utf-8")
            snapshot = capture_snapshot(root, ["src/one.py", "src/one.py"])
            self.assertEqual([item["path"] for item in snapshot.manifest()["files"]], ["src/one.py"])
            self.assertIn("src", snapshot.manifest()["directories"])

    def test_invalid_and_sensitive_selected_paths_are_denied(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "__pycache__").mkdir()
            for paths in ([], [".."], [str(root)], ["file:stream"], [".env"], [".git"], ["__pycache__"], ["a"] * 33, "a"):
                with self.subTest(paths=paths), self.assertRaises(SnapshotError):
                    capture_snapshot(root, paths)

    def test_sensitive_descendant_is_rejected_before_content_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "secret.txt").write_text("fixture", encoding="utf-8")
            with patch("app.execution.snapshot.os.open") as opening:
                with self.assertRaises(SnapshotError) as raised:
                    capture_snapshot(root, ["."])
            self.assertEqual(raised.exception.code, "sensitive_path")
            opening.assert_not_called()

    def test_internal_metadata_and_cache_directories_are_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (".git", "__pycache__", ".codeatlas", ".coding-agent", ".migration-backups"):
                (root / name).mkdir()
                (root / name / "private.txt").write_text("fixture", encoding="utf-8")
            (root / "README.md").write_text("hello", encoding="utf-8")
            manifest = capture_snapshot(root, ["."]).manifest()
            self.assertEqual([item["path"] for item in manifest["files"]], ["README.md"])
            self.assertEqual(manifest["directories"], ["."])

    def test_symlink_descendant_is_rejected_when_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "original.py").write_text("fixture", encoding="utf-8")
            try:
                (root / "linked.py").symlink_to(root / "original.py")
            except (OSError, NotImplementedError):
                self.skipTest("当前环境不支持创建符号链接")
            with self.assertRaises(SnapshotError) as raised:
                capture_snapshot(root, ["."])
            self.assertEqual(raised.exception.code, "reparse_point")

    def test_hard_link_is_rejected_when_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "original.py"
            original.write_text("fixture", encoding="utf-8")
            try:
                os.link(original, root / "linked.py")
            except (OSError, NotImplementedError):
                self.skipTest("当前环境不支持创建硬链接")
            with self.assertRaises(SnapshotError) as raised:
                capture_snapshot(root, ["original.py"])
            self.assertEqual(raised.exception.code, "hard_link")

    def test_file_and_total_byte_limits_fail_without_partial_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "one.txt").write_bytes(b"1234")
            (root / "two.txt").write_bytes(b"5678")
            for limits in ({"MAX_FILE_BYTES": 3}, {"MAX_TOTAL_BYTES": 7}, {"MAX_FILES": 1}):
                with self.subTest(limits=limits), patch.multiple("app.execution.snapshot", **limits), self.assertRaises(SnapshotError):
                    capture_snapshot(root, ["."])

    def test_scan_depth_and_manifest_limits_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "nested").mkdir()
            (root / "nested" / "one.txt").write_text("one", encoding="utf-8")
            for limits in ({"MAX_SCAN_ENTRIES": 1}, {"MAX_PATH_DEPTH": 1}, {"MAX_MANIFEST_BYTES": 10}):
                with self.subTest(limits=limits), patch.multiple("app.execution.snapshot", **limits), self.assertRaises(SnapshotError):
                    capture_snapshot(root, ["."])

    def test_cancel_and_deadline_stop_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            for options, code in (({"cancelled": lambda: True}, "cancelled"), ({"deadline": time.monotonic() - 1}, "timeout")):
                with self.subTest(code=code), self.assertRaises(SnapshotError) as raised:
                    capture_snapshot(directory, ["."], **options)
                self.assertEqual(raised.exception.code, code)
            calls = {"count": 0}

            def cancelled():
                calls["count"] += 1
                return calls["count"] > 4

            Path(directory, "large.txt").write_bytes(b"x" * 1000)
            with self.assertRaises(SnapshotError) as raised:
                capture_snapshot(directory, ["large.txt"], cancelled=cancelled)
            self.assertEqual(raised.exception.code, "cancelled")

    def test_nonfinite_deadlines_and_noncallable_cancellation_are_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            for deadline in (float("nan"), float("inf"), True, "tomorrow"):
                with self.subTest(deadline=deadline), self.assertRaises(SnapshotError):
                    capture_snapshot(directory, ["."], deadline=deadline)
            with self.assertRaises(SnapshotError):
                capture_snapshot(directory, ["."], cancelled=True)

    def test_file_identity_change_during_read_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "one.txt"
            target.write_text("one", encoding="utf-8")
            original = os.fstat
            calls = {"count": 0}

            def changed_fstat(descriptor):
                calls["count"] += 1
                if calls["count"] == 2:
                    target.write_text("changed content", encoding="utf-8")
                return original(descriptor)

            with patch("app.execution.snapshot.os.fstat", side_effect=changed_fstat), self.assertRaises(SnapshotError) as raised:
                capture_snapshot(root, ["one.txt"])
            self.assertEqual(raised.exception.code, "workspace_changed")


if __name__ == "__main__":
    unittest.main()
