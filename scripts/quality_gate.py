"""Local Python checks; writes evidence outside the repository."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

EXPECTED_DOCKER_TESTS = frozenset(
    "test_docker_isolation.DockerIsolationTests." + name
    for name in (
        "test_repository_cannot_access_host_files_credentials_or_network",
        "test_approved_patch_and_real_test_produce_verified_completion",
        "test_real_failed_test_requires_new_approved_repair_and_retest",
        "test_denial_and_preview_conflict_preserve_workspace_without_execution",
        "test_timeout_removes_real_container_and_its_sleeping_child",
        "test_real_oom_is_diagnosed_before_container_cleanup",
        "test_running_cancellation_removes_real_container_and_its_child",
        "test_output_limit_stops_real_test_and_confirms_cleanup",
        "test_real_execution_with_lost_receipt_recovers_unknown_without_replay",
    )
)
EXPECTED_DOCKER_SKIP_REASON = "需要显式配置可信本地镜像 ID 与可用 Docker，未执行真实隔离验收。"


def run_tests():
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    skips = [{"id": test.id(), "reason": reason} for test, reason in result.skipped]
    allowed = {"tests." + item for item in EXPECTED_DOCKER_TESTS}
    unexpected = [item for item in skips if item["id"] not in allowed or item["reason"] != EXPECTED_DOCKER_SKIP_REASON]
    report = {"tests_run": result.testsRun, "failures": len(result.failures), "errors": len(result.errors), "skipped": skips,
              "passed": result.wasSuccessful() and result.testsRun > 0 and not unexpected}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    report_path = args.report.expanduser().resolve()
    if report_path.is_relative_to(ROOT):
        parser.error("检查报告必须写到项目外。")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    checks = {}
    commands = {
        "compile": ["-Werror", "-m", "compileall", "-q", "app", "scripts", "tests"],
        "ruff": ["-m", "ruff", "check", "app", "scripts", "tests"],
        "mypy": ["-m", "mypy", "app"],
    }
    for name, arguments in commands.items():
        checks[name] = subprocess.run([sys.executable, *arguments], cwd=ROOT, timeout=120).returncode == 0
    tests = run_tests()
    report = {"passed": all(checks.values()) and tests["passed"], "checks": checks, "tests": tests}
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
