from pathlib import Path
import re
import tomllib
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Phase5bPackagingTests(unittest.TestCase):
    def test_pyproject_declares_cli_and_terminal_dependency(self):
        with (PROJECT_ROOT / "pyproject.toml").open("rb") as handle:
            project = tomllib.load(handle)

        metadata = project["project"]
        self.assertEqual(metadata["name"], "codeatlas")
        self.assertEqual(metadata["requires-python"], ">=3.12")
        self.assertEqual(metadata["dependencies"], ["prompt_toolkit>=3.0.52,<4", "PyYAML>=6,<7", "keyring>=25.6,<26; sys_platform != 'win32'"])
        self.assertEqual(metadata["scripts"]["codeatlas"], "app.cli.codeatlas:main")
        self.assertEqual(metadata["scripts"]["coding-agent"], "app.cli.codeatlas:main")

    def test_setuptools_discovers_application_packages(self):
        tool = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(tool["tool"]["setuptools"]["packages"]["find"]["include"], ["app*"])

    def test_setuptools_includes_terminal_assets(self):
        tool = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        package_data = tool["tool"]["setuptools"]["package-data"]
        self.assertEqual(package_data["app.tui"], ["assets/*.json", "assets/*.txt"])
        self.assertTrue((PROJECT_ROOT / "app/tui/assets/compass.json").is_file())
        self.assertTrue((PROJECT_ROOT / "app/tui/assets/wordmark.txt").is_file())
        for name in ("THIRD_PARTY_NOTICES.txt", "LICENSE-btop.txt",
                     "LICENSE-opencode.txt", "LICENSE-asciimatics.txt"):
            self.assertTrue((PROJECT_ROOT / "app/tui/assets" / name).is_file())

    def test_distribution_retains_project_and_referenced_third_party_licenses(self):
        project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text("utf-8"))["project"]
        self.assertEqual(project["license"], "Apache-2.0")
        declared = {path.relative_to(PROJECT_ROOT).as_posix()
                    for pattern in project["license-files"] for path in PROJECT_ROOT.glob(pattern)}
        self.assertIn("LICENSE", declared)
        notices_path = "app/tui/assets/THIRD_PARTY_NOTICES.txt"
        self.assertIn(notices_path, declared)
        notices = (PROJECT_ROOT / notices_path).read_text("utf-8")
        for name in set(re.findall(r"Full license: (\S+)", notices)):
            self.assertIn("app/tui/assets/" + name, declared)


if __name__ == "__main__":
    unittest.main()
