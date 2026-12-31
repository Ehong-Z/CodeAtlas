import os
import time
from collections import deque
from pathlib import Path

from app.policy.paths import PathPolicyError, display_workspace_path, resolve_workspace_path, resolve_workspace_root
from app.tools.filesystem import (
    BINARY_PROBE_BYTES,
    DEFAULT_MAX_BYTES,
    MAX_SCAN_ENTRIES,
    SKIPPED_DIRECTORY_NAMES,
    _abort_result,
    _abort_status,
    _entry_kind,
    _read_prefix,
    _relative_child,
    _validate_deadline,
)


DEFAULT_MAX_RESULTS = 100
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_OUTPUT_CHARS = 20000
MAX_MAX_RESULTS = 5000
MAX_MAX_FILES = 2000
MAX_MAX_OUTPUT_CHARS = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
DEFAULT_TIME_BUDGET_SECONDS = 10.0
MAX_QUERY_CHARS = 4096
MAX_MATCH_TEXT_CHARS = 400


def _error(error):
    if isinstance(error, PathPolicyError):
        return {"status": "denied", "error": {"code": error.code, "message": str(error)}}
    return {"status": "error", "error": {"code": "search_error", "message": str(error)}}


def _iter_files(root, target, *, max_files, cancelled, deadline, state):
    queue = deque([target])
    while queue and state["files_scanned"] < max_files:
        abort = _abort_status(cancelled, deadline)
        if abort:
            state["abort"] = abort
            return
        current = queue.popleft()
        try:
            iterator = os.scandir(current)
        except OSError:
            continue
        with iterator:
            for entry in iterator:
                abort = _abort_status(cancelled, deadline)
                if abort:
                    state["abort"] = abort
                    return
                state["scanned_entries"] += 1
                if state["scanned_entries"] > MAX_SCAN_ENTRIES:
                    state["truncated"] = True
                    return
                kind = _entry_kind(entry)
                if kind is None:
                    continue
                relative = _relative_child(root, Path(entry.path))
                if kind == "directory" and relative.name.lower() in SKIPPED_DIRECTORY_NAMES:
                    continue
                try:
                    resolved = resolve_workspace_path(root, relative, expect=kind)
                except PathPolicyError:
                    continue
                if kind == "directory":
                    queue.append(resolved)
                    continue
                state["files_scanned"] += 1
                yield resolved
                if state["files_scanned"] >= max_files:
                    state["truncated"] = True
                    return


def _match_output_cost(item):
    return len(item["path"]) + len(item["text"]) + 64


def search_text(
    workspace_root,
    query,
    path=".",
    *,
    max_results=DEFAULT_MAX_RESULTS,
    max_files=DEFAULT_MAX_FILES,
    max_output_chars=DEFAULT_MAX_OUTPUT_CHARS,
    cancelled=None,
    deadline=None,
):
    try:
        if not isinstance(query, str) or not query:
            raise ValueError("query must not be empty.")
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query length must not exceed {MAX_QUERY_CHARS}.")
        if type(max_results) is not int or not 1 <= max_results <= MAX_MAX_RESULTS:
            raise ValueError(f"max_results must be from 1 to {MAX_MAX_RESULTS}.")
        if type(max_files) is not int or not 1 <= max_files <= MAX_MAX_FILES:
            raise ValueError(f"max_files must be from 1 to {MAX_MAX_FILES}.")
        if type(max_output_chars) is not int or not 1 <= max_output_chars <= MAX_MAX_OUTPUT_CHARS:
            raise ValueError(f"max_output_chars must be from 1 to {MAX_MAX_OUTPUT_CHARS}.")
        _validate_deadline(deadline)
        root = resolve_workspace_root(workspace_root)
        target = resolve_workspace_path(root, path)
        display_path = display_workspace_path(root, target)
        if any(part.lower() in SKIPPED_DIRECTORY_NAMES for part in target.relative_to(root).parts):
            raise PathPolicyError("internal_path", "Searching internal run records and cache directories is denied by default.")
        if deadline is None:
            deadline = time.monotonic() + DEFAULT_TIME_BUDGET_SECONDS
        abort = _abort_status(cancelled, deadline)
        if abort:
            return _abort_result(abort, path=display_path, matches=[])

        matches: list[dict[str, object]] = []
        output_chars = 0
        total_bytes = 0
        stop_search = False
        state = {"scanned_entries": 1, "files_scanned": 0, "truncated": False, "abort": None}
        candidates = (target,) if target.is_file() else _iter_files(
            root,
            target,
            max_files=max_files,
            cancelled=cancelled,
            deadline=deadline,
            state=state,
        )
        if target.is_file():
            state["files_scanned"] = 1

        for candidate in candidates:
            abort = _abort_status(cancelled, deadline)
            if abort:
                state["abort"] = abort
                break
            remaining = MAX_TOTAL_BYTES - total_bytes
            if remaining < BINARY_PROBE_BYTES:
                state["truncated"] = True
                break
            try:
                evidence = _read_prefix(
                    candidate,
                    min(DEFAULT_MAX_BYTES, remaining),
                    cancelled=cancelled,
                    deadline=deadline,
                )
            except (OSError, ValueError):
                continue
            total_bytes += evidence.get("bytes_read", 0)
            if evidence["status"] in {"cancelled", "timeout"}:
                state["abort"] = evidence["status"]
                break
            if evidence["status"] != "ok":
                continue
            state["truncated"] = state["truncated"] or evidence["truncated"]
            relative_path = display_workspace_path(root, candidate)
            for line_number, line in enumerate(evidence["text"].splitlines(), start=1):
                abort = _abort_status(cancelled, deadline)
                if abort:
                    state["abort"] = abort
                    break
                column = line.find(query)
                if column < 0:
                    continue
                item = {
                    "path": relative_path,
                    "line": line_number,
                    "column": column + 1,
                    "text": line[:MAX_MATCH_TEXT_CHARS],
                }
                cost = _match_output_cost(item)
                if len(matches) >= max_results or output_chars + cost > max_output_chars:
                    state["truncated"] = True
                    stop_search = True
                    break
                matches.append(item)
                output_chars += cost
            if state["abort"] or stop_search:
                break

        if state["abort"]:
            return _abort_result(
                state["abort"],
                path=display_path,
                matches=matches,
                files_scanned=state["files_scanned"],
                bytes_read=total_bytes,
            ) | {"scanned_entries": state["scanned_entries"], "truncated": True}
        return {
            "status": "ok",
            "path": display_path,
            "query": query,
            "matches": matches,
            "files_scanned": state["files_scanned"],
            "scanned_entries": state["scanned_entries"],
            "bytes_read": total_bytes,
            "truncated": state["truncated"],
        }
    except (PathPolicyError, OSError, ValueError) as error:
        return _error(error)
