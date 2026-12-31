from copy import deepcopy
import json
from typing import TypedDict

from app.execution.snapshot import capture_snapshot
from app.execution.docker import TEST_RUNNER


class CompletionReport(TypedDict):
    task: str
    status: str
    is_complete: bool
    goal_coverage: dict[str, bool]
    changed_files: list[str]
    diff: str
    tests: list[dict[str, object]]
    unverified: list[str]
    risks: list[str]
    repair_attempts: int


def build_completion_report(task, gate, *, run_status="incomplete", repair_attempts=0, require_changes=True) -> CompletionReport:
    report: CompletionReport = {
        "task": task if isinstance(task, str) else "",
        "status": run_status if isinstance(run_status, str) and run_status in {"incomplete", "failed", "cancelled", "denied", "awaiting_approval", "backend_unavailable", "unknown", "conflict", "repair_exhausted", "budget_exhausted", "truncated"} else "incomplete",
        "is_complete": False,
        "goal_coverage": {"changes_verified": False, "targeted_tests_verified": False, "business_semantics_proven": False},
        "changed_files": [],
        "diff": "",
        "tests": [],
        "unverified": [],
        "risks": ["Targeted tests verify the selected modified snapshot; they do not prove arbitrary business semantics or complete test coverage."],
        "repair_attempts": repair_attempts if type(repair_attempts) is int and repair_attempts >= 0 else 0,
    }
    if not isinstance(task, str) or not task.strip():
        report["unverified"].append("invalid_task")
    if type(repair_attempts) is not int or repair_attempts < 0:
        report["unverified"].append("invalid_repair_attempts")
    if type(require_changes) is not bool:
        report["unverified"].append("invalid_completion_requirement")
    if run_status != "incomplete":
        report["unverified"].append("run_not_ready_for_completion")
    try:
        history = gate.evidence()
        summary = gate.change_summary()
        if not isinstance(history, list) or not isinstance(summary, dict):
            raise ValueError("Invalid completion evidence.")
        changed_files = summary["changed_files"]
        diff = summary["diff"]
        conflicts = summary["conflicts"]
        if not isinstance(changed_files, list) or any(not isinstance(path, str) for path in changed_files) or not isinstance(diff, str) or not isinstance(conflicts, list):
            raise ValueError("Invalid change evidence.")
        report["changed_files"] = deepcopy(changed_files)
        report["diff"] = diff
        if conflicts:
            report["unverified"].append("workspace_conflicts")
            report["risks"].append("Changed files do not match recorded results; reconcile user modifications.")
        successful_patches = [item for item in history if item["action"] == "apply_patch" and item["result"]["status"] == "succeeded"]
        if require_changes and not successful_patches:
            report["unverified"].append("no_successful_patch")
        if require_changes and (not changed_files or not diff):
            report["unverified"].append("no_net_changes")
        if require_changes is False and (successful_patches or changed_files or diff):
            report["unverified"].append("read_only_workspace_changed")
        report["goal_coverage"]["changes_verified"] = bool(successful_patches and changed_files and diff and not conflicts)
        if any(item["result"]["status"] == "unknown" for item in history):
            report["unverified"].append("operation_outcome_unknown")
            report["risks"].append("Some operations have unknown outcomes or cleanup status; reconcile them first without automatic replay.")
        test_evidence = [item for item in history if item["action"] == "run_tests"]
        for item in test_evidence:
            request = item["request"]
            result = item["result"]
            report["tests"].append({
                "request": deepcopy(request),
                "command": ["/usr/local/bin/python3", "-I", "-S", "-B", "-c", TEST_RUNNER, json.dumps(request)],
                "backend": deepcopy(item["backend"]),
                "runtime": deepcopy(result.get("runtime")),
                "diagnosis": deepcopy(result.get("diagnosis")),
                "metrics": deepcopy(result.get("metrics")),
                "status": result["status"],
                "exit_code": result.get("exit_code"),
                "cleanup_confirmed": result.get("cleanup_confirmed", False),
                "tests_run": result.get("tests_run"),
                "snapshot_sha256": result.get("snapshot_sha256"),
                "output": result.get("output", ""),
            })
        if not test_evidence:
            report["unverified"].append("tests_not_executed")
        else:
            latest = test_evidence[-1]
            result = latest["result"]
            backend = latest["backend"]
            success = result["status"] == "succeeded" and type(result.get("exit_code")) is int and result["exit_code"] == 0 and result.get("cleanup_confirmed") is True and type(result.get("tests_run")) is int and result["tests_run"] > 0 and "error" not in result
            if not success:
                report["unverified"].append("latest_test_not_verified")
            backend_matches = isinstance(backend, dict) and bool(backend) and backend.get("name") != "unavailable" and backend == gate.backend.identity()
            if not backend_matches:
                report["unverified"].append("test_backend_changed_or_unavailable")
            snapshot = capture_snapshot(gate.policy.context.workspace, latest["request"]["paths"], cancelled=gate.cancelled, deadline=gate.deadline)
            snapshot_matches = snapshot.fingerprint == result.get("snapshot_sha256")
            report["tests"][-1]["matches_current_snapshot"] = snapshot_matches
            if not snapshot_matches:
                report["unverified"].append("tested_snapshot_changed")
            covered_files = {item["path"] for item in snapshot.manifest()["files"]}
            covered = set(changed_files).issubset(covered_files)
            if not covered:
                report["unverified"].append("test_snapshot_does_not_cover_changes")
            report["goal_coverage"]["targeted_tests_verified"] = success and backend_matches and snapshot_matches and covered
            if isinstance(backend, dict) and backend.get("name") == "test-double":
                report["risks"].append("Verification evidence comes from a test double and does not demonstrate real Docker isolation acceptance.")
        if not report["unverified"] and report["goal_coverage"]["targeted_tests_verified"] and (not require_changes or report["goal_coverage"]["changes_verified"]):
            report["status"] = "completed"
            report["is_complete"] = True
    except Exception:
        report["unverified"].append("completion_evidence_unavailable")
        report["is_complete"] = False
    return report
