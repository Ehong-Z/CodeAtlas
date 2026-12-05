from copy import deepcopy
import importlib
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from app.execution.snapshot import capture_snapshot
from app.execution.docker import TEST_RUNNER


class CompletionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "app").mkdir()
        (self.root / "tests").mkdir()
        self.source = self.root / "app" / "example.py"
        self.source.write_text("value = 2\n", encoding="utf-8")
        (self.root / "tests" / "test_example.py").write_text("fixture\n", encoding="utf-8")
        self.identity = {"name": "test-double", "network": "none"}
        self.request = {"paths": ["app", "tests"], "start_directory": "tests", "pattern": "test_example.py"}
        self.snapshot = capture_snapshot(self.root, self.request["paths"])
        self.history = [
            {"action": "apply_patch", "request": {"changes": [{"path": "app/example.py", "base_sha256": "0" * 64, "content": "value = 2\n"}]}, "result": {"status": "succeeded", "changed_files": ["app/example.py"], "diff": "fixture diff"}, "backend": None},
            {"action": "run_tests", "request": deepcopy(self.request), "result": {"status": "succeeded", "exit_code": 0, "cleanup_confirmed": True, "tests_run": 1, "snapshot_sha256": self.snapshot.fingerprint, "output": "fixture passed"}, "backend": deepcopy(self.identity)},
        ]
        self.summary = {"changed_files": ["app/example.py"], "diff": "-value = 1\n+value = 2\n", "conflicts": []}
        self.gate = SimpleNamespace(
            policy=SimpleNamespace(context=SimpleNamespace(workspace=str(self.root))),
            backend=SimpleNamespace(identity=lambda: deepcopy(self.identity)),
            cancelled=lambda: False,
            deadline=None,
            evidence=lambda: deepcopy(self.history),
            change_summary=lambda: deepcopy(self.summary),
        )

    def report(self, **options):
        self.assertIsNotNone(importlib.util.find_spec("app.agent.completion"), "trusted completion report builder is missing")
        module = importlib.import_module("app.agent.completion")
        return module.build_completion_report("repair value", self.gate, **options)

    def test_complete_report_requires_current_successful_targeted_test_evidence(self):
        report = self.report()
        self.assertTrue(report["is_complete"])
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["changed_files"], ["app/example.py"])
        self.assertIn("+value = 2", report["diff"])
        self.assertEqual(report["tests"][0]["backend"], self.identity)
        self.assertEqual(report["tests"][0]["tests_run"], 1)
        self.assertEqual(report["tests"][0]["command"], ["/usr/local/bin/python3", "-I", "-S", "-B", "-c", TEST_RUNNER, json.dumps(self.request)])
        self.assertTrue(report["goal_coverage"]["targeted_tests_verified"])
        self.assertFalse(report["goal_coverage"]["business_semantics_proven"])

    def test_missing_patch_or_test_evidence_cannot_complete(self):
        for history in ([], self.history[:1], self.history[1:]):
            with self.subTest(history=history):
                self.history = deepcopy(history)
                report = self.report()
                self.assertFalse(report["is_complete"])
                self.assertTrue(report["unverified"])

    def test_report_keeps_runtime_probe_evidence_separate_from_backend_identity(self):
        runtime = {"client_version": "29.0.1", "server_version": "29.0.0", "python_version": "3.14.10", "checks": {"root_readonly": True}, "cleanup_confirmed": True}
        self.history[-1]["result"]["runtime"] = deepcopy(runtime)
        report = self.report()
        self.assertTrue(report["is_complete"])
        self.assertEqual(report["tests"][0]["runtime"], runtime)
        self.assertEqual(report["tests"][0]["backend"], self.identity)

    def test_report_keeps_sandbox_diagnosis_and_measurements(self):
        diagnosis = {"category": "succeeded", "oom_killed": False, "exit_code": 0}
        metrics = {"containers_created": 1, "docker_commands": 8, "duration_ms": 42.5}
        self.history[-1]["result"].update(diagnosis=diagnosis, metrics=metrics)
        report = self.report()
        self.assertTrue(report["is_complete"])
        self.assertEqual(report["tests"][0]["diagnosis"], diagnosis)
        self.assertEqual(report["tests"][0]["metrics"], metrics)

    def test_latest_test_must_succeed_with_zero_exit_and_confirmed_cleanup(self):
        original = deepcopy(self.history)
        invalid_results = (
            {"status": "failed"},
            {"status": "cancelled"},
            {"status": "unknown"},
            {"status": "unavailable"},
            {"exit_code": 1},
            {"exit_code": True},
            {"cleanup_confirmed": False},
            {"cleanup_confirmed": 1},
            {"tests_run": 0},
            {"tests_run": None},
            {"tests_run": True},
            {"tests_run": -1},
            {"error": {"code": "timeout"}},
            {"error": {}},
        )
        for changes in invalid_results:
            with self.subTest(changes=changes):
                self.history = deepcopy(original)
                latest = deepcopy(original[-1])
                latest["result"].update(changes)
                self.history.append(latest)
                self.assertFalse(self.report()["is_complete"])

    def test_changed_workspace_or_backend_invalidates_success(self):
        self.source.write_text("value = 'user edit'\n", encoding="utf-8")
        self.assertFalse(self.report()["is_complete"])
        self.source.write_text("value = 2\n", encoding="utf-8")
        self.identity = {"name": "changed-backend"}
        self.assertFalse(self.report()["is_complete"])

    def test_test_snapshot_must_cover_every_changed_file(self):
        snapshot = capture_snapshot(self.root, ["tests"])
        self.history[-1]["request"]["paths"] = ["tests"]
        self.history[-1]["result"]["snapshot_sha256"] = snapshot.fingerprint
        report = self.report()
        self.assertFalse(report["is_complete"])
        self.assertFalse(report["goal_coverage"]["targeted_tests_verified"])

    def test_cancelled_awaiting_and_exhausted_runs_never_report_completion(self):
        for status in ("cancelled", "awaiting_approval", "repair_exhausted", "failed", "budget_exhausted"):
            with self.subTest(status=status):
                report = self.report(run_status=status, repair_attempts=2)
                self.assertFalse(report["is_complete"])
                self.assertEqual(report["repair_attempts"], 2)

    def test_unknown_patch_and_change_conflicts_block_completion(self):
        self.history[0]["result"]["status"] = "unknown"
        self.assertFalse(self.report()["is_complete"])
        self.history[0]["result"]["status"] = "succeeded"
        self.summary["conflicts"] = ["app/example.py"]
        self.assertFalse(self.report()["is_complete"])

    def test_report_errors_are_explicit_unverified_results(self):
        def fail():
            raise OSError("fixture must not escape as success")

        self.gate.change_summary = fail
        report = self.report()
        self.assertFalse(report["is_complete"])
        self.assertTrue(report["unverified"])

    def test_invalid_run_status_cannot_report_success_or_raise(self):
        for status in (None, [], "completed"):
            with self.subTest(status=status):
                report = self.report(run_status=status)
                self.assertFalse(report["is_complete"])
                self.assertEqual(report["status"], "incomplete")

    def test_report_preserves_tests_run_for_each_test_evidence(self):
        second = deepcopy(self.history[-1])
        second["result"]["tests_run"] = 3
        self.history.append(second)
        report = self.report()
        self.assertEqual([item["tests_run"] for item in report["tests"]], [1, 3])


if __name__ == "__main__":
    unittest.main()
