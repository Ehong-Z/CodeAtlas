"""Host-approved compensating commits for completed integrations."""

from copy import deepcopy
import re
from types import SimpleNamespace

from app.agent.integration import _approve, _clean, _git, _written_files
from app.agent.worktree import verify_worktree, worktree_identity
from app.agent.worktree_lifecycle import _target_path, create_worktree
from app.core.workspace_lock import workspace_write_scope
from app.policy.paths import resolve_workspace_root
from app.tools.git_diff import _parse_index_paths, _parse_nul_paths, _read_metadata


class RollbackConflict(ValueError):
    def __init__(self, details):
        super().__init__("rollback conflicts with later changes; preserve workspace and inspect diff")
        self.details = deepcopy(details)


def rollback_integration(workspace, integration, *, target, approve, accept_record,
                         validate, on_state, cancelled=None):
    """Create, validate and approve an inverse commit without rewriting history.

    The trusted host must authenticate the completed integration record and
    durably persist each state. Interrupted operations must never be replayed.
    """
    root = resolve_workspace_root(workspace)
    original = deepcopy(integration)
    if (not isinstance(original, dict) or original.get("contract") != "codeatlas-integration/v1"
            or original.get("status") != "completed" or original.get("main_workspace") != str(root)):
        raise ValueError("rollback requires a completed integration record for this workspace")
    if not all(callable(callback) for callback in (accept_record, validate, on_state)):
        raise ValueError("trusted record, validation and persistence callbacks required")
    baseline = original.get("baseline_commit")
    candidate = original.get("candidate_commit")
    if not isinstance(baseline, str) or not isinstance(candidate, str):
        raise ValueError("rollback requires full commit identities")
    for commit in (baseline, candidate):
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise ValueError("rollback requires full commit identities")
        _git(root, root, "rev-parse", "--verify", "--end-of-options", commit + "^{commit}", cancelled=cancelled)
    if baseline == candidate:
        raise ValueError("integration contains no changes")
    _git(root, root, "merge-base", "--is-ancestor", baseline, candidate, cancelled=cancelled)
    paths = _parse_nul_paths(_git(root, root, "diff", "--name-only", "-z", "--no-renames",
                                  "--no-ext-diff", "--no-textconv", baseline, candidate, "--", cancelled=cancelled))
    if not paths or paths != original.get("changed_paths"):
        raise ValueError("integration changed-path record does not match commits")
    expected_files = original.get("written_files")
    if (not isinstance(expected_files, list) or len(expected_files) != len(paths)
            or [item.get("path") for item in expected_files if isinstance(item, dict)] != paths):
        raise ValueError("integration record lacks written-file evidence")
    for commit in (baseline, candidate):
        _parse_index_paths(root, _git(root, root, "ls-tree", "-r", "-z", commit, "--", *paths, cancelled=cancelled), tree=True)
    destination = _target_path(target)
    if destination.exists():
        raise ValueError("rollback target exists; inspect saved receipt instead of replaying")
    source = _target_path(original["workspace"])
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("rollback worktree must be separate from integration worktree")
    main_head = _read_metadata(root / ".git", "HEAD", 4096)
    if main_head.decode("ascii").strip() != original.get("main_head"):
        raise ValueError("integration target branch changed")
    current = worktree_identity(root, root)[-1]
    _git(root, root, "merge-base", "--is-ancestor", candidate, current, cancelled=cancelled)
    state = {"contract": "codeatlas-rollback/v1", "status": "checking", "workspace": str(destination),
             "main_workspace": str(root), "main_head": main_head.decode("ascii").strip(),
             "baseline_commit": baseline, "candidate_commit": candidate, "from_commit": current,
             "changed_paths": paths, "writer_id": original["writer_id"], "external_effects_reversed": False}

    def save(status):
        state["status"] = status
        on_state(deepcopy(state))

    def guard():
        if (_read_metadata(root / ".git", "HEAD", 4096) != main_head
                or worktree_identity(root, root)[-1] != current):
            raise ValueError("main branch or commit changed during rollback")
        commits = _git(root, root, "log", "--full-history", "--format=%H", candidate + ".." + current,
                       "--", *paths, cancelled=cancelled).decode("ascii").splitlines()
        committed = _git(root, root, "diff", "--name-only", "-z", "--no-ext-diff", "--no-textconv",
                         candidate, current, "--", *paths, cancelled=cancelled)
        dirty = _git(root, root, "status", "--porcelain=v1", "--untracked-files=all", cancelled=cancelled)
        index = _git(root, root, "ls-files", "-v", "-z", "--", *paths, cancelled=cancelled)
        hidden = any(not entry.startswith(b"H ") for entry in index.split(b"\0") if entry)
        files_changed = False
        if not (commits or committed or dirty or hidden):
            files_changed = _written_files(root, paths, cancelled) != expected_files
        if commits or committed or dirty or hidden or files_changed:
            diff = _git(root, root, "diff", "--no-ext-diff", "--no-textconv", candidate,
                        "--", *paths, cancelled=cancelled).decode("utf-8", errors="replace")
            raise RollbackConflict({"paths": paths, "later_commits": commits,
                                    "workspace_dirty": bool(dirty), "index_flags_unsupported": hidden,
                                    "written_files_changed": files_changed, "diff": diff})
        _parse_index_paths(root, _git(root, root, "ls-tree", "-r", "-z", current, "--", *paths, cancelled=cancelled), tree=True)

    isolated = SimpleNamespace(workspace=str(destination), baseline_commit=current, candidate_commit=None,
                               write_paths=(), role=SimpleNamespace(name="explore"))

    def verify_inverse():
        verify_worktree(isolated, root, clean=True, cancelled=cancelled)
        _clean(root, destination, cancelled)
        inverse = isolated.candidate_commit
        if _read_metadata(worktree_identity(root, destination)[3], "HEAD", 4096).decode("ascii").strip() != inverse:
            raise ValueError("rollback requires detached HEAD")
        parent = _git(root, destination, "rev-list", "--parents", "-n", "1", inverse, cancelled=cancelled).decode("ascii").split()
        if parent != [inverse, current]:
            raise ValueError("rollback commit parent changed")
        changed = _parse_nul_paths(_git(root, destination, "diff", "--name-only", "-z", "--no-renames",
                                        "--no-ext-diff", "--no-textconv", current, inverse, "--", cancelled=cancelled))
        if changed != paths or _git(root, destination, "diff", "--name-only", "-z", "--no-ext-diff",
                                     "--no-textconv", baseline, inverse, "--", *paths, cancelled=cancelled):
            raise ValueError("rollback commit does not exactly undo integrated paths")

    save("checking")
    try:
        guard()
        if accept_record(deepcopy(original)) is not True:
            raise ValueError("host rejected integration record")
        guard()
        save("creating")
        create_worktree(root, destination, current, task_id="rollback", approve=approve, cancelled=cancelled)
        guard()
        verify_worktree(isolated, root, clean=True, cancelled=cancelled)
        inverse_diff = _git(root, destination, "diff", "--no-ext-diff", "--no-textconv", candidate,
                            baseline, "--", *paths, cancelled=cancelled).decode("utf-8", errors="replace")
        state["diff"] = inverse_diff
        save("awaiting_checkpoint_approval")
        _approve(approve, dict(state, action="rollback_checkpoint", operations=["restore_scoped_paths", "commit"]))
        with workspace_write_scope(root) as root_lease, root_lease._mutex:
            with workspace_write_scope(destination) as lease, lease._mutex:
                guard()
                verify_worktree(isolated, root, clean=True, cancelled=cancelled)
                _clean(root, destination, cancelled)
                save("checkpointing")
                guard()
                verify_worktree(isolated, root, clean=True, cancelled=cancelled)
                _clean(root, destination, cancelled)
                private = worktree_identity(root, destination)[3]
                if _read_metadata(private, "HEAD", 4096).decode("ascii").strip() != current:
                    raise ValueError("rollback requires detached HEAD")
                _git(root, destination, "restore", "--source=" + baseline, "--staged", "--worktree",
                     "--", *paths, cancelled=cancelled)
                _git(root, destination, "-c", "commit.gpgSign=false", "commit", "--no-gpg-sign",
                     "-m", "CodeAtlas rollback " + candidate, cancelled=cancelled)
                inverse = worktree_identity(root, destination)[-1]
                isolated.candidate_commit = inverse
                state["rollback_commit"] = inverse
                verify_inverse()
        save("validating")
        if validate(destination, inverse) is not True:
            raise ValueError("rollback validation failed")
        guard()
        verify_inverse()
        save("awaiting_approval")
        _approve(approve, dict(state, action="apply_rollback", target=str(root)))
        with workspace_write_scope(root) as root_lease, root_lease._mutex:
            with workspace_write_scope(destination) as lease, lease._mutex:
                guard()
                verify_inverse()
                save("applying")
                guard()
                verify_inverse()
                _git(root, root, "merge", "--ff-only", "--no-edit", "--no-gpg-sign",
                     "--no-overwrite-ignore", inverse, cancelled=cancelled)
                if worktree_identity(root, root)[-1] != inverse:
                    raise ValueError("rollback outcome uncertain; preserve evidence")
                _clean(root, root, cancelled)
        save("completed")
    except Exception as error:
        state["failed_stage"] = state["status"]
        if isinstance(error, RollbackConflict):
            state["conflict"] = deepcopy(error.details)
        state["error_code"] = "rollback_conflict" if isinstance(error, RollbackConflict) else "rollback_not_completed"
        save("preserved")
        raise
    return deepcopy(state)


def inspect_rollback(workspace, record, *, cancelled=None):
    """Reconcile a durable receipt with Git without granting or replaying writes."""
    root = resolve_workspace_root(workspace)
    saved = deepcopy(record)
    if (not isinstance(saved, dict) or saved.get("contract") != "codeatlas-rollback/v1"
            or saved.get("main_workspace") != str(root)):
        raise ValueError("rollback receipt belongs to another workspace")
    before = saved.get("from_commit")
    inverse = saved.get("rollback_commit")
    for commit in (before, inverse):
        if commit is not None and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit)):
            raise ValueError("invalid rollback receipt commit")
    identity = worktree_identity(root, root)
    branch = _read_metadata(root / ".git", "HEAD", 4096).decode("ascii").strip()
    status = "unknown"
    if branch == saved.get("main_head"):
        if inverse is not None and identity[-1] == inverse:
            parents = _git(root, root, "rev-list", "--parents", "-n", "1", inverse, cancelled=cancelled).decode("ascii").split()
            if parents == [inverse, before]:
                status = "applied"
        elif before is not None and identity[-1] == before:
            status = "not_applied"
        else:
            status = "diverged"
    dirty = bool(_git(root, root, "status", "--porcelain=v1", "--untracked-files=all", cancelled=cancelled))
    if (worktree_identity(root, root) != identity
            or _read_metadata(root / ".git", "HEAD", 4096).decode("ascii").strip() != branch):
        status = "unknown"
    return {"status": status, "observed_commit": identity[-1], "workspace_dirty": dirty,
            "saved_status": saved.get("status"), "approval_restored": False}
