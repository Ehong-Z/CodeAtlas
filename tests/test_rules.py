import tempfile
from pathlib import Path
import unittest

from app.tools.rules import RuleLoadError, load_project_rules


class RuleLoadingTests(unittest.TestCase):
    def test_loads_root_to_nested_scopes_with_hash_and_untrusted_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "AGENTS.md").write_text("root rule", encoding="utf-8")
            nested = root / "src" / "pkg"
            nested.mkdir(parents=True)
            (root / "src" / "AGENTS.md").write_text("src rule", encoding="utf-8")
            (nested / "AGENTS.md").write_text("nested rule", encoding="utf-8")
            result = load_project_rules(root, "src/pkg")
            self.assertEqual(result["status"], "ok")
            self.assertEqual([rule["scope"] for rule in result["rules"]], [".", "src", "src/pkg"])
            self.assertTrue(all(rule["trusted"] is False for rule in result["rules"]))
            self.assertEqual(result["rules"][0]["content"], "root rule")
            self.assertEqual(len(result["rules"][0]["sha256"]), 64)

    def test_does_not_walk_above_authorized_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            root.mkdir()
            (root.parent / "AGENTS.md").write_text("outside", encoding="utf-8")
            result = load_project_rules(root)
            self.assertEqual(result["rules"], [])

    def test_rejects_absolute_and_sensitive_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("TOKEN=x", encoding="utf-8")
            with self.assertRaises(RuleLoadError):
                load_project_rules(root, (root / ".env").as_posix())

    def test_rejects_oversized_and_invalid_utf8_rules_without_exposing_content(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "AGENTS.md").write_bytes(b"x" * 20)
            result = load_project_rules(root, max_bytes=8)
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["rules"], [])
            self.assertEqual(result["errors"][0]["code"], "too_large")
            (root / "AGENTS.md").write_bytes(b"\xff\xfe")
            result = load_project_rules(root)
            self.assertEqual(result["errors"][0]["code"], "invalid_utf8")


if __name__ == "__main__":
    unittest.main()

