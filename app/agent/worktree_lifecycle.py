"""Host-controlled linked-worktree lifecycle; no model or implicit approval."""

import os
from pathlib import Path
import re
from types import SimpleNamespace
import configparser
import hashlib
from dataclasses import replace
from tempfile import TemporaryDirectory

from app.agent.worktree import worktree_identity, verify_worktree
from app.core.workspace_lock import workspace_write_scope
from app.execution.process import run_bounded_process
from app.policy.paths import _check_existing_components, resolve_workspace_root, resolve_workspace_path, _reject_device_or_unc, _reject_bad_component_names
from app.tools.git_diff import _executable, _read_metadata, _head


def _target_path(value):
    raw = os.fspath(value)
    _reject_device_or_unc(raw)
    _reject_bad_component_names(raw)
    path = Path(raw).absolute()
    _check_existing_components(path)
    return path.resolve()


def task_worktree_path(directory, *, workspace, task_id):
    """Choose a stable repository/task-specific path without creating it."""
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", task_id):
        raise ValueError("invalid worktree task identity")
    root = resolve_workspace_root(workspace)
    parent = _target_path(directory)
    if parent.is_relative_to(root) or root.is_relative_to(parent):
        raise ValueError("worktree directory must be separate")
    repository_id = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:16]
    return parent / (repository_id + "-" + task_id)


def _environment():
    values = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}
    values.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                  GIT_ATTR_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0",
                  GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1",
                  GIT_NO_REPLACE_OBJECTS="1")
    return values


def _run(root, arguments, *, timeout=15, cancelled=None):
    executable = _executable()
    if executable is None:
        raise ValueError("trusted Git executable unavailable")
    if Path(executable).resolve().is_relative_to(root):
        raise ValueError("Git executable cannot be inside repository")
    configuration = configparser.ConfigParser(interpolation=None, strict=False)
    configuration.read_string(_read_metadata(root / ".git", "config", 256 * 1024).decode("utf-8"))
    for section in configuration.sections():
        if section not in {"core", "user"} and not section.startswith(('remote "', 'branch "')):
            raise ValueError("repository configuration unsupported for worktree mutation")
        if section == "core" and set(configuration[section]) - {"repositoryformatversion", "filemode", "bare", "logallrefupdates", "symlinks", "ignorecase", "autocrlf", "precomposeunicode"}:
            raise ValueError("repository core configuration unsupported for worktree mutation")
    if (configuration.has_option("core", "precomposeunicode")
            and configuration.get("core", "precomposeunicode").strip().lower() not in {"true", "false"}):
        raise ValueError("invalid repository Unicode configuration")
    if (root / ".git" / "config.worktree").exists():
        raise ValueError("worktree configuration unsupported")
    command = [executable, "--no-pager", "--no-optional-locks",
               "-c", "safe.directory=" + str(root), "-c", "core.hooksPath=" + os.devnull,
               "-c", "core.attributesFile=" + os.devnull,
               "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *arguments]
    result = run_bounded_process(command, environment=_environment(), cwd=str(root),
                                 timeout_seconds=timeout, max_output_bytes=65536,
                                 cancelled=cancelled, managed_tree=True)
    if result.reason is not None or result.returncode != 0 or not result.cleanup_confirmed:
        raise ValueError("Git worktree operation failed")
    return result.output


def create_worktree(workspace, target, baseline_commit, *, task_id, approve, cancelled=None):
    """Create detached linked worktree after host approval.

    This function does not create commits and never overwrites an existing path.
    """
    root = resolve_workspace_root(workspace)
    destination = _target_path(target)
    if destination == root or destination.is_relative_to(root) or root.is_relative_to(destination):
        raise ValueError("worktree target must be separate")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", task_id):
        raise ValueError("invalid worktree task identity")
    if not isinstance(baseline_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", baseline_commit):
        raise ValueError("baseline commit must be a full lowercase Git object ID")
    if _head(root / ".git") != baseline_commit:
        raise ValueError("main workspace baseline changed")
    if not callable(approve) or approve({"action": "create_worktree", "task_id": task_id,
                                         "workspace": str(root), "target": str(destination),
                                         "baseline_commit": baseline_commit}) is not True:
        raise PermissionError("worktree creation not approved")
    with workspace_write_scope(root) as lease, lease._mutex:
        _check_existing_components(destination)
        if destination.exists():
            raise ValueError("worktree target already exists")
        if _head(root / ".git") != baseline_commit:
            raise ValueError("main workspace baseline changed during approval")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _run(root, ["worktree", "add", "--detach", str(destination), baseline_commit], cancelled=cancelled)
    try:
        identity = worktree_identity(root, destination)
        if identity[-1] != baseline_commit:
            raise ValueError("created worktree baseline mismatch")
        return {"workspace": str(destination), "baseline_commit": baseline_commit,
                "task_id": task_id, "private_git": str(identity[3])}
    except Exception:
        raise ValueError("created worktree verification failed; preserve target for inspection") from None


def remove_worktree(workspace, target, *, approve, force=False, cancelled=None):
    """Remove a linked worktree only after identity and cleanliness checks."""
    root = resolve_workspace_root(workspace)
    if force is not False:
        raise ValueError("forced cleanup is not supported; preserve dirty worktrees")
    destination = resolve_workspace_root(target)
    identity = worktree_identity(root, destination)
    if destination == root:
        raise ValueError("cannot remove main worktree")
    task = SimpleNamespace(workspace=str(destination), candidate_commit=identity[-1],
                           baseline_commit=identity[-2], write_paths=(), role=SimpleNamespace(name="explore"))
    verify_worktree(task, root, clean=True, cancelled=cancelled)
    if _run(root, ["-C", str(destination), "-c", "safe.directory=" + str(destination), "status", "--porcelain=v1", "--ignored", "--untracked-files=all"], cancelled=cancelled):
        raise ValueError("worktree contains files that must be preserved")
    if identity[-1] != identity[-2]:
        raise ValueError("unintegrated candidate must be preserved")
    request = {"action": "remove_worktree", "workspace": str(root), "target": str(destination), "force": force}
    if not callable(approve) or approve(request) is not True:
        raise PermissionError("worktree removal not approved")
    with workspace_write_scope(root) as root_lease, root_lease._mutex:
        with workspace_write_scope(destination) as lease, lease._mutex:
            if worktree_identity(root, destination) != identity:
                raise ValueError("worktree identity changed during approval")
            verify_worktree(task, root, clean=True, cancelled=cancelled)
            if _run(root, ["-C", str(destination), "-c", "safe.directory=" + str(destination), "status", "--porcelain=v1", "--ignored", "--untracked-files=all"], cancelled=cancelled):
                raise ValueError("worktree changed during approval")
            _run(root, ["worktree", "remove", str(destination)], cancelled=cancelled)
    return {"status": "removed", "workspace": str(destination), "cleanup_confirmed": not destination.exists()}


def run_managed_tasks(scheduler, tasks, *, directory, parent_task_id, execute_command, approve):
    """Prepare named worktrees and clean successful disposable worktrees.

    Candidate commits and unsuccessful tasks remain available for recovery.
    All lifecycle mutations require the trusted host approval callback.
    """
    from app.agent.tasks import TaskSpec, validate_tasks, READ_TOOLS

    scheduler.plan.approved_document(execute_command, workspace=scheduler.workspace,
                                     spec=scheduler.host_budget)
    if not isinstance(tasks, (list, tuple)) or not 1 <= len(tasks) <= 32:
        raise ValueError("invalid managed task batch")
    prepared = []
    for task in tasks:
        if not isinstance(task, TaskSpec):
            raise ValueError("invalid managed task")
        target = task_worktree_path(directory, workspace=scheduler.workspace, task_id=task.task_id)
        prepared.append(replace(task, workspace=str(target)))
    if len({task.task_id for task in prepared}) != len(prepared):
        raise ValueError("duplicate managed task")
    with TemporaryDirectory(prefix="codeatlas-task-validation-") as temporary:
        validation = Path(temporary)
        for task in prepared:
            for path in (*task.read_paths, *task.write_paths):
                source = resolve_workspace_path(scheduler.workspace, path)
                target = validation / source.relative_to(scheduler.workspace)
                if source.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.touch(exist_ok=True)
        validate_tasks([replace(task, workspace=str(validation)) for task in prepared],
                       parent_task_id=parent_task_id, plan_entry=scheduler.plan.versions[-1],
                       workspace=scheduler.workspace, host_budget=scheduler.host_budget,
                       manifests=[{"name": name, "allowed_in_subagent": True}
                                  for name in (*READ_TOOLS, "propose_patch", "run_tests")])
    for task in prepared:
        if Path(task.workspace).exists():
            raise ValueError("managed target already exists; use recovery instead")
    for task in prepared:
        create_worktree(scheduler.workspace, task.workspace, task.baseline_commit,
                        task_id=task.task_id, approve=approve, cancelled=scheduler._stopped)
    result = scheduler.run(prepared, parent_task_id=parent_task_id, execute_command=execute_command)
    lifecycle = {}
    for task in prepared:
        record = result["tasks"][task.task_id]
        lifecycle[task.task_id] = {"workspace": task.workspace, "status": "preserved"}
        if record["status"] != "completed" or record["candidate_commit"] not in {None, task.baseline_commit}:
            continue
        try:
            lifecycle[task.task_id] = remove_worktree(scheduler.workspace, task.workspace, approve=approve)
        except (ValueError, PermissionError, OSError):
            pass
    return {"batch": result, "worktrees": lifecycle}
