"""Trusted host checkpoint and fast-forward integration, never model tools."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from app.agent.tasks import TaskSpec
from app.agent.worktree import verify_worktree, worktree_identity
from app.agent.worktree_lifecycle import _run, _target_path, create_worktree
from app.core.workspace_lock import workspace_write_scope
from app.execution.snapshot import capture_snapshot
from app.policy.paths import resolve_workspace_path, resolve_workspace_root
from app.tools.git_diff import _parse_nul_paths, _read_metadata


def _git(root, target, *arguments, cancelled=None):
    return _run(root, ["--literal-pathspecs", "-C", str(target), "-c",
                       "safe.directory=" + str(target), *arguments], cancelled=cancelled)


def _approve(approve, preview):
    if not callable(approve) or approve(deepcopy(preview)) is not True:
        raise PermissionError("Git operation not approved")


def _clean(root, target, cancelled=None):
    ignored = [] if target == root else ["--ignored"]
    if _git(root, target, "status", "--porcelain=v1", "--untracked-files=all",
            *ignored, cancelled=cancelled):
        raise ValueError("workspace contains changes or ignored files; preserve it")


def _written_files(workspace, paths, cancelled=None):
    files = []
    for start in range(0, len(paths), 32):
        files.extend(capture_snapshot(workspace, paths[start:start + 32], cancelled=cancelled).manifest()["files"])
    return sorted(files, key=lambda item: item["path"])


def checkpoint_candidate(workspace, task, *, approve, cancelled=None):
    """Commit only approved scoped changes in a detached coding worktree."""
    root = resolve_workspace_root(workspace)
    target = resolve_workspace_root(task.workspace)
    if task.role.name not in {"code", "docs"} or not task.write_paths or task.candidate_commit is not None:
        raise ValueError("checkpoint requires an initial writer task")

    def inspect():
        verify_worktree(task, root, cancelled=cancelled)
        identity = worktree_identity(root, target)
        if _read_metadata(identity[3], "HEAD", 4096).decode("ascii").strip() != task.baseline_commit:
            raise ValueError("checkpoint requires detached HEAD")
        if _git(root, target, "diff", "--cached", "--name-only", "-z", cancelled=cancelled):
            raise ValueError("checkpoint requires an empty staging area")
        changed = _parse_nul_paths(_git(root, target, "diff", "--name-only", "-z", "--no-renames",
                                       "--no-ext-diff", "--no-textconv", "HEAD", "--", cancelled=cancelled))
        untracked = _parse_nul_paths(_git(root, target, "ls-files", "--others", "--exclude-standard", "-z", cancelled=cancelled))
        changed += untracked
        paths = tuple(sorted(set(changed)))
        if not paths:
            raise ValueError("checkpoint has no changes")
        scopes = [resolve_workspace_path(target, path) for path in task.write_paths]
        for path in paths:
            selected = resolve_workspace_path(target, path)
            if not any(selected == scope or (scope.is_dir() and selected.is_relative_to(scope)) for scope in scopes):
                raise ValueError("checkpoint changed paths outside write scope")
        snapshot = capture_snapshot(target, list(task.read_paths), cancelled=cancelled).fingerprint
        diff = _git(root, target, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", cancelled=cancelled)
        additions: dict[str, str] = {}
        for path in untracked:
            content = resolve_workspace_path(target, path).read_bytes()
            if len(content) + sum(len(value.encode("utf-8")) for value in additions.values()) > 65536:
                raise ValueError("new file preview exceeds budget")
            additions[path] = content.decode("utf-8")
        return identity, paths, snapshot, diff, additions

    before = inspect()
    _approve(approve, {"action": "checkpoint_candidate", "task_id": task.task_id,
                       "workspace": str(target), "baseline_commit": task.baseline_commit,
                       "paths": list(before[1]), "snapshot_sha256": before[2],
                       "diff": before[3].decode("utf-8", errors="replace"), "new_files": before[4]})
    with workspace_write_scope(root) as root_lease, root_lease._mutex:
        with workspace_write_scope(target) as lease, lease._mutex:
            if inspect() != before:
                raise ValueError("checkpoint changed during approval")
            _git(root, target, "add", "--", *before[1], cancelled=cancelled)
            if capture_snapshot(target, list(task.read_paths), cancelled=cancelled).fingerprint != before[2]:
                raise ValueError("checkpoint changed during staging; preserve index")
            _git(root, target, "-c", "commit.gpgSign=false", "commit", "--no-gpg-sign",
                 "--only", "-m", "CodeAtlas checkpoint " + task.task_id, "--", *before[1], cancelled=cancelled)
            candidate = worktree_identity(root, target)[-1]
            verify_worktree(replace(task, candidate_commit=candidate), root, clean=True,
                            allowed_changes=task.write_paths, cancelled=cancelled)
            if capture_snapshot(target, list(task.read_paths), cancelled=cancelled).fingerprint != before[2]:
                raise ValueError("checkpoint changed accepted files; preserve worktree")
            return candidate


def prepare_candidate(workspace, task, *, approve, cancelled=None):
    """Fast-forward a clean read-only consumer to its exact candidate."""
    root = resolve_workspace_root(workspace)
    target = resolve_workspace_root(task.workspace)
    if task.role.name not in {"test", "review"} or task.write_paths or task.candidate_commit is None:
        raise ValueError("candidate preparation requires a read-only consumer")
    initial = SimpleNamespace(workspace=task.workspace, candidate_commit=None, baseline_commit=task.baseline_commit,
                              write_paths=(), role=SimpleNamespace(name="explore"))
    identity = worktree_identity(root, target)
    already_prepared = identity[-1] == task.candidate_commit
    if already_prepared:
        initial.candidate_commit = task.candidate_commit
    verify_worktree(initial, root, clean=True, cancelled=cancelled)
    expected_head = task.candidate_commit if already_prepared else task.baseline_commit
    if _read_metadata(identity[3], "HEAD", 4096).decode("ascii").strip() != expected_head:
        raise ValueError("candidate preparation requires detached HEAD")
    _clean(root, target, cancelled)
    _approve(approve, {"action": "prepare_candidate", "task_id": task.task_id,
                       "workspace": str(target), "candidate_commit": task.candidate_commit})
    with workspace_write_scope(root) as root_lease, root_lease._mutex:
        with workspace_write_scope(target) as lease, lease._mutex:
            verify_worktree(initial, root, clean=True, cancelled=cancelled)
            if worktree_identity(root, target) != identity:
                raise ValueError("candidate worktree identity changed during approval")
            if _read_metadata(identity[3], "HEAD", 4096).decode("ascii").strip() != expected_head:
                raise ValueError("candidate worktree is no longer detached")
            _clean(root, target, cancelled)
            if not already_prepared:
                _git(root, target, "merge", "--ff-only", "--no-edit", "--no-gpg-sign",
                     task.candidate_commit, cancelled=cancelled)
            verify_worktree(task, root, clean=True, cancelled=cancelled)


def integrate_candidate(workspace, batch, *, writer_id, target, approve,
                        accept_evidence, validate, on_state, cancelled=None):
    """Validate in isolation, then request exact user approval before main update.

    Callbacks are trusted host code. on_state must durably save each record or
    raise before the next mutation. Uncertain outcomes preserve all worktrees.
    """
    root = resolve_workspace_root(workspace)
    records = deepcopy(batch["tasks"])
    target = _target_path(target)
    for record in records.values():
        source = resolve_workspace_root(record["task"]["workspace"])
        if target.is_relative_to(source) or source.is_relative_to(target):
            raise ValueError("integration worktree must be separate from task worktrees")
    writer = TaskSpec.restore(records[writer_id]["task"])
    candidate = records[writer_id]["candidate_commit"]
    if writer.role.name not in {"code", "docs"} or not writer.write_paths or candidate is None:
        raise ValueError("integration requires a writer candidate")
    if not all(callable(callback) for callback in (accept_evidence, validate, on_state)):
        raise ValueError("trusted evidence, validation and persistence callbacks required")
    selected = [writer_id]
    for role in ("test", "review"):
        matches = [key for key, record in records.items()
                   if record["task"]["role"]["name"] == role
                   and record["task"].get("candidate_from") == writer_id
                   and record["candidate_commit"] == candidate and record["status"] == "completed"]
        if not matches:
            raise ValueError("successful test and review on the same candidate required")
        selected.append(matches[0])

    def evidence():
        for key in selected:
            record = records[key]
            task = TaskSpec.restore(record["task"])
            if (record["status"] != "completed" or record["candidate_commit"] != candidate
                    or task.baseline_commit != writer.baseline_commit
                    or (task.parent_task_id, task.plan_version, task.plan_digest) !=
                    (writer.parent_task_id, writer.plan_version, writer.plan_digest)):
                raise ValueError("integration evidence binding mismatch")
            bound = replace(task, candidate_commit=candidate)
            verify_worktree(bound, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
            if record["snapshot_sha256"] != capture_snapshot(task.workspace, list(task.read_paths), cancelled=cancelled).fingerprint:
                raise ValueError("integration evidence snapshot changed")
            if accept_evidence(task, deepcopy(record)) is not True:
                raise ValueError("host rejected integration evidence")
            verify_worktree(bound, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
            if record["snapshot_sha256"] != capture_snapshot(task.workspace, list(task.read_paths), cancelled=cancelled).fingerprint:
                raise ValueError("integration evidence changed during acceptance")

    evidence()
    _clean(root, root, cancelled)
    main_head = _read_metadata(root / ".git", "HEAD", 4096)
    changed_paths = _parse_nul_paths(_git(root, root, "diff", "--name-only", "-z", "--no-renames",
                                          "--no-ext-diff", "--no-textconv", writer.baseline_commit, candidate, "--", cancelled=cancelled))
    state = {"contract": "codeatlas-integration/v1", "status": "creating", "workspace": str(target),
             "main_workspace": str(root), "main_head": main_head.decode("ascii").strip(),
             "changed_paths": changed_paths, "baseline_commit": writer.baseline_commit,
             "candidate_commit": candidate, "writer_id": writer_id}

    def save(status):
        state["status"] = status
        on_state(deepcopy(state))

    save("creating")
    try:
        create_worktree(root, target, writer.baseline_commit, task_id="integration", approve=approve, cancelled=cancelled)
        isolated = replace(writer, workspace=str(target), candidate_commit=candidate)
        save("integrating")
        with workspace_write_scope(root) as root_lease, root_lease._mutex:
            with workspace_write_scope(target) as target_lease, target_lease._mutex:
                initial = replace(writer, workspace=str(target))
                verify_worktree(initial, root, clean=True, cancelled=cancelled)
                _clean(root, target, cancelled)
                _git(root, target, "merge", "--ff-only", "--no-edit", "--no-gpg-sign", candidate, cancelled=cancelled)
        verify_worktree(isolated, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
        save("validating")
        if validate(Path(target), candidate) is not True:
            raise ValueError("post-integration validation failed")
        verify_worktree(isolated, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
        _clean(root, Path(target), cancelled)
        state["written_files"] = _written_files(target, changed_paths, cancelled)
        diff = _git(root, Path(target), "diff", "--no-ext-diff", "--no-textconv", writer.baseline_commit, candidate, "--", cancelled=cancelled)
        state["diff"] = diff.decode("utf-8", errors="replace")
        save("awaiting_approval")
        _approve(approve, dict(state, action="integrate_candidate", target=str(root)))
        with workspace_write_scope(root) as lease, lease._mutex:
            evidence()
            verify_worktree(isolated, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
            _clean(root, Path(target), cancelled)
            _clean(root, root, cancelled)
            save("applying")
            evidence()
            verify_worktree(isolated, root, clean=True, allowed_changes=writer.write_paths, cancelled=cancelled)
            _clean(root, root, cancelled)
            if _read_metadata(root / ".git", "HEAD", 4096) != main_head:
                raise ValueError("main branch changed during integration")
            _git(root, root, "merge", "--ff-only", "--no-edit", "--no-gpg-sign",
                 "--no-overwrite-ignore", candidate, cancelled=cancelled)
            if worktree_identity(root, root)[-1] != candidate:
                raise ValueError("main integration outcome uncertain")
            _clean(root, root, cancelled)
            if _written_files(root, changed_paths, cancelled) != state["written_files"]:
                raise ValueError("integrated file evidence differs from validated candidate")
        save("completed")
    except Exception:
        save("preserved")
        raise
    return deepcopy(state)
