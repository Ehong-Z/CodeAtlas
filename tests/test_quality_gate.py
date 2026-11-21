from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "scripts" / "quality_gate.py"


class QualityGateTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), "The unified gate implementation is required")
        specification = importlib.util.spec_from_file_location("quality_gate", SCRIPT)
        self.gate = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(self.gate)
        directory = tempfile.TemporaryDirectory(prefix="codeatlas-gate-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_nonzero_subprocess_is_a_failed_step(self):
        result = self.gate.run_command("failure", [sys.executable, "-c", "raise SystemExit(7)"], self.root)
        self.assertEqual(result["exit_code"], 7)
        self.assertEqual(result["status"], "failed")

    def test_missing_executable_is_a_failed_step(self):
        result = self.gate.run_command("missing", [str(self.root / "missing-executable")], self.root)
        self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual(result["status"], "failed")

    def test_timeout_stops_subprocess(self):
        result = self.gate.run_command("timeout", [sys.executable, "-c", "import time; time.sleep(30)"], self.root, timeout=0.1)
        self.assertEqual(result["reason"], "timeout")
        self.assertNotEqual(result["exit_code"], 0)

    def test_excessive_output_fails_with_bounded_log(self):
        result = self.gate.run_command("output", [sys.executable, "-c", "print('x' * 20000)"], self.root, max_output=1000)
        self.assertEqual(result["reason"], "output_limit")
        self.assertLessEqual(len(result["output"].encode("utf-8")), 1000)
        self.assertNotEqual(result["exit_code"], 0)

    def report(self, skipped=None, count=1):
        return {"tests_run": count, "failures": [], "errors": [], "expected_failures": [], "unexpected_successes": [], "skipped": skipped or [], "test_ids": ["test_example.Example.test_ok"] if count else []}

    def test_unknown_skip_fails_closed(self):
        report = self.report([{"id": "test_example.Example.test_ok", "reason": "not available"}])
        self.assertIn("unexpected_skips", self.gate.validate_test_report(report, "standard", False))

    def test_zero_tests_and_missing_report_fail_closed(self):
        self.assertIn("no_tests", self.gate.validate_test_report(self.report(count=0), "release", True))
        self.assertIn("missing_test_report", self.gate.validate_test_report(None, "standard", False))

    def test_malformed_or_duplicate_test_id_report_fails_closed(self):
        report = self.report()
        report["test_ids"] = []
        self.assertEqual(self.gate.validate_test_report(report, "release", True), ["invalid_test_report"])
        report["test_ids"] = ["test_example.Example.test_ok", "test_example.Example.test_ok"]
        report["tests_run"] = 2
        self.assertEqual(self.gate.validate_test_report(report, "release", True), ["invalid_test_report"])

    def test_summary_parent_traversal_is_rejected(self):
        project = self.root / "project"
        project.mkdir()
        destination = project / ".." / "outside.json"
        with self.assertRaisesRegex(ValueError, "unsafe_summary_path"), redirect_stdout(io.StringIO()):
            self.gate.main(["--profile", "release", "--docker-image-id", "", "--summary", str(destination)], project_root=project)
        self.assertFalse((self.root / "outside.json").exists())

    def test_only_registered_docker_skips_are_accepted(self):
        registered = sorted(self.gate.EXPECTED_DOCKER_TESTS)
        report = self.report([{"id": identifier, "reason": self.gate.EXPECTED_DOCKER_SKIP_REASON} for identifier in registered], count=len(registered) + 1)
        report["test_ids"] += registered
        self.assertEqual(self.gate.validate_test_report(report, "standard", False), [])
        self.assertIn("unexpected_skips", self.gate.validate_test_report(report, "release", True))
        report["skipped"].pop()
        self.assertIn("missing_expected_skips", self.gate.validate_test_report(report, "standard", False))

    def test_registered_test_with_an_unexpected_skip_reason_fails(self):
        registered = sorted(self.gate.EXPECTED_DOCKER_TESTS)
        report = self.report([{"id": identifier, "reason": self.gate.EXPECTED_DOCKER_SKIP_REASON} for identifier in registered], len(registered) + 1)
        report["test_ids"] += registered
        report["skipped"][0]["reason"] = "a different failure was hidden"
        self.assertIn("unexpected_skip_reason", self.gate.validate_test_report(report, "standard", False))

    def test_report_child_records_actual_failure_and_skip(self):
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_sample.py").write_text("import unittest\nclass Example(unittest.TestCase):\n def test_fail(self): self.fail('expected fixture failure')\n @unittest.skip('fixture skip')\n def test_skip(self): pass\n", encoding="utf-8")
        report = self.root / "report.json"
        process = subprocess.run([sys.executable, str(SCRIPT), "--_unittest-report", str(report), "--_tests-dir", str(tests)], capture_output=True, timeout=20)
        self.assertNotEqual(process.returncode, 0)
        payload = json.loads(report.read_text(encoding="utf-8"))
        self.assertEqual(payload["tests_run"], 2)
        self.assertEqual(len(payload["failures"]), 1)
        self.assertEqual(payload["skipped"], [{"id": "test_sample.Example.test_skip", "reason": "fixture skip"}])

    def test_release_missing_image_writes_failing_summary_without_running_steps(self):
        summary = self.root / "quality-summary.json"
        with redirect_stdout(io.StringIO()):
            result = self.gate.main(["--profile", "release", "--docker-image-id", "", "--summary", str(summary)], project_root=self.root)
        self.assertNotEqual(result, 0)
        payload = json.loads(summary.read_text(encoding="utf-8"))
        self.assertEqual(payload["exit_code"], result)
        self.assertEqual(payload["steps"][0]["reason"], "release_requires_explicit_trusted_image")
        self.assertEqual(payload["real_model_acceptance"]["status"], "not_verified")

    def injected_gate(self, failure, *, emit_report=True):
        (self.root / "app").mkdir()
        (self.root / "app" / "main.py").write_text("value = 1\n", encoding="utf-8")
        (self.root / "console").mkdir()
        summary = self.root / "quality-summary.json"

        def boundary(name, command, cwd, **options):
            if name == "unittest" and emit_report:
                destination = Path(command[command.index("--_unittest-report") + 1])
                registered = sorted(self.gate.EXPECTED_DOCKER_TESTS)
                report = self.report([{"id": identifier, "reason": self.gate.EXPECTED_DOCKER_SKIP_REASON} for identifier in registered], len(registered) + 1)
                report["test_ids"] += registered
                destination.write_text(json.dumps(report), encoding="utf-8")
            if name == "package_build" and failure != name:
                destination = Path(command[-1])
                destination.mkdir()
                (destination / "candidate.whl").write_bytes(b"wheel fixture")
                (destination / "candidate.tar.gz").write_bytes(b"sdist fixture")
            failed = name == failure
            return {"name": name, "command": command, "status": "failed" if failed else "passed", "exit_code": 9 if failed else 0, "reason": "injected_failure" if failed else None, "output": "fixture"}

        with patch.object(self.gate, "run_command", side_effect=boundary), redirect_stdout(io.StringIO()):
            status = self.gate.main(["--docker-image-id", "", "--summary", str(summary)], project_root=self.root)
        return status, json.loads(summary.read_text(encoding="utf-8"))

    def test_build_failure_propagates_to_final_summary(self):
        status, report = self.injected_gate("package_build")
        self.assertNotEqual(status, 0)
        self.assertNotEqual(report["exit_code"], 0)
        self.assertEqual(next(step for step in report["steps"] if step["name"] == "package_build")["exit_code"], 9)

    def test_installed_smoke_failure_propagates_to_final_summary(self):
        status, report = self.injected_gate("installed_smoke")
        self.assertNotEqual(status, 0)
        self.assertEqual(next(step for step in report["steps"] if step["name"] == "installed_smoke")["exit_code"], 9)

    def test_missing_test_report_fails_even_when_commands_return_zero(self):
        status, report = self.injected_gate(None, emit_report=False)
        self.assertNotEqual(status, 0)
        self.assertEqual(next(step for step in report["steps"] if step["name"] == "test_report")["reason"], "missing_test_report")

    def test_smoke_rejects_source_import_instead_of_installed_package(self):
        process = subprocess.run([sys.executable, str(SCRIPT), "--_installed-smoke", str(self.root), "--_source-root", str(PROJECT_ROOT)], cwd=self.root, capture_output=True, timeout=20)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn(b"installed_import_origin", process.stdout + process.stderr)

    def test_source_digest_ignores_secret_and_generated_files(self):
        (self.root / "app").mkdir()
        (self.root / "app" / "main.py").write_text("value = 1\n", encoding="utf-8")
        (self.root / ".env").write_text("private\n", encoding="utf-8")
        first = self.gate.source_identity(self.root)
        (self.root / ".env").write_text("changed private\n", encoding="utf-8")
        self.assertEqual(first, self.gate.source_identity(self.root))
        (self.root / "app" / "main.py").write_text("value = 2\n", encoding="utf-8")
        self.assertNotEqual(first["sha256"], self.gate.source_identity(self.root)["sha256"])
        geometry = self.root / "docs" / "design" / "terminal-ui" / "compass_geometry.py"
        geometry.parent.mkdir(parents=True)
        geometry.write_text("geometry = 1\n", encoding="utf-8")
        before_geometry_edit = self.gate.source_identity(self.root)
        geometry.write_text("geometry = 2\n", encoding="utf-8")
        self.assertNotEqual(before_geometry_edit["sha256"], self.gate.source_identity(self.root)["sha256"])

    def test_git_identity_records_clean_commit_and_detects_tracked_changes(self):
        executable = self.gate.shutil.which("git")
        self.assertIsNotNone(executable)
        environment = {key: value for key, value in self.gate.isolated_environment().items() if not key.upper().startswith("GIT_")}
        environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=self.gate.os.devnull, GIT_CONFIG_SYSTEM=self.gate.os.devnull)
        command = [executable, "-C", str(self.root), "-c", "user.name=CodeAtlas Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + str(self.root / "disabled-hooks")]
        candidate = self.root / "candidate.txt"
        candidate.write_text("baseline\n", encoding="utf-8")
        for arguments in (["init", "--template="], ["add", "--", "candidate.txt"], ["commit", "-m", "Test baseline"]):
            result = subprocess.run([*command, *arguments], env=environment, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
        identity = self.gate.git_identity(self.root)
        self.assertEqual(identity["status"], "captured")
        self.assertFalse(identity["tracked_dirty"])
        self.assertRegex(identity["commit"], r"^[0-9a-f]{40}$")
        candidate.write_text("changed\n", encoding="utf-8")
        changed = self.gate.git_identity(self.root)
        self.assertEqual(changed["commit"], identity["commit"])
        self.assertTrue(changed["tracked_dirty"])

    def test_compile_rejects_warning_but_excludes_intentionally_broken_fixture_app(self):
        (self.root / "app").mkdir()
        (self.root / "app" / "main.py").write_text('value = "\\q"\n', encoding="utf-8")
        fixture = self.root / "tests" / "fixtures" / "phase7_model" / "workspace" / "app"
        fixture.mkdir(parents=True)
        (fixture / "broken.py").write_text("def incomplete(\n", encoding="utf-8")
        with self.assertRaises(SyntaxError):
            self.gate.compile_sources(self.root)
        (self.root / "app" / "main.py").write_text("value = 1\n", encoding="utf-8")
        self.assertEqual(self.gate.compile_sources(self.root), 1)


if __name__ == "__main__":
    unittest.main()
