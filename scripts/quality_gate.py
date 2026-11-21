"""Run the offline quality checks and explicitly selected Docker acceptance."""

import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPConnection
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings


EXPECTED_DOCKER_TESTS = frozenset(
    "test_docker_isolation.DockerIsolationTests." + name
    for name in (
        "test_repository_cannot_access_host_files_credentials_or_network",
        "test_approved_patch_and_real_test_produce_verified_completion",
        "test_real_failed_test_requires_new_approved_repair_and_retest",
        "test_denial_and_preview_conflict_preserve_workspace_without_execution",
        "test_timeout_removes_real_container_and_its_sleeping_child",
        "test_running_cancellation_removes_real_container_and_its_child",
        "test_output_limit_stops_real_test_and_confirms_cleanup",
        "test_real_execution_with_lost_receipt_recovers_unknown_without_replay",
    )
)
EXPECTED_DOCKER_SKIP_REASON = "需要显式配置可信本地镜像 ID 与可用 Docker，未执行真实隔离验收。"
SOURCE_TREES = ("app", "scripts", "tests", "console/src", "console/scripts", "console/public", "requirements", "sandbox", ".github/workflows")
SOURCE_FILES = (
    "pyproject.toml", "requirements.txt", "README.md", "CODEMAP.md", ".gitignore", ".gitattributes",
    "console/package.json", "console/package-lock.json", "console/index.html",
    "console/tsconfig.json", "console/vite.config.ts", "console/vitest.config.ts",
    "docs/design/terminal-ui/compass_geometry.py",
)
SOURCE_SUFFIXES = frozenset({".py", ".json", ".toml", ".txt", ".md", ".ts", ".tsx", ".js", ".mjs", ".css", ".html", ".svg", ".yml", ".yaml"})
FIXTURE_APP = Path("tests/fixtures/phase7_model/workspace/app")


def source_paths(root):
    root = root.resolve()
    found = set()
    for relative in SOURCE_FILES:
        path = root / relative
        if path.is_file():
            found.add(path)
    for tree in SOURCE_TREES:
        base = root / tree
        if base.is_symlink() or base.is_junction():
            raise ValueError("source_symlink")
        if not base.is_dir():
            continue
        for directory, directories, filenames in os.walk(base, followlinks=False):
            if any((Path(directory) / name).is_symlink() or (Path(directory) / name).is_junction() for name in directories):
                raise ValueError("source_symlink")
            directories[:] = [name for name in directories if not name.startswith(".") and name not in {"__pycache__", "node_modules", "dist", "build"}]
            if Path(directory) == root / "app" / "web":
                directories[:] = [name for name in directories if name != "static"]
            for name in filenames:
                path = Path(directory) / name
                if not name.startswith(".") and (path.suffix in SOURCE_SUFFIXES or name == "Dockerfile"):
                    found.add(path)
    for path in sorted(found, key=lambda item: item.relative_to(root).as_posix()):
        if path.is_symlink() or not path.resolve().is_relative_to(root) or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
            raise ValueError("source_symlink")
        if path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("source_file_too_large")
        yield path


def source_identity(root):
    root = root.resolve()
    files = [{"path": path.relative_to(root).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in source_paths(root)]
    payload = json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"algorithm": "sha256", "sha256": hashlib.sha256(payload).hexdigest(), "files": files, "scope": "reviewed source allowlist; generated files, private configuration and historical evidence excluded"}


def git_identity(root):
    if not (root / ".git").exists():
        return {"status": "not_repository", "commit": None, "tracked_dirty": None}
    executable = shutil.which("git")
    if executable is None:
        return {"status": "unavailable", "commit": None, "tracked_dirty": None}
    environment = {key: value for key, value in isolated_environment().items() if not key.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_TERMINAL_PROMPT="0")
    command = [executable, "-C", str(root), "-c", f"core.hooksPath={root / '.git' / 'disabled-hooks'}", "-c", "core.fsmonitor=false"]
    head = run_command("git_head", [*command, "rev-parse", "--verify", "HEAD"], root, timeout=15, environment=environment)
    commit = head["output"].strip()
    if head["exit_code"] or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return {"status": "unavailable", "commit": None, "tracked_dirty": None}
    status = run_command("git_status", [*command, "status", "--porcelain", "--untracked-files=no"], root, timeout=15, environment=environment)
    return {"status": "captured" if not status["exit_code"] else "unavailable", "commit": commit, "tracked_dirty": bool(status["output"].strip()) if not status["exit_code"] else None}


def compile_sources(root):
    count = 0
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for path in source_paths(root):
            relative = path.relative_to(root.resolve())
            if relative.parts[0] not in {"app", "scripts", "tests"} or path.suffix != ".py" or relative.is_relative_to(FIXTURE_APP):
                continue
            compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
            count += 1
    if count == 0:
        raise ValueError("no_python_sources")
    return count


def stop_process(process):
    if os.name == "nt":
        executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run([str(executable), "/PID", str(process.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_command(name, command, cwd, *, timeout=600, max_output=128 * 1024, environment=None):
    started = time.monotonic()
    record = {"name": name, "command": [str(item) for item in command], "status": "failed", "exit_code": 1, "reason": None, "output": ""}
    output = bytearray()
    exceeded = threading.Event()
    try:
        process = subprocess.Popen(record["command"], cwd=cwd, env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=os.name != "nt")

        def consume():
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                available = max_output - len(output)
                output.extend(chunk[:max(0, available)])
                if len(chunk) > available:
                    exceeded.set()
                    stop_process(process)
                    break

        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        try:
            record["exit_code"] = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            record["reason"] = "timeout"
            stop_process(process)
            process.wait(timeout=15)
            record["exit_code"] = 124
        reader.join(timeout=15)
        if reader.is_alive():
            stop_process(process)
            record["reason"] = "unclosed_output_pipe"
            record["exit_code"] = 125
        else:
            process.stdout.close()
        if exceeded.is_set():
            record["reason"] = "output_limit"
            record["exit_code"] = 125
    except (OSError, subprocess.TimeoutExpired) as error:
        record["reason"] = type(error).__name__
    record["output"] = output.decode("utf-8", errors="replace")
    record["duration_seconds"] = round(time.monotonic() - started, 3)
    if record["exit_code"] == 0:
        record["status"] = "passed"
    return record


def validate_test_report(report, profile, image_configured):
    if not isinstance(report, dict):
        return ["missing_test_report"]
    required = {"tests_run", "test_ids", "skipped", "failures", "errors", "expected_failures", "unexpected_successes"}
    if not required <= report.keys() or type(report["tests_run"]) is not int or any(not isinstance(report[key], list) for key in required - {"tests_run"}):
        return ["invalid_test_report"]
    if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("reason"), str) for item in report["skipped"]):
        return ["invalid_test_report"]
    identifiers = report["test_ids"]
    skipped_ids = [item["id"] for item in report["skipped"]]
    if any(not isinstance(identifier, str) for identifier in identifiers) or len(identifiers) != report["tests_run"] or len(set(identifiers)) != len(identifiers) or len(set(skipped_ids)) != len(skipped_ids) or set(skipped_ids) - set(identifiers):
        return ["invalid_test_report"]
    reasons = []
    if report["tests_run"] <= 0:
        reasons.append("no_tests")
    for name in ("failures", "errors", "expected_failures", "unexpected_successes"):
        if report[name]:
            reasons.append(name)
    skipped = {item["id"] for item in report["skipped"]}
    expected = EXPECTED_DOCKER_TESTS if profile == "standard" and not image_configured else frozenset()
    if skipped - expected:
        reasons.append("unexpected_skips")
    if any(item["id"] in expected and item["reason"] != EXPECTED_DOCKER_SKIP_REASON for item in report["skipped"]):
        reasons.append("unexpected_skip_reason")
    if expected - skipped:
        reasons.append("missing_expected_skips")
    if image_configured and EXPECTED_DOCKER_TESTS - set(report["test_ids"]):
        reasons.append("missing_docker_tests")
    return reasons


def run_unittests(tests_directory, destination):
    class ReportingResult(unittest.TextTestResult):
        def __init__(self, *arguments, **keywords):
            super().__init__(*arguments, **keywords)
            self.test_ids = []

        def startTest(self, test):
            self.test_ids.append(test.id())
            super().startTest(test)

    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    suite = unittest.defaultTestLoader.discover(str(tests_directory))
    result = unittest.TextTestRunner(verbosity=1, resultclass=ReportingResult).run(suite)
    report = {
        "tests_run": result.testsRun, "test_ids": result.test_ids,
        "failures": [test.id() for test, _ in result.failures],
        "errors": [test.id() for test, _ in result.errors],
        "expected_failures": [test.id() for test, _ in result.expectedFailures],
        "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
        "skipped": [{"id": test.id(), "reason": reason} for test, reason in result.skipped],
    }
    Path(destination).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0 if result.wasSuccessful() and result.testsRun > 0 else 1


def isolated_environment():
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("CODEATLAS_", "CODING_")) and key not in {"PYTHONPATH", "PYTHONHOME"}}
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def installed_smoke(environment_root, source_root):
    try:
        import app
        origin = Path(app.__file__).resolve()
        if not origin.is_relative_to(Path(environment_root).resolve()) or origin.is_relative_to(Path(source_root).resolve()):
            raise ValueError("installed_import_origin")
    except (ImportError, TypeError, ValueError):
        print("installed_import_origin: package must resolve inside the isolated environment")
        return 1
    from app.core.config import CodeAtlasConfig
    from app.harness.persistence import SQLiteStore
    from app.web.__main__ import default_static_directory
    from app.web.server import create_server
    from app.web.tasks import TaskManager

    static = default_static_directory()
    if static is None or not static.resolve().is_relative_to(Path(environment_root).resolve()):
        raise ValueError("missing_packaged_static")
    public = Path(source_root) / "console" / "public"
    for source in (public / "THIRD_PARTY_NOTICES.txt", *(public / "licenses").glob("*.txt")):
        if source.is_file():
            packaged = static / source.relative_to(public)
            if not packaged.is_file() or packaged.read_bytes() != source.read_bytes():
                raise ValueError("missing_or_changed_packaged_license")
    with tempfile.TemporaryDirectory(prefix="codeatlas-installed-smoke-") as directory:
        temporary = Path(directory)
        workspace = temporary / "workspace"
        workspace.mkdir()
        configuration = temporary / "smoke.toml"
        configuration.write_text("[codeatlas]\n", encoding="utf-8")
        executable = Path(environment_root) / ("Scripts/codeatlas.exe" if os.name == "nt" else "bin/codeatlas")
        checked = run_command("installed_cli_check", [str(executable), "--check", "--workspace", str(workspace), "--config", str(configuration), "--no-persist"], temporary, timeout=30, environment=isolated_environment())
        if checked["exit_code"]:
            raise ValueError("installed_cli_check_failed")
        store = SQLiteStore(temporary / "state", workspace=workspace)
        manager = TaskManager(workspace, store=store, config=CodeAtlasConfig())
        server = create_server(manager, static_directory=static)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            for route in ("/", "/api/bootstrap"):
                connection = HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
                try:
                    connection.request("GET", route)
                    response = connection.getresponse()
                    body = response.read(1024 * 1024)
                    if response.status != 200 or not body:
                        raise ValueError("installed_web_smoke_failed")
                    if route == "/api/bootstrap" and json.loads(body)["model_configured"]:
                        raise ValueError("unexpected_model_configuration")
                finally:
                    connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            manager.close()
            store.close()
    print(json.dumps({"status": "passed", "import_origin": str(origin), "cli_check": "passed", "packaged_web": "passed", "model_requests": 0}))
    return 0


def write_summary(root, destination, summary):
    destination = destination.absolute()
    if not destination.resolve().is_relative_to(root.resolve()) or any(path.is_symlink() or path.is_junction() for path in (destination, *destination.parents)):
        raise ValueError("unsafe_summary_path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    evidence = root / "docs" / "evidence" / "phase7b-work"
    if any(path.is_symlink() for path in (evidence, *evidence.parents)):
        raise ValueError("unsafe_report_path")
    evidence.mkdir(parents=True, exist_ok=True)
    lines = ["# Phase 7B gate report", "", f"Profile: {summary['profile']}; exit code: {summary['exit_code']}", "", "Real model acceptance: not verified; model requests: 0.", "", "| Step | Status | Exit | Reason |", "| --- | --- | --- | --- |"]
    for step in summary["steps"]:
        lines.append(f"| {step['name']} | {step['status']} | {step['exit_code']} | {step.get('reason') or ''} |")
    lines.extend(["", "## Step output", ""])
    for step in summary["steps"]:
        lines.extend([f"### {step['name']}", "", "```text", step.get("output", ""), "```", ""])
    (evidence / "gate-report.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv=None, *, project_root=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("standard", "release"), default="standard")
    parser.add_argument("--docker-image-id", default=os.environ.get("CODEATLAS_SANDBOX_TEST_IMAGE_ID", ""))
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    parser.add_argument("--step-timeout", type=int, default=600)
    parser.add_argument("--_unittest-report", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_tests-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_compile", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_installed-smoke", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_source-root", type=Path, help=argparse.SUPPRESS)
    arguments = parser.parse_args(argv)
    if arguments._unittest_report:
        return run_unittests(arguments._tests_dir, arguments._unittest_report)
    if arguments._compile:
        print(f"Compiled {compile_sources(arguments._compile)} Python sources; warnings treated as errors")
        return 0
    if arguments._installed_smoke:
        return installed_smoke(arguments._installed_smoke, arguments._source_root)
    root = Path(project_root or Path(__file__).resolve().parents[1]).resolve()
    summary = {"schema": "codeatlas-quality/v1", "profile": arguments.profile, "started_at": datetime.now(timezone.utc).isoformat(), "platform": sys.platform, "python": sys.version, "ci": {"github_run_id": os.environ.get("GITHUB_RUN_ID"), "github_sha": os.environ.get("GITHUB_SHA")}, "steps": [], "tests": None, "exit_code": 1, "real_model_acceptance": {"status": "not_verified", "reason": "requires separate explicit acceptance evidence", "model_requests": 0}, "docker": {"image_id": arguments.docker_image_id or None, "status": "not_verified"}, "tool_versions": {}}
    steps = summary["steps"]
    destination = arguments.summary or root / "quality-summary.json"
    image = arguments.docker_image_id
    if (arguments.profile == "release" and not image) or (image and not re.fullmatch(r"sha256:[0-9a-f]{64}", image)):
        steps.append({"name": "profile", "status": "failed", "exit_code": 2, "reason": "release_requires_explicit_trusted_image" if not image else "invalid_trusted_image_id"})
        write_summary(root, destination, summary)
        print(f"Quality gate {arguments.profile}: FAILED (profile); summary: {destination}")
        return 1
    if not 1 <= arguments.step_timeout <= 3600:
        parser.error("--step-timeout must be between 1 and 3600")
    environment = isolated_environment()
    if image:
        environment["CODEATLAS_SANDBOX_TEST_IMAGE_ID"] = image
        if os.environ.get("CODEATLAS_DOCKER_EXECUTABLE"):
            environment["CODEATLAS_DOCKER_EXECUTABLE"] = os.environ["CODEATLAS_DOCKER_EXECUTABLE"]
    script = str(Path(__file__).resolve())
    python = sys.executable

    def execute(name, command, cwd=root):
        step = run_command(name, command, cwd, timeout=arguments.step_timeout, environment=environment)
        steps.append(step)
        print(f"{name}: {step['status']} (exit {step['exit_code']})")
        return step["exit_code"] == 0

    try:
        summary["source"] = source_identity(root)
        summary["git"] = git_identity(root)
        for package in ("ruff", "mypy", "coverage", "build", "setuptools", "wheel"):
            try:
                summary["tool_versions"][package] = importlib.metadata.version(package)
            except importlib.metadata.PackageNotFoundError:
                summary["tool_versions"][package] = "missing"
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm") or "npm"
        for tool in ("node", npm):
            version = run_command("version", [tool, "--version"], root, timeout=15, environment=environment)
            summary["tool_versions"][Path(tool).stem] = version["output"].strip() if not version["exit_code"] else "missing"
        with tempfile.TemporaryDirectory(prefix="codeatlas-quality-") as directory:
            temporary = Path(directory).resolve()
            if temporary.is_relative_to(root):
                raise ValueError("isolated_install_must_be_outside_source")
            report = temporary / "unittest.json"
            environment["COVERAGE_FILE"] = str(temporary / ".coverage")
            execute("compile", [python, "-W", "error", script, "--_compile", str(root)])
            execute("ruff", [python, "-m", "ruff", "check", "app", "scripts", "tests"])
            execute("mypy", [python, "-m", "mypy", "app"])
            execute("unittest", [python, "-m", "coverage", "run", "--source=app", script, "--_unittest-report", str(report), "--_tests-dir", str(root / "tests")])
            try:
                summary["tests"] = json.loads(report.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                summary["tests"] = None
            reasons = validate_test_report(summary["tests"], arguments.profile, bool(image))
            steps.append({"name": "test_report", "status": "failed" if reasons else "passed", "exit_code": 1 if reasons else 0, "reason": ",".join(reasons) or None})
            if summary["tests"] is not None:
                tests = summary["tests"]
                tests["passed"] = max(0, tests["tests_run"] - sum(len(tests[key]) for key in ("skipped", "failures", "errors", "expected_failures", "unexpected_successes")))
            summary["docker"]["status"] = "passed" if image and not reasons and steps[-2]["exit_code"] == 0 else "not_verified"
            execute("coverage", [python, "-m", "coverage", "report", "--fail-under=80"])
            for name in ("test", "typecheck", "build:package"):
                execute("frontend_" + name, [npm, "run", name], root / "console")
            distributions = temporary / "dist"
            if execute("package_build", [python, "-m", "build", "--no-isolation", "--outdir", str(distributions)]):
                wheels = list(distributions.glob("*.whl"))
                sdists = list(distributions.glob("*.tar.gz"))
                if len(wheels) != 1 or len(sdists) != 1:
                    raise ValueError("missing_or_ambiguous_package_artifacts")
                summary["artifacts"] = [{"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()} for path in (*wheels, *sdists)]
                environment_root = temporary / "venv"
                if execute("isolated_venv", [python, "-m", "venv", str(environment_root)], temporary):
                    isolated_python = environment_root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                    install = [str(isolated_python), "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check"]
                    if arguments.wheelhouse:
                        install += ["--no-index", "--find-links", str(arguments.wheelhouse.resolve())]
                    install.append(str(wheels[0]))
                    if execute("isolated_install", install, temporary):
                        execute("installed_smoke", [str(isolated_python), "-I", script, "--_installed-smoke", str(environment_root), "--_source-root", str(root)], temporary)
            summary["source_after"] = source_identity(root)
            if summary["source"]["sha256"] != summary["source_after"]["sha256"]:
                steps.append({"name": "source_stability", "status": "failed", "exit_code": 1, "reason": "source_changed_during_gate"})
    except (OSError, ValueError, KeyError, TypeError) as error:
        steps.append({"name": "gate", "status": "failed", "exit_code": 1, "reason": str(error)[:200]})
    summary["exit_code"] = 1 if any(step["exit_code"] for step in steps) else 0
    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    write_summary(root, destination, summary)
    print(f"Quality gate {arguments.profile}: {'FAILED' if summary['exit_code'] else 'PASSED'}; summary: {destination}")
    return summary["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
