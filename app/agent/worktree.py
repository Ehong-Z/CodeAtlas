"""Read-only linked-worktree verification with sanitized Git metadata."""

import os
from pathlib import Path
import tempfile

from app.execution.process import run_bounded_process
from app.policy.paths import _check_existing_components, resolve_workspace_root, resolve_workspace_path
from app.tools.git_diff import _executable, _head, _prepare_metadata, _read_metadata, _parse_nul_paths


def worktree_identity(workspace, target):
    root = resolve_workspace_root(workspace)
    candidate = resolve_workspace_root(target)
    common = root / ".git"
    _check_existing_components(common)
    if not common.is_dir():
        raise ValueError("target must be a main Git worktree")
    if candidate == root:
        private = common
    else:
        if candidate.is_relative_to(root) or root.is_relative_to(candidate):
            raise ValueError("worktrees must not overlap")
        marker = _read_metadata(candidate, ".git", 4096).decode("utf-8").strip()
        if not marker.startswith("gitdir: "):
            raise ValueError("workspace is not a linked worktree")
        private = Path(marker[8:])
        if not private.is_absolute():
            private = candidate / private
        _check_existing_components(private)
        private = private.resolve(strict=True)
        if private.parent != common / "worktrees":
            raise ValueError("worktree belongs to another repository")
        for name, expected in (("commondir", common), ("gitdir", candidate / ".git")):
            link = Path(_read_metadata(private, name, 4096).decode("utf-8").strip())
            if not link.is_absolute():
                link = private / link
            _check_existing_components(link)
            if link.resolve(strict=True) != expected:
                raise ValueError("worktree backlink mismatch")
    raw_head = _read_metadata(private, "HEAD", 4096).decode("ascii").strip()
    head = _head(common, raw_head)
    baseline = _head(common)
    if head is None or baseline is None:
        raise ValueError("worktree requires an existing commit")
    return root, candidate, common, private, baseline, head


def verify_worktree(task, workspace, *, clean=False, cancelled=None, allowed_changes=None):
    root, candidate, common, private, baseline, head = worktree_identity(workspace, task.workspace)
    expected = task.candidate_commit or task.baseline_commit
    if baseline != task.baseline_commit or head != expected:
        raise ValueError("worktree baseline or candidate changed")
    if task.write_paths and candidate == root:
        raise ValueError("write task requires a linked worktree")
    if task.role.name in {"test", "review"} and task.candidate_commit is None:
        raise ValueError("test and review require an explicit candidate commit")
    if not clean:
        return
    executable = _executable()
    if executable is None or Path(executable).resolve().is_relative_to(root) or Path(executable).resolve().is_relative_to(candidate):
        raise ValueError("trusted Git executable unavailable")
    environment = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                       GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    with tempfile.TemporaryDirectory(prefix="codeatlas-worktree-check-") as directory:
        safe, objects = _prepare_metadata(root, directory)
        (safe / "HEAD").write_text(head + "\n", encoding="ascii")
        index = _read_metadata(private, "index", 16 * 1024 * 1024)
        (safe / "index").write_bytes(index)
        environment["GIT_OBJECT_DIRECTORY"] = str(objects)
        command = [executable, "--no-pager", "--no-optional-locks", f"--git-dir={safe}",
                   f"--work-tree={candidate}", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
        commands = [("rev-parse", "--verify", "--end-of-options", expected + "^{commit}"),
                          ("merge-base", "--is-ancestor", task.baseline_commit, expected),
                          ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all")]
        if allowed_changes is not None:
            commands.append(("diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", task.baseline_commit, expected, "--"))
        for arguments in commands:
            result = run_bounded_process([*command, *arguments], environment=environment, cwd=str(candidate),
                                         cancelled=cancelled, timeout_seconds=5, max_output_bytes=65536, managed_tree=True)
            if result.reason is not None or result.returncode != 0 or not result.cleanup_confirmed:
                raise ValueError("worktree Git verification failed")
            if arguments[0] == "status" and result.output:
                raise ValueError("task workspace must start clean")
            if arguments[0] == "diff":
                scopes = [resolve_workspace_path(candidate, path) for path in allowed_changes]
                for path in _parse_nul_paths(result.output):
                    target = resolve_workspace_path(candidate, path)
                    if not any(target == scope or (scope.is_dir() and target.is_relative_to(scope)) for scope in scopes):
                        raise ValueError("candidate commit changed paths outside task write scope")
    # Recheck after subprocess work, before dispatching any model request.
    verify_worktree(task, workspace)
