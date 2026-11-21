"""Bounded Git observations using a controlled, temporary metadata directory.

Only object reads run against the source object store. Repository configuration,
hooks, attributes, replacement objects, alternates and global config are excluded.
"""

from __future__ import annotations

from contextlib import contextmanager
import configparser
from datetime import datetime, timezone
import difflib
import math
import os
from pathlib import Path
import re
import tempfile
import time

from app.execution.process import run_bounded_process
from app.policy.paths import (
    PathPolicyError, _check_existing_components, _relative_path,
    is_sensitive_path, resolve_workspace_path,
)
from app.tools.filesystem import _read_prefix
from app.tools.git import discover_repository
from app.tools.git_diff import _executable, _head, _prepare_metadata


MAX_HISTORY = 100
MAX_CONFLICTS = 100
MAX_OBJECT_BYTES = 128 * 1024
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SIDE = {1: "base", 2: "ours", 3: "theirs"}


def _observed(result, source):
    return {"source": source, "observed_at": datetime.now(timezone.utc).isoformat(), "truncated": False, **result}


def _failure(code, *, status="unavailable"):
    return {"status": status, "error": {"code": code}}


class _ObservationError(Exception):
    def __init__(self, result):
        self.result = result


def _budget(value, maximum, code):
    if type(value) is not int or not 1 <= value <= maximum:
        raise _ObservationError(_failure(code, status="denied"))


@contextmanager
def _reader(workspace_root, *, timeout_seconds=5, cancelled=None, deadline=None):
    discovered = discover_repository(workspace_root)
    if discovered["status"] != "ok":
        raise _ObservationError(discovered)
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise _ObservationError(_failure("invalid_timeout", status="denied"))
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise _ObservationError(_failure("invalid_timeout", status="denied"))
    expires = min(time.monotonic() + timeout_seconds, deadline) if deadline is not None else time.monotonic() + timeout_seconds
    if cancelled is not None and cancelled():
        raise _ObservationError(_failure("cancelled", status="cancelled"))
    if time.monotonic() >= expires:
        raise _ObservationError(_failure("timeout", status="timeout"))
    executable = _executable()
    if executable is None:
        raise _ObservationError(_failure("git_unavailable"))
    root = Path(discovered["root"])
    if Path(executable).resolve().is_relative_to(root):
        raise _ObservationError(_failure("untrusted_git_executable", status="denied"))
    with tempfile.TemporaryDirectory(prefix="codeatlas-git-inspect-") as directory:
        safe, objects = _prepare_metadata(root, directory)
        if cancelled is not None and cancelled():
            raise _ObservationError(_failure("cancelled", status="cancelled"))
        if time.monotonic() >= expires:
            raise _ObservationError(_failure("timeout", status="timeout"))
        command = [executable, "--no-pager", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-c", "core.attributesFile=" + os.devnull, "-c", "core.hooksPath=" + directory, "-c", "submodule.recurse=false", f"--git-dir={safe}", f"--work-tree={root}", "-C", str(root)]
        environment = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}
        environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_OBJECT_DIRECTORY": str(objects), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"})

        def execute(arguments, maximum=65536, input_bytes=b""):
            observed = run_bounded_process([*command, *arguments], environment=environment, input_bytes=input_bytes, timeout_seconds=timeout_seconds, max_output_bytes=maximum, cancelled=cancelled, deadline=expires)
            if observed.reason or observed.returncode != 0:
                reason = observed.reason or "git_failed"
                code = "output_budget_exhausted" if reason == "output_limit" else reason
                status = "budget_exhausted" if reason == "output_limit" else reason if reason in {"cancelled", "timeout"} else "error"
                raise _ObservationError(_failure(code, status=status))
            return observed.output

        yield root, safe, execute


def _guard(operation, source):
    try:
        result = operation()
    except _ObservationError as error:
        result = error.result
    except PathPolicyError as error:
        result = _failure(error.code, status="denied")
    except (OSError, ValueError, configparser.Error, UnicodeError):
        result = _failure("git_metadata_unavailable")
    return _observed(result, source)


def git_history(workspace_root, *, limit=50, timeout_seconds=5, cancelled=None, deadline=None):
    """Read at most 100 commits reachable from the current HEAD, with parents."""
    def observe():
        _budget(limit, MAX_HISTORY, "invalid_history_limit")
        with _reader(workspace_root, timeout_seconds=timeout_seconds, cancelled=cancelled, deadline=deadline) as (root, safe, execute):
            head = _head(safe)
            if head is None:
                return {"status": "ok", "repository": True, "head": None, "commits": [], "empty_reason": "unborn_head"}
            raw = execute(["log", "--topo-order", "--no-show-signature", "--no-decorate", "--encoding=UTF-8", f"--max-count={min(limit + 1, MAX_HISTORY)}", "--format=%H%x00%P%x00%at%x00%an%x00%s%x00", head, "--"])
            pieces = raw.split(b"\0")
            if pieces[-1].strip() or (len(pieces) - 1) % 5:
                raise ValueError("Invalid Git history output")
            commits = []
            for offset in range(0, len(pieces) - 1, 5):
                oid, parents, timestamp, author, subject = pieces[offset:offset + 5]
                oid = oid.lstrip(b"\n").decode("ascii")
                parents = parents.decode("ascii").split()
                if _OID.fullmatch(oid) is None or any(_OID.fullmatch(parent) is None for parent in parents) or not re.fullmatch(rb"[0-9]{1,12}", timestamp):
                    raise ValueError("Invalid Git history metadata")
                commits.append({"oid": oid, "parents": parents, "timestamp": int(timestamp), "author": author.decode("utf-8"), "subject": subject.decode("utf-8")})
            observed_ids = {commit["oid"] for commit in commits}
            truncated = len(commits) > limit or (len(commits) == MAX_HISTORY and any(parent not in observed_ids for commit in commits for parent in commit["parents"]))
            return {"status": "ok", "repository": True, "head": head, "commits": commits[:limit], "truncated": truncated}
    return _guard(observe, "git_head_history")


def _unmerged(root, raw):
    if not raw:
        return {}
    if not raw.endswith(b"\0"):
        raise ValueError("Invalid Git index output")
    files: dict[str, dict[str, dict[str, str | int]]] = {}
    for record in raw[:-1].split(b"\0"):
        matched = re.fullmatch(rb"(100644|100755) ([0-9a-f]{40}|[0-9a-f]{64}) ([123])\t(.+)", record, flags=re.DOTALL)
        if matched is None:
            raise ValueError("Unsupported Git conflict record")
        relative = _relative_path(matched.group(4).decode("utf-8"))
        if is_sensitive_path(relative):
            raise _ObservationError(_failure("sensitive_tracked_path", status="denied"))
        _check_existing_components(root / relative)
        if (root / relative).exists() and not (root / relative).is_file():
            raise ValueError("Unsupported Git conflict path")
        path = relative.as_posix()
        side = _SIDE[int(matched.group(3))]
        stages = files.setdefault(path, {})
        if side in stages:
            raise ValueError("Duplicate Git conflict stage")
        stages[side] = {"object_id": matched.group(2).decode("ascii"), "mode": matched.group(1).decode("ascii")}
    return files


def git_conflicts(workspace_root, path=None, *, limit=50, max_bytes=MAX_OBJECT_BYTES, timeout_seconds=5, cancelled=None, deadline=None):
    """List unmerged index paths, or read the requested path's three stages."""
    def observe():
        _budget(limit, MAX_CONFLICTS, "invalid_conflict_limit")
        _budget(max_bytes, MAX_OBJECT_BYTES, "invalid_output_budget")
        requested = None
        if path is not None:
            requested = _relative_path(path)
            if is_sensitive_path(requested):
                raise _ObservationError(_failure("sensitive_path", status="denied"))
            requested = requested.as_posix()
        with _reader(workspace_root, timeout_seconds=timeout_seconds, cancelled=cancelled, deadline=deadline) as (root, safe, execute):
            indexed = _unmerged(root, execute(["ls-files", "--unmerged", "-z"]))
            paths = [requested] if requested in indexed else [] if requested is not None else sorted(indexed)[:limit]
            files = [{"path": item, "available_sides": list(indexed[item]), "stages": indexed[item]} for item in paths]
            if requested is not None and files:
                stages = files[0]["stages"]
                object_ids = sorted({stage["object_id"] for stage in stages.values()})
                checked = execute(["cat-file", "--batch-check"], input_bytes=("\n".join(object_ids) + "\n").encode("ascii"))
                sizes = {}
                for record in checked.splitlines():
                    matched = re.fullmatch(rb"([0-9a-f]{40}|[0-9a-f]{64}) blob ([0-9]{1,15})", record)
                    if matched is None or matched.group(1).decode("ascii") not in object_ids:
                        raise ValueError("Invalid Git object metadata")
                    sizes[matched.group(1).decode("ascii")] = int(matched.group(2))
                if set(sizes) != set(object_ids):
                    raise ValueError("Incomplete Git object metadata")
                for side, stage in stages.items():
                    size = sizes[stage["object_id"]]
                    stage["size_bytes"] = size
                    if size > max_bytes:
                        stage.update({"status": "budget_exhausted", "truncated": True})
                        continue
                    content = execute(["cat-file", "blob", stage["object_id"]], max(1, max_bytes))
                    if len(content) != size:
                        raise ValueError("Git object changed")
                    try:
                        text = content.decode("utf-8")
                    except UnicodeError:
                        stage.update({"status": "denied", "error": {"code": "binary_file"}})
                        continue
                    if "\x00" in text:
                        stage.update({"status": "denied", "error": {"code": "binary_file"}})
                    else:
                        stage.update({"status": "ok", "content": text, "truncated": False})
            truncated = len(indexed) > limit if requested is None else any(stage.get("truncated", False) for item in files for stage in item["stages"].values())
            return {"status": "ok", "repository": True, "files": files, "truncated": truncated, "empty_reason": "path_not_conflicted" if requested is not None and not files else "no_conflicts" if not files else None}
    return _guard(observe, "git_unmerged_index")


def conflict_patch_draft(workspace_root, path, side, *, max_bytes=64 * 1024, timeout_seconds=5, cancelled=None, deadline=None):
    """Build a normal patch request from a stage selection; never apply it."""
    def draft():
        _budget(max_bytes, 64 * 1024, "invalid_output_budget")
        if side not in _SIDE.values():
            return _failure("invalid_conflict_side", status="denied")
        observed = git_conflicts(workspace_root, path, max_bytes=max_bytes, timeout_seconds=timeout_seconds, cancelled=cancelled, deadline=deadline)
        if observed["status"] != "ok":
            return observed
        if not observed["files"]:
            return _failure("path_not_conflicted", status="denied")
        stage = observed["files"][0]["stages"].get(side)
        if stage is None:
            return _failure("conflict_stage_missing", status="unavailable")
        if stage.get("status") != "ok":
            return _failure("conflict_stage_unavailable", status=stage.get("status", "unavailable"))
        target = resolve_workspace_path(workspace_root, path, expect="file")
        original = _read_prefix(target, max_bytes, cancelled=cancelled, deadline=deadline)
        if original["status"] in {"cancelled", "timeout"}:
            return _failure(original["status"], status=original["status"])
        if original["status"] != "ok" or original.get("truncated"):
            return _failure("working_file_unavailable", status="denied")
        normalized_path = observed["files"][0]["path"]
        replacement = stage["content"]
        if cancelled is not None and cancelled():
            return _failure("cancelled", status="cancelled")
        if original["text"] == replacement:
            return _failure("empty_patch", status="denied")
        delta = difflib.unified_diff(original["text"].splitlines(keepends=True), replacement.splitlines(keepends=True), fromfile="a/" + normalized_path, tofile="b/" + normalized_path)
        diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in delta)
        return {"status": "draft", "selected_side": side, "patch": {"changes": [{"path": normalized_path, "base_sha256": original["sha256"], "content": replacement}]}, "diff": diff, "requires_approval": True}
    return _guard(draft, "git_conflict_patch_draft")
