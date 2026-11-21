import os
import tempfile
import unittest
from pathlib import Path

from app.policy.paths import PathPolicyError, resolve_workspace_path, resolve_workspace_root


class PathPolicyTests(unittest.TestCase):
    def test_rejects_escape_absolute_ads_and_sensitive_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "safe.txt").write_text("ok", encoding="utf-8")
            for value in ("..", "safe.txt:stream", ".env", ".git"):
                with self.subTest(value=value), self.assertRaises(PathPolicyError):
                    resolve_workspace_path(root, value)

    def test_rejects_workspace_root_symlink_when_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            actual = parent / "actual"
            actual.mkdir()
            link = parent / "link"
            try:
                link.symlink_to(actual, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("当前环境不允许创建符号链接")
            with self.assertRaises(PathPolicyError):
                resolve_workspace_root(link)

    def test_rejects_symlink_component(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root.parent / f"outside-path-{os.getpid()}"
            outside.mkdir(exist_ok=True)
            try:
                (outside / "secret.txt").write_text("secret", encoding="utf-8")
                link = root / "link"
                try:
                    link.symlink_to(outside, target_is_directory=True)
                except (OSError, NotImplementedError):
                    self.skipTest("当前环境不允许创建符号链接")
                with self.assertRaises(PathPolicyError):
                    resolve_workspace_path(root, "link/secret.txt")
            finally:
                for child in outside.glob("*"):
                    child.unlink()
                outside.rmdir()


if __name__ == "__main__":
    unittest.main()
