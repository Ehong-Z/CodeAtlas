import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prepare_phase7a.py"


@unittest.skipUnless(shutil.which("git"), "Git is required for independent acceptance repositories")
class Phase7APreparationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("prepare_phase7a", SCRIPT)
        cls.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.helper)

    def test_preparation_uses_independent_repositories_and_external_states(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "candidate"
            result = self.helper.prepare(output, scenario_ids=["web-direct", "cli-cancel", "cli-resume"])
            scenarios = {item["id"]: item for item in result["scenarios"]}
            workspace = Path(scenarios["web-direct"]["workspace"])
            state = Path(scenarios["web-direct"]["state_dir"])
            self.assertFalse(state.is_relative_to(workspace))
            self.assertTrue((workspace / ".git").is_dir())
            self.assertEqual(scenarios["cli-resume"]["workspace"], scenarios["cli-cancel"]["workspace"])
            self.assertEqual(scenarios["cli-resume"]["state_dir"], scenarios["cli-cancel"]["state_dir"])
            self.assertEqual(scenarios["cli-resume"]["resume_from"], "cli-cancel")
            status = subprocess.run([shutil.which("git"), "-C", str(workspace), "status", "--porcelain"], capture_output=True, check=True)
            self.assertEqual(status.stdout, b"")
            self.assertEqual(result["real_model_requests"], 0)
            self.assertTrue(all(item["status"] == "not_run" for item in scenarios.values()))
            original = self.helper.FIXTURE / "workspace" / "app" / "calculator.py"
            self.assertEqual((workspace / "app" / "calculator.py").read_bytes(), original.read_bytes())

    def test_existing_output_is_not_reset_or_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "candidate"
            output.mkdir()
            marker = output / "keep.txt"
            marker.write_text("existing evidence", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                self.helper.prepare(output, scenario_ids=["web-direct"])
            self.assertEqual(marker.read_text(encoding="utf-8"), "existing evidence")

    def test_resume_requires_its_cancel_scenario_earlier_in_the_plan(self):
        with tempfile.TemporaryDirectory() as temporary:
            for ids in (["cli-resume"], ["cli-resume", "cli-cancel"]):
                output = Path(temporary) / "invalid"
                with self.subTest(ids=ids), self.assertRaises(ValueError):
                    self.helper.prepare(output, scenario_ids=ids)
                self.assertFalse(output.exists())

    def test_git_environment_cannot_redirect_repository_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            redirected = root / "unexpected.git"
            with patch.dict("os.environ", {"GIT_DIR": str(redirected), "GIT_WORK_TREE": str(root), "GIT_INDEX_FILE": str(root / "unexpected-index")}):
                result = self.helper.prepare(root / "candidate", scenario_ids=["cli-direct"])
            self.assertTrue((Path(result["scenarios"][0]["workspace"]) / ".git").is_dir())
            self.assertFalse(redirected.exists())
            self.assertFalse((root / "unexpected-index").exists())

    def test_source_manifest_skips_sensitive_paths_and_links_before_reading(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "app").mkdir()
            (root / "app" / "safe.py").write_text("value = 1\n", encoding="utf-8")
            for relative in ("app/evidence/history.py", "app/private/sensitive.py", "app/.env.fixture.json", "tests/history/case.py"):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("not public source", encoding="utf-8")
            outside = root / "outside-private.py"
            outside.write_text("not public source", encoding="utf-8")
            try:
                (root / "README.md").symlink_to(outside)
            except OSError:
                pass
            with patch.object(self.helper, "PROJECT", root):
                manifest = self.helper.source_manifest()
            self.assertEqual([item["path"] for item in manifest["files"]], ["app/safe.py"])

    def test_manifest_hashes_only_explicit_source_files_and_records_budgets(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "candidate"
            result = self.helper.prepare(output, scenario_ids=["cli-direct"])
            source = json.loads((output / "source-manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(source["files"])
            self.assertFalse(any(".env" in Path(item["path"]).parts for item in source["files"]))
            self.assertFalse(any("evidence" in Path(item["path"]).parts for item in source["files"]))
            for item in source["files"]:
                path = self.helper.PROJECT / item["path"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"])
            self.assertEqual(result["budgets"]["max_model_turns"], 8)
            self.assertEqual(result["budgets"]["max_repair_attempts"], 2)
            self.assertEqual(result["usage"], "unknown")
            self.assertEqual(result["cost"], "unknown")
            self.assertEqual(result["source_manifest_sha256"], hashlib.sha256((output / "source-manifest.json").read_bytes()).hexdigest())


if __name__ == "__main__":
    unittest.main()
