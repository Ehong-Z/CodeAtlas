"""Prepare an explicitly approved fixture repository without paid execution."""

import argparse
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import subprocess

from app.agent.worktree_lifecycle import _environment, create_worktree
from app.cli.model_settings import ModelSettingsSession
from app.core.config import load_cli_settings
from app.execution.docker import DockerBackend
from app.tools.git_diff import _executable
from scripts.acceptance_binding import BoundAcceptance, IMAGE


ROOT = Path(__file__).resolve().parents[1]
FILES = ("app/__init__.py", "app/calculator.py", "tests/test_calculator.py")


def request_document(directory, worktree_directory):
    fixture = ROOT / "tests/fixtures/phase7_model/workspace"
    worktree_directory = os.fspath(worktree_directory)
    if os.name == "nt" and worktree_directory.startswith("/c/"):
        worktree_directory = "C:/" + worktree_directory[3:]
    return {"action": "prepare_independent_acceptance", "run_id": "full-chain-real-20261217-01",
            "directory": str(Path(directory).resolve()), "worktree_directory": str(Path(worktree_directory).resolve()),
            "fixture": str(fixture), "files": {name: hashlib.sha256((fixture / name).read_bytes()).hexdigest()
                                               for name in FILES},
            "roles": ["code", "test", "review"], "baseline_commits": 1,
            "paid_calls": 0, "docker_operations": 0, "ledger_writes": False}


def request_digest(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def prepare(request, decision, *, config, backend, raw_factory):
    expected = request_document(request["directory"], request["worktree_directory"])
    if request != expected or decision != {"source": "human_chat", "decision": "approve",
                                           "request_sha256": request_digest(request)}:
        raise PermissionError("Exact human preparation approval and unchanged fixture required.")
    directory = Path(request["directory"])
    worktree_directory = Path(request["worktree_directory"])
    if directory.exists() or worktree_directory.exists():
        raise ValueError("Preserve existing acceptance directories; preparation is not replayable.")
    executable = _executable()
    if executable is None:
        raise ValueError("Trusted Git executable required.")
    main = directory / "main"
    main.mkdir(parents=True)
    state = directory / "host"
    state.mkdir()
    (directory / "preparation-request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
    (directory / "preparation-approval.json").write_text(json.dumps(decision, indent=2), encoding="utf-8")
    for name in FILES:
        target = main / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((Path(request["fixture"]) / name).read_bytes())

    def git(*arguments):
        result = subprocess.run([executable, "-c", "safe.directory=" + str(main),
            "-c", "core.hooksPath=" + os.devnull, "-c", "core.attributesFile=" + os.devnull,
            *arguments], cwd=main, env=_environment(), capture_output=True, timeout=30, check=True)
        return result.stdout.decode("utf-8").strip()

    git("init", "--template=", "-b", "main")
    git("config", "user.name", "CodeAtlas Acceptance")
    git("config", "user.email", "acceptance@example.invalid")
    git("config", "core.autocrlf", "false")
    git("add", "--", *FILES)
    git("-c", "commit.gpgSign=false", "commit", "-m", "Initial calculator defect fixture")
    baseline = git("rev-parse", "HEAD")
    worktrees = {}
    for role in request["roles"]:
        target = worktree_directory / role

        def approved(preview, role=role, target=target):
            return preview == {"action": "create_worktree", "task_id": role, "workspace": str(main),
                               "target": str(target), "baseline_commit": baseline}

        create_worktree(main, target, baseline, task_id=role, approve=approved)
        worktrees[role] = str(target)

    def no_execution(preview):
        raise PermissionError("Preparation cannot approve runtime operations.")

    bound = BoundAcceptance(main, state, config=config, backend=backend, raw_factory=raw_factory,
                            approve=no_execution)
    try:
        binding = bound.prepare(worktrees, model_name=config.model_name)
        binding["run_id"] = request["run_id"]
        bound.host._save("binding", binding)
        return binding
    finally:
        bound.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--decision", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8"))
    decision = json.loads(args.decision.read_text(encoding="utf-8"))
    settings = load_cli_settings(cwd=ROOT)
    config = replace(settings.config, max_model_turns=24, max_tool_calls=32, max_output_chars=32000,
        recovery_budget_file=str(ROOT.parent / "codeatlas-real-evaluation-20261210/cost-ledger.json"))
    if config.model_name != "deepseek-v4-flash" or config.model_protocol != "openai_chat" or not config.model_endpoint:
        raise ValueError("Expected existing deepseek-v4-flash openai_chat configuration before preparing this run.")
    docker = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/DockerDesktop/resources/bin/docker.exe"
    backend = DockerBackend(IMAGE, executable=str(docker) if docker.is_file() else None)
    model_settings = ModelSettingsSession(config, settings.config_file, sources=settings.sources)
    binding = prepare(request, decision, config=config, backend=backend, raw_factory=model_settings.build_model)
    print(json.dumps({key: binding[key] for key in ("session_id", "version", "digest", "baseline_commit", "status")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
