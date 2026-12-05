"""Reproduce the approved search-queue checks; write artifacts outside the project."""
import argparse
from collections import deque
import difflib
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import timeit
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "674e3f01de2de5bc1796feb93ce7406d43a9fb5d"
SEARCH = "app/tools/search.py"
ORDER_TEST = "tests.test_search.SearchToolTests.test_search_preserves_breadth_first_directory_order"
BUDGET_TEST = "tests.test_search.SearchToolTests.test_search_file_budget_preserves_breadth_first_result"
SKIP_TEST = "tests.test_search.SearchToolTests.test_search_skips_binary_and_invalid_utf8"


def git(*args):
    return subprocess.check_output(["git", "-c", f"safe.directory={ROOT.as_posix()}", "-C", str(ROOT), *args], text=True, encoding="utf-8")


def run(command, directory, log):
    environment = os.environ | {"PYTHONIOENCODING": "utf-8"}
    completed = subprocess.run(command, cwd=directory, env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
    log.write_text(json.dumps(command) + "\n" + completed.stdout + completed.stderr, encoding="utf-8")
    return completed


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def probe(root, expected_sha, test_names):
    sys.path.insert(0, str(root))
    require(not any(root.rglob("*.pyc")), "Mutation copy contains stale bytecode")
    import app.tools.search as search
    require(Path(search.__file__).resolve() == (root / SEARCH).resolve(), "Wrong mutation module imported")
    require(hashlib.sha256((root / SEARCH).read_bytes()).hexdigest() == expected_sha, "Mutation source hash mismatch")
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromNames(test_names))
    print(json.dumps({"sha": expected_sha, "imported": search.__file__, "tests": result.testsRun,
                      "failures": [test.id() for test, _ in result.failures], "errors": len(result.errors), "skips": len(result.skipped)}))
    return 0 if result.wasSuccessful() else 1


def copy_sources(destination):
    for name in ("app", "tests"):
        for directory, children, files in os.walk(ROOT / name):
            children[:] = [child for child in children if child != "__pycache__"]
            for child in [*children, *files]:
                path = Path(directory) / child
                require(not path.is_symlink() and not path.is_junction(), f"Linked source: {path}")
        shutil.copytree(ROOT / name, destination / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def mutations(output, red_only):
    source = (ROOT / SEARCH).read_text(encoding="utf-8")
    fifo = "current = queue.pop(0)" if red_only else "current = queue.popleft()"
    cases = [("lifo", fifo, "current = queue.pop()", [ORDER_TEST, BUDGET_TEST])]
    if not red_only:
        cases.extend([
            ("file_budget", 'if state["files_scanned"] >= max_files:', "if False:", ["tests.test_search.SearchToolTests.test_search_reports_lines_and_respects_result_file_and_output_budgets"]),
            ("skip_directory", "if relative.name.lower() in SKIPPED_DIRECTORY_NAMES:", "if False:", [SKIP_TEST]),
        ])
    report = []
    for name, old, new, tests in cases:
        require(source.count(old) == 1, f"Ambiguous mutation target: {name}")
        with tempfile.TemporaryDirectory(prefix="codeatlas-search-mutant-") as temporary:
            root = Path(temporary)
            copy_sources(root)
            target = root / SEARCH
            require(not target.is_symlink() and not target.is_junction(), "Linked mutation target")
            target.write_text(source.replace(old, new), encoding="utf-8")
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            observed = run([sys.executable, "-B", str(Path(__file__).resolve()), "--probe-root", str(root),
                            "--expected-sha", digest, "--probe-tests", *tests], root, output / f"mutant-{name}.log")
            require(observed.returncode == 1, f"Mutant did not fail normally: {name}")
            record = json.loads(observed.stdout.splitlines()[-1])
            require(record["sha"] == digest and record["tests"] == len(tests), f"Mutant not executed: {name}")
            require(record["errors"] == 0 and record["skips"] == 0 and set(record["failures"]) == set(tests), f"Wrong mutant failure: {name}")
            report.append({"name": name, **record})
    return report


def changed_coverage(data):
    before = git("show", f"{BASELINE}:{SEARCH}").splitlines()
    after = (ROOT / SEARCH).read_text(encoding="utf-8").splitlines()
    added = set()
    for operation, _, _, start, stop in difflib.SequenceMatcher(a=before, b=after).get_opcodes():
        if operation in {"insert", "replace"}:
            added.update(range(start + 1, stop + 1))
    require(bool(added), "No changed implementation lines found")
    records = [record for name, record in data["files"].items() if Path(name).as_posix().endswith(SEARCH)]
    require(len(records) == 1, "Coverage target missing or ambiguous")
    missing = added - set(records[0]["executed_lines"])
    require(not missing, f"Changed lines not covered: {sorted(missing)}")
    return sorted(added)


def coverage_negative_control(checker, data):
    broken = json.loads(json.dumps(data))
    for record in broken["files"].values():
        record["executed_lines"] = []
    try:
        checker(broken)
    except RuntimeError as error:
        require("Changed lines not covered:" in str(error), "Negative control failed for wrong reason")
        return str(error)
    raise RuntimeError("Coverage checker accepted missing changed lines")


def shuffled_suite(seed):
    sys.path.insert(0, str(ROOT))
    from quality_gate import EXPECTED_DOCKER_SKIP_REASON, EXPECTED_DOCKER_TESTS

    def flatten(suite):
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                yield from flatten(item)
            else:
                yield item

    tests = list(flatten(unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))))
    random.Random(seed).shuffle(tests)
    result = unittest.TextTestRunner(verbosity=1).run(unittest.TestSuite(tests))
    allowed = {"tests." + name for name in EXPECTED_DOCKER_TESTS}
    unexpected = [(test.id(), reason) for test, reason in result.skipped if test.id() not in allowed or reason != EXPECTED_DOCKER_SKIP_REASON]
    print(json.dumps({"seed": seed, "tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
                      "skips": [{"id": test.id(), "reason": reason} for test, reason in result.skipped]}))
    return 0 if result.wasSuccessful() and result.testsRun > 0 and not unexpected else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", type=Path)
    parser.add_argument("--red-only", action="store_true")
    parser.add_argument("--probe-root", type=Path)
    parser.add_argument("--expected-sha")
    parser.add_argument("--probe-tests", nargs="+")
    parser.add_argument("--shuffle-seed", type=int)
    args = parser.parse_args()
    if args.probe_root:
        return probe(args.probe_root, args.expected_sha, args.probe_tests)
    if args.shuffle_seed is not None:
        return shuffled_suite(args.shuffle_seed)
    require(args.report_dir is not None, "--report-dir is required")
    output = args.report_dir.resolve()
    require(not output.is_relative_to(ROOT), "Reports must be outside the project")
    output.mkdir(parents=True, exist_ok=True)
    if args.red_only:
        records = mutations(output, True)
        (output / "red.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
        print("RED: FIFO-to-LIFO mutant rejected by both new behavior tests")
        return 0

    require(not git("status", "--porcelain"), "Commit the isolated source before final verification")
    require(not (output / "final.json").exists(), "Use a fresh report directory")
    report = {"commit": git("rev-parse", "HEAD").strip(), "python": sys.version, "tools": {
        name: importlib.metadata.version(name) for name in ("coverage", "ruff", "mypy")}}
    env = os.environ | {"PYTHONIOENCODING": "utf-8"}
    env["COVERAGE_FILE"] = str(output / "coverage.data")
    command = [sys.executable, "-m", "coverage", "run", "--branch", "scripts/quality_gate.py", "--report", str(output / "quality.json")]
    with (output / "quality.log").open("w", encoding="utf-8") as log:
        log.write(json.dumps(command) + "\n")
        log.flush()
        code = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=900).returncode
    require(code == 0, "Project quality gate failed; see quality.log")
    report["quality"] = json.loads((output / "quality.json").read_text(encoding="utf-8"))
    observed = run([sys.executable, "-m", "coverage", "json", "--data-file", str(output / "coverage.data"), "-o", str(output / "coverage.json")], ROOT, output / "coverage.log")
    require(observed.returncode == 0, "Coverage export failed")
    data = json.loads((output / "coverage.json").read_text(encoding="utf-8"))
    report["changed_lines"] = changed_coverage(data)
    report["coverage_negative_control"] = coverage_negative_control(changed_coverage, data)
    try:
        coverage_negative_control(lambda _: None, data)
    except RuntimeError as error:
        require(str(error) == "Coverage checker accepted missing changed lines", "Disabled-checker control failed for wrong reason")
        report["disabled_checker_control"] = str(error)
    else:
        raise RuntimeError("Negative control failed to detect a disabled coverage checker")
    report["mutants"] = mutations(output, False)
    observed = run([sys.executable, str(Path(__file__).resolve()), "--shuffle-seed", "20261128"], ROOT, output / "shuffle.log")
    require(observed.returncode == 0, "Randomized suite failed")
    report["shuffle"] = json.loads(observed.stdout.splitlines()[-1])
    with tempfile.TemporaryDirectory(prefix="codeatlas-search-cli-") as temporary:
        workspace = Path(temporary)
        (workspace / "hit.txt").write_text("needle\n", encoding="utf-8")
        observed = run([sys.executable, "-m", "app.cli.codeatlas", "--workspace", str(workspace), "--search", "needle"], ROOT, output / "cli.log")
        require(observed.returncode == 0, "Real CLI failed")
        records = [json.loads(line) for line in observed.stdout.splitlines()]
        require(len(records) == 1 and records[0]["status"] == "ok", "Unexpected CLI result")
        require(records[0]["matches"][0]["path"] == "hit.txt", "CLI did not find expected file")
        report["cli"] = records
    report["queue_seconds"] = {}
    for size in (1000, 10000, 50000):
        timings = {}
        for name, setup, statement in (("list", "q=list(range(size))", "while q: q.pop(0)"), ("deque", "q=deque(range(size))", "while q: q.popleft()")):
            timings[name] = statistics.median(timeit.repeat(statement, setup=setup, number=1, repeat=5, globals={"size": size, "deque": deque}))
        report["queue_seconds"][size] = timings
    report["diff"] = git("diff", BASELINE, "--", SEARCH, "tests/test_search.py")
    require(not git("status", "--porcelain"), "Verification modified non-ignored source")
    (output / "final.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
