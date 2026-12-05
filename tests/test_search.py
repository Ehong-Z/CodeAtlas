import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.tools.search import search_text


class SearchToolTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        (self.root / "src").mkdir()
        (self.root / "src" / "one.txt").write_text("needle here\n", encoding="utf-8")
        (self.root / "src" / "two.txt").write_text("other\nneedle again\n", encoding="utf-8")
        (self.root / "literal.txt").write_text("characters: .* and a+b\n", encoding="utf-8")
        (self.root / ".codeatlas").mkdir()
        (self.root / ".codeatlas" / "hidden.txt").write_text("needle hidden\n", encoding="utf-8")
        (self.root / ".pytest_cache").mkdir()
        (self.root / ".pytest_cache" / "cache.txt").write_text("needle cache\n", encoding="utf-8")
        (self.root / ".env").write_text("needle secret\n", encoding="utf-8")
        (self.root / "binary.bin").write_bytes(b"needle\x00hidden")

    def tearDown(self):
        self.tempdir.cleanup()

    def _search_breadth_first_fixture(self, **options):
        root = self.root / "tree"
        (root / "a" / "deep").mkdir(parents=True)
        (root / "b").mkdir()
        for name in ("a/deep/hit.txt", "b/hit.txt"):
            (root / name).write_text("needle\n", encoding="utf-8")
        scandir = os.scandir
        visited = []

        def ordered_scandir(path):
            # Fix only filesystem enumeration order so FIFO and LIFO differ reliably.
            visited.append(Path(path).relative_to(root).as_posix())
            with scandir(path) as entries:
                iterator = MagicMock()
                iterator.__iter__.return_value = iter(sorted(entries, key=lambda entry: entry.name))
                return iterator

        with patch("app.tools.search.os.scandir", side_effect=ordered_scandir):
            return search_text(root, "needle", **options), visited

    def test_search_preserves_breadth_first_directory_order(self):
        result, visited = self._search_breadth_first_fixture()

        self.assertEqual(result["status"], "ok")
        self.assertEqual([item["path"] for item in result["matches"]], ["b/hit.txt", "a/deep/hit.txt"])
        self.assertEqual(result["files_scanned"], 2)
        self.assertFalse(result["truncated"])
        self.assertEqual(visited, [".", "a", "b", "a/deep"])

    def test_search_file_budget_preserves_breadth_first_result(self):
        result, visited = self._search_breadth_first_fixture(max_files=1)

        self.assertEqual(result["status"], "ok")
        self.assertEqual([item["path"] for item in result["matches"]], ["b/hit.txt"])
        self.assertEqual(result["files_scanned"], 1)
        self.assertTrue(result["truncated"])
        self.assertEqual(visited, [".", "a", "b"])

    def test_search_is_literal_and_skips_sensitive_or_internal_files(self):
        result = search_text(self.root, ".*")

        self.assertEqual(result["status"], "ok")
        self.assertEqual([match["path"] for match in result["matches"]], ["literal.txt"])
        self.assertEqual(result["matches"][0]["column"], 13)

        hidden = search_text(self.root, "needle", path=".codeatlas")
        self.assertEqual(hidden["status"], "denied")
        secret = search_text(self.root, "needle", path=".env")
        self.assertEqual(secret["status"], "denied")

    def test_search_reports_lines_and_respects_result_file_and_output_budgets(self):
        result = search_text(self.root, "needle", path="src")
        self.assertEqual(result["status"], "ok")
        self.assertCountEqual([(item["path"], item["line"]) for item in result["matches"]], [("src/one.txt", 1), ("src/two.txt", 2)])

        limited_results = search_text(self.root, "needle", path="src", max_results=1)
        self.assertEqual(len(limited_results["matches"]), 1)
        self.assertTrue(limited_results["truncated"])

        limited_files = search_text(self.root, "needle", path="src", max_files=1)
        self.assertLessEqual(limited_files["files_scanned"], 1)
        self.assertTrue(limited_files["truncated"])

        limited_output = search_text(self.root, "needle", path="src", max_output_chars=1)
        self.assertEqual(limited_output["matches"], [])
        self.assertTrue(limited_output["truncated"])

    def test_search_skips_binary_and_invalid_utf8(self):
        (self.root / "invalid.bin").write_bytes(b"needle\xff")

        result = search_text(self.root, "needle")
        paths = {item["path"] for item in result["matches"]}

        self.assertEqual(result["status"], "ok")
        self.assertNotIn("binary.bin", paths)
        self.assertNotIn("invalid.bin", paths)
        self.assertNotIn(".codeatlas/hidden.txt", paths)
        self.assertNotIn(".pytest_cache/cache.txt", paths)

    def test_search_honors_cancel_deadline_and_literal_metacharacters(self):
        cancelled = search_text(self.root, "needle", cancelled=lambda: True)
        timed_out = search_text(self.root, "needle", deadline=0.0)
        literal = search_text(self.root, "a+b", path="literal.txt")

        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(timed_out["status"], "timeout")
        self.assertEqual(literal["status"], "ok")
        self.assertEqual(len(literal["matches"]), 1)

    def test_search_skips_reparse_points(self):
        outside = self.root.parent / f"outside-search-{os.getpid()}"
        outside.mkdir(exist_ok=True)
        try:
            (outside / "secret.txt").write_text("needle outside\n", encoding="utf-8")
            link = self.root / "outside-link"
            try:
                link.symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("当前 Windows 环境不允许创建符号链接")
            result = search_text(self.root, "needle")
            self.assertEqual(result["status"], "ok")
            self.assertNotIn("outside-link/secret.txt", {item["path"] for item in result["matches"]})
        finally:
            for child in outside.glob("*"):
                child.unlink()
            outside.rmdir()


if __name__ == "__main__":
    unittest.main()
