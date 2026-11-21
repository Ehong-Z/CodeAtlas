import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from app.tools.filesystem import list_files, read_file


class FilesystemToolTests(unittest.TestCase):
    def test_read_file_returns_lines_and_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = "第一行\n第二行\n第三行\n".encode("utf-8")
            (root / "sample.txt").write_bytes(data)

            result = read_file(root, "sample.txt", start_line=2, max_lines=1)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["content"], "第二行")
            self.assertEqual(result["lines"], [{"line": 2, "text": "第二行"}])
            self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(result["sha256_scope"], "full_file")
            self.assertTrue(result["truncated"])

    def test_read_file_is_bounded_and_handles_utf8_cutoff(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "large.txt").write_text("你好" * 10000, encoding="utf-8")

            result = read_file(root, "large.txt", max_bytes=101)

            self.assertEqual(result["status"], "ok")
            self.assertLessEqual(result["bytes_read"], 101)
            self.assertTrue(result["truncated"])
            self.assertEqual(result["sha256_scope"], "read_prefix")
            result["content"].encode("utf-8")

    def test_read_file_rejects_binary_and_sensitive_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "binary.bin").write_bytes(b"header\x00payload")
            (root / ".env").write_text("TOKEN=hidden", encoding="utf-8")

            binary = read_file(root, "binary.bin")
            secret = read_file(root, ".env")

            self.assertEqual(binary["status"], "denied")
            self.assertEqual(binary["error"]["code"], "binary_file")
            self.assertEqual(secret["status"], "denied")
            self.assertEqual(secret["error"]["code"], "sensitive_path")

    def test_read_file_honors_cancel_and_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample.txt").write_text("content", encoding="utf-8")

            cancelled = read_file(root, "sample.txt", cancelled=lambda: True)
            timed_out = read_file(root, "sample.txt", deadline=0.0)

            self.assertEqual(cancelled["status"], "cancelled")
            self.assertEqual(timed_out["status"], "timeout")

    def test_list_files_has_scan_budget_and_skips_internal_directories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for index in range(6):
                (root / f"file-{index}.txt").write_text(str(index), encoding="utf-8")
            (root / ".codeatlas").mkdir()
            (root / ".codeatlas" / "session.jsonl").write_text("private", encoding="utf-8")

            result = list_files(root, max_entries=2)

            self.assertEqual(result["status"], "ok")
            self.assertEqual(len(result["entries"]), 2)
            self.assertTrue(result["truncated"])
            self.assertLessEqual(result["scanned_entries"], 3)
            self.assertNotIn(".codeatlas", {entry["path"] for entry in result["entries"]})

    def test_list_files_honors_cancel_and_reparse_points(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "file.txt").write_text("content", encoding="utf-8")
            cancelled = list_files(root, cancelled=lambda: True)
            self.assertEqual(cancelled["status"], "cancelled")

            outside = Path(directory).parent / f"outside-{os.getpid()}"
            outside.mkdir(exist_ok=True)
            try:
                (outside / "secret.txt").write_text("secret", encoding="utf-8")
                link = root / "link"
                try:
                    link.symlink_to(outside, target_is_directory=True)
                except (OSError, NotImplementedError):
                    self.skipTest("当前 Windows 环境不允许创建符号链接")
                result = list_files(root)
                self.assertEqual(result["status"], "ok")
                self.assertNotIn("link", {entry["path"] for entry in result["entries"]})
            finally:
                for child in outside.glob("*"):
                    child.unlink()
                outside.rmdir()


if __name__ == "__main__":
    unittest.main()
