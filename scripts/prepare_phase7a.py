"""Prepare independent 7A repositories and an honest, unexecuted evidence ledger.

This command does not call a model, run project tests, or start Docker.
Existing evidence and workspaces are never overwritten or reset.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess


PROJECT = Path(__file__).resolve().parents[1]
FIXTURE = PROJECT / "tests" / "fixtures" / "phase7_model"
WORKSPACE_FILES = ("app/__init__.py", "app/calculator.py", "tests/test_calculator.py")
SOURCE_DIRECTORIES = {
    "app": {".py"},
    "app/web/static": {".js", ".css", ".html", ".svg"},
    "console/src": {".ts", ".tsx", ".css", ".svg"},
    "console/scripts": {".mjs"},
    "scripts": {".py"},
    "tests": {".py"},
    "requirements": {".txt"},
    "sandbox": {".py", ".toml"},
}
SOURCE_FILES = ("pyproject.toml", "README.md", "CODEMAP.md", "requirements.txt", "console/package.json", "console/package-lock.json", "console/tsconfig.json", "console/vite.config.ts", "console/index.html", "sandbox/Dockerfile", "tests/fixtures/phase7_model/scenarios.json")
EXCLUDED_PARTS = frozenset({"__pycache__", "node_modules", "evidence", "history", "private", "secrets", "credentials", "state", "states", "data", "logs", "backups"})


def _write_json(path, value):
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with path.open("xb") as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()


def _public_source_path(path):
    relative = path.relative_to(PROJECT)
    if any(part.startswith(".") or part.casefold() in EXCLUDED_PARTS for part in relative.parts):
        return False
    return not any(parent.is_symlink() or parent.is_junction() for parent in (path, *path.parents) if parent == PROJECT or PROJECT in parent.parents)


def source_manifest():
    """Hash named public source types, pruning private trees and linked paths."""
    files = {PROJECT / name for name in SOURCE_FILES if _public_source_path(PROJECT / name) and (PROJECT / name).is_file()}
    for directory, extensions in SOURCE_DIRECTORIES.items():
        root = PROJECT / directory
        if not _public_source_path(root):
            continue
        for current, directories, names in os.walk(root, followlinks=False):
            current = Path(current)
            directories[:] = [name for name in directories if _public_source_path(current / name)]
            for name in names:
                path = current / name
                if _public_source_path(path) and path.suffix in extensions and path.is_file():
                    files.add(path)
    return {"schema_version": 1, "identity_type": "source_manifest_sha256", "files": [
        {"path": path.relative_to(PROJECT).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        for path in sorted(files)
    ]}


def _initialize_git(workspace, git):
    git_dir = workspace / ".git"
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_TERMINAL_PROMPT="0")
    options = [git, "-C", str(workspace), "--git-dir", str(git_dir), "--work-tree", str(workspace), "-c", f"core.hooksPath={git_dir / 'disabled-hooks'}", "-c", "core.fsmonitor=false", "-c", f"core.attributesFile={os.devnull}", "-c", f"core.excludesFile={os.devnull}", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", "-c", "user.name=CodeAtlas 7A", "-c", "user.email=phase7a@localhost"]

    def run(*arguments):
        return subprocess.run([*options, *arguments], check=True, capture_output=True, text=True, timeout=30, env=environment).stdout.strip()

    run("init", "-q", "--template=")
    if Path(run("rev-parse", "--absolute-git-dir")).resolve() != git_dir or Path(run("rev-parse", "--show-toplevel")).resolve() != workspace:
        raise ValueError("Git repository must stay inside its independent fixture workspace.")
    run("add", "--", *WORKSPACE_FILES)
    run("commit", "-q", "-m", "7A intentional failing baseline")
    return run("rev-parse", "HEAD")


def prepare(output, *, scenario_ids=None):
    definition = json.loads((FIXTURE / "scenarios.json").read_text(encoding="utf-8"))
    available = {item["id"]: item for item in definition["scenarios"]}
    selected = list(available) if scenario_ids is None else list(scenario_ids)
    if not selected or len(set(selected)) != len(selected) or set(selected) - available.keys():
        raise ValueError("Select unique fixture scenario IDs.")
    preceding = set()
    for scenario_id in selected:
        if available[scenario_id]["kind"] == "resume" and scenario_id.replace("-resume", "-cancel") not in preceding:
            raise ValueError("A resume scenario requires its matching cancel scenario earlier in the plan.")
        preceding.add(scenario_id)
    git = shutil.which("git")
    if git is None:
        raise ValueError("Git is required to prepare independent acceptance repositories.")
    output = Path(output).resolve()
    if output.is_relative_to(FIXTURE):
        raise ValueError("Evidence must be outside the fixture template.")
    output.mkdir(parents=True, exist_ok=False)
    manifest_hash = _write_json(output / "source-manifest.json", source_manifest())
    prepared = {}
    records = []
    for scenario_id in selected:
        scenario = available[scenario_id]
        workspace_id = scenario_id.replace("-resume", "-cancel")
        if workspace_id not in prepared:
            workspace = output / "workspaces" / workspace_id
            state = output / "states" / workspace_id
            workspace.mkdir(parents=True)
            state.mkdir(parents=True)
            hashes = {}
            for relative in WORKSPACE_FILES:
                destination = workspace / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(FIXTURE / "workspace" / relative, destination)
                hashes[relative] = hashlib.sha256(destination.read_bytes()).hexdigest()
            prepared[workspace_id] = {"workspace": str(workspace), "state_dir": str(state), "baseline_commit": _initialize_git(workspace, git), "baseline_sha256": hashes}
        record = {**scenario, **prepared[workspace_id], "status": "not_run", "model_calls": 0, "tool_calls": 0, "tests_run": 0, "completion_report": None, "usage": "unknown", "cost": "unknown"}
        if scenario["kind"] == "resume":
            record["resume_from"] = workspace_id
            record["prerequisite"] = "Execute the matching cancel scenario and obtain its persisted session before resuming."
        records.append(record)
    result = {"schema_version": 1, "stage": "7A", "status": "prepared_not_accepted", "prepared_at": datetime.now(timezone.utc).isoformat(), "source_manifest_sha256": manifest_hash, "budgets": definition["budgets"], "model": {"endpoint": "https://api.deepseek.com/chat/completions", "name": "deepseek-flash", "reasoning_effort": "none", "configured_via": "startup_model_settings"}, "real_model_requests": 0, "usage": "unknown", "cost": "unknown", "scenarios": records}
    _write_json(output / "model-acceptance.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="A new evidence directory; never an existing directory")
    parser.add_argument("--scenario", action="append", dest="scenarios", help="Optional fixture ID; repeat to select multiple scenarios")
    arguments = parser.parse_args(argv)
    try:
        result = prepare(arguments.output, scenario_ids=arguments.scenarios)
    except (ValueError, OSError, subprocess.SubprocessError):
        parser.exit(2, "7A preparation did not finish. Check Git and use a new output directory; existing files are preserved.\n")
    print(json.dumps({"status": result["status"], "output": str(arguments.output.resolve()), "scenarios": len(result["scenarios"]), "source_manifest_sha256": result["source_manifest_sha256"], "real_model_requests": 0}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
