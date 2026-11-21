import ast
from pathlib import Path
import tempfile
import unittest

from app.core.paths import DATA_ROOT, PROJECT_ROOT, resolve_workspace_root


class ArchitectureTests(unittest.TestCase):
    def test_stage0_entrypoint_files_exist(self):
        self.assertTrue((PROJECT_ROOT / "app" / "cli" / "coding.py").is_file())
        self.assertTrue((PROJECT_ROOT / "app" / "runtime").is_dir())
        self.assertTrue((PROJECT_ROOT / "app" / "harness").is_dir())

    def test_no_legacy_runtime_imports_in_active_app(self):
        legacy_prefixes = ("app.api", "app.web", "app.projects", "app.personal", "app.retrieval", "scripts.")
        active_roots = (PROJECT_ROOT / "app" / "core", PROJECT_ROOT / "app" / "runtime", PROJECT_ROOT / "app" / "harness", PROJECT_ROOT / "app" / "cli")
        for root in active_roots:
            for source in root.rglob("*.py"):
                tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
                for node in ast.walk(tree):
                    names = []
                    if isinstance(node, ast.ImportFrom) and node.module:
                        names = [node.module]
                    elif isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    for name in names:
                        with self.subTest(source=source, module=name):
                            self.assertFalse(name.startswith(legacy_prefixes))

    def test_workspace_root_is_explicit_and_data_is_preserved(self):
        self.assertEqual(DATA_ROOT, PROJECT_ROOT / "data")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace"
            data = workspace / "data"
            data.mkdir(parents=True)
            sentinel = data / "sentinel.txt"
            sentinel.write_bytes(b"synthetic preserved data")
            self.assertEqual(resolve_workspace_root(workspace), workspace.resolve())
            self.assertTrue(data.is_dir())
            self.assertEqual(sentinel.read_bytes(), b"synthetic preserved data")


if __name__ == "__main__":
    unittest.main()
