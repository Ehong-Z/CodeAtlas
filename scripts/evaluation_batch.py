"""Prepare and validate one offline CodeAtlas evaluation batch."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "docs" / "evaluation-tasks-20261210.json"
COUNTER = '''import io, json, sys, unittest
sys.path.insert(0, ".")
stream = io.StringIO()
result = unittest.TextTestRunner(stream=stream, verbosity=2).run(
    unittest.defaultTestLoader.discover("tests", pattern="test*.py"))
print(json.dumps({"tests_run": result.testsRun, "failures": len(result.failures),
    "errors": len(result.errors), "skipped": len(result.skipped),
    "output": stream.getvalue()[-12000:]}))
sys.exit(0 if result.wasSuccessful() and result.testsRun > 0 else 1)
'''


def snapshot(path: Path) -> dict:
    files = {}
    for item in sorted(path.rglob("*")):
        if "__pycache__" in item.parts or item.suffix == ".pyc":
            continue
        if item.is_symlink():
            raise ValueError("Fixture symlinks are not supported.")
        if item.is_file():
            files[item.relative_to(path).as_posix()] = hashlib.sha256(item.read_bytes()).hexdigest()
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    return {"sha256": digest, "files": files}


def run_fixture(workspace: Path, expected: dict) -> dict:
    command = [sys.executable, "-I", "-B", "-c", COUNTER]
    result = subprocess.run(command, cwd=workspace, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=120)
    try:
        observed = json.loads(result.stdout)
    except (ValueError, TypeError):
        return {"exit_code": result.returncode, "expected_match": False,
                "error": "missing_test_result", "output": result.stderr[-12000:]}
    expected_code = int(bool(expected["failures"] or expected["errors"]))
    matches = (all(observed.get(key) == value for key, value in expected.items())
               and observed.get("tests_run", 0) > 0 and observed.get("skipped") == 0
               and result.returncode == expected_code)
    return {"exit_code": result.returncode, "observed": observed,
            "expected": expected, "expected_match": matches}


def check_task(task: dict, batch_dir: Path) -> dict:
    record = {"id": task["id"], "fixture": task["fixture"], "status": "fixture_mismatch",
              "agent_status": "not_run", "required_agent_evidence_verified": False}
    started = time.monotonic()
    try:
        source = (ROOT / task["fixture"]).resolve()
        if not source.is_relative_to(ROOT / "tests" / "fixtures") or not source.is_dir():
            raise ValueError("Fixture must be an existing directory under tests/fixtures.")
        initial = snapshot(source)
        record["initial_snapshot"] = initial
        workspace = batch_dir / task["id"]
        shutil.copytree(source, workspace, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if snapshot(workspace) != initial:
            raise ValueError("Copied fixture differs from the initial snapshot.")
        record["baseline"] = run_fixture(workspace, task["expected_initial"])
        baseline_unchanged = snapshot(workspace) == initial
        for relative, replacements in task["reference_changes"].items():
            target = (workspace / relative).resolve()
            if relative not in task["allowed_paths"] or not target.is_relative_to(workspace.resolve()):
                raise ValueError("Reference change exceeds allowed paths.")
            content = target.read_text(encoding="utf-8")
            for before, after in replacements:
                if content.count(before) != 1:
                    raise ValueError("Reference replacement must match exactly once.")
                content = content.replace(before, after, 1)
            target.write_text(content, encoding="utf-8")
        final = snapshot(workspace)
        changed = sorted(key for key in initial["files"].keys() | final["files"].keys()
                         if initial["files"].get(key) != final["files"].get(key))
        record["reference_changed_files"] = changed
        record["reference"] = run_fixture(workspace, {
            "tests_run": task["expected_initial"]["tests_run"], "failures": 0, "errors": 0})
        record["source_unchanged"] = snapshot(source) == initial
        record["reference_snapshot"] = final
        if (record["baseline"]["expected_match"] and record["reference"]["expected_match"]
                and baseline_unchanged and snapshot(workspace) == final
                and set(changed) == set(task["reference_changes"])
                and record["source_unchanged"]):
            record["status"] = "fixture_verified"
    except subprocess.TimeoutExpired:
        record.update(status="environment_blocked", error="fixture_test_timeout")
    except OSError as error:
        record.update(status="environment_blocked", error=type(error).__name__)
    except (ValueError, KeyError) as error:
        record.update(status="fixture_mismatch", error=str(error))
    finally:
        record["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return record


def write_report(path: Path, report: dict):
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# CodeAtlas 离线夹具验证", "", f"状态：{report['status']}", "",
             "仅检查初始夹具和参考修复，不代表 Agent 完成任务、审批拒绝或进程恢复通过。", "",
             "| 任务 | 夹具验证状态 |", "| --- | --- |"]
    lines.extend(f"| {item['id']} | {item['status']} |" for item in report["tasks"])
    lines.extend(["", "未执行真实模型、真实审批、中断恢复、重跑对照或 Docker 隔离。",
                  "模型调用、Token 和费用均不适用；未计为 Agent 成功率。", ""])
    path.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--task", action="append", dest="task_ids")
    args = parser.parse_args(argv)
    args.output = args.output.resolve()
    if args.output.is_relative_to(ROOT) or args.output.suffix.lower() != ".json":
        parser.error("--output must be a JSON file outside the repository.")
    definitions = json.loads(TASKS.read_text(encoding="utf-8"))
    selected = args.task_ids or [task["id"] for task in definitions["tasks"]]
    tasks = {task["id"]: task for task in definitions["tasks"]}
    unknown = sorted(set(selected) - set(tasks))
    if unknown:
        parser.error(f"unknown task: {', '.join(unknown)}")
    if len(set(selected)) != len(selected):
        parser.error("Duplicate tasks are not allowed; use separate invocations for repeats.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    report = {"schema_version": 1, "mode": "offline_fixture", "tasks": [],
              "created_at": datetime.now(timezone.utc).isoformat(),
              "python_version": platform.python_version(),
              "definitions_sha256": hashlib.sha256(TASKS.read_bytes()).hexdigest(),
              "declared_baseline_commit": definitions["baseline_commit"],
              "agent_results_available": False, "status": "running"}
    try:
        with tempfile.TemporaryDirectory(prefix="codeatlas-eval-", dir=args.output.parent) as directory:
            for task_id in selected:
                report["tasks"].append(check_task(tasks[task_id], Path(directory)))
        report["status"] = ("fixture_verified" if all(item["status"] == "fixture_verified"
                             for item in report["tasks"]) else "fixture_mismatch")
    except KeyboardInterrupt:
        report["status"] = "cancelled"
    finally:
        write_report(args.output, report)
    print(f"{report['status']}: {len(report['tasks'])} tasks; {args.output}")
    return 0 if report["status"] == "fixture_verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
