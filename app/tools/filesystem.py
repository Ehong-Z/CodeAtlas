import codecs
import hashlib
import math
import os
import time
from pathlib import Path

from app.policy.paths import (
    PathPolicyError,
    display_workspace_path,
    is_sensitive_path,
    resolve_workspace_path,
    resolve_workspace_root,
)


DEFAULT_MAX_ENTRIES = 200
MAX_MAX_ENTRIES = 5000
DEFAULT_MAX_BYTES = 128 * 1024
MAX_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_LINES = 2000
MAX_MAX_LINES = 10000
MAX_SCAN_ENTRIES = 10000
READ_CHUNK_SIZE = 64 * 1024
BINARY_PROBE_BYTES = 8192

SKIPPED_DIRECTORY_NAMES = frozenset(
    {
        ".codeatlas",
        ".coding-agent",
        ".git",
        ".hg",
        ".mypy_cache",
        ".nox",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tox",
        "__pycache__",
    }
)


def _error(error, *, path=None):
    if isinstance(error, PathPolicyError):
        result = {"status": "denied", "error": {"code": error.code, "message": str(error)}}
    else:
        result = {"status": "error", "error": {"code": "tool_error", "message": str(error)}}
    if path is not None:
        result["path"] = path
    return result


def _validate_deadline(deadline):
    if deadline is None:
        return
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("deadline must be a monotonic timestamp.")


def _abort_status(cancelled, deadline):
    if cancelled is not None and cancelled():
        return "cancelled"
    if deadline is not None and time.monotonic() >= deadline:
        return "timeout"
    return None


def _abort_result(status, *, path=None, entries=None, matches=None, files_scanned=0, bytes_read=0):
    result = {
        "status": status,
        "error": {
            "code": status,
            "message": "Operation cancelled." if status == "cancelled" else "Operation time budget exceeded.",
        },
    }
    if path is not None:
        result["path"] = path
    if entries is not None:
        result["entries"] = entries
    if matches is not None:
        result["matches"] = matches
    if files_scanned:
        result["files_scanned"] = files_scanned
    if bytes_read:
        result["bytes_read"] = bytes_read
    return result


def _relative_child(root, child):
    try:
        return child.relative_to(root)
    except ValueError:
        raise PathPolicyError("path_outside_workspace", "Target paths must be within the workspace.") from None


def _entry_kind(entry):
    try:
        if entry.is_dir(follow_symlinks=False):
            return "directory"
        if entry.is_file(follow_symlinks=False):
            return "file"
    except OSError:
        return None
    return None


def list_files(
    workspace_root,
    path=".",
    *,
    max_entries=DEFAULT_MAX_ENTRIES,
    cancelled=None,
    deadline=None,
):
    try:
        if type(max_entries) is not int or not 1 <= max_entries <= MAX_MAX_ENTRIES:
            raise ValueError(f"max_entries must be from 1 to {MAX_MAX_ENTRIES}.")
        _validate_deadline(deadline)
        root = resolve_workspace_root(workspace_root)
        target = resolve_workspace_path(root, path, expect="directory")
        display_path = display_workspace_path(root, target)
        abort = _abort_status(cancelled, deadline)
        if abort:
            return _abort_result(abort, path=display_path, entries=[])

        entries: list[dict[str, object]] = []
        skipped = 0
        scanned_entries = 0
        scan_limit = min(MAX_SCAN_ENTRIES, max_entries + 1)
        with os.scandir(target) as iterator:
            for entry in iterator:
                abort = _abort_status(cancelled, deadline)
                if abort:
                    return _abort_result(abort, path=display_path, entries=entries) | {
                        "scanned_entries": scanned_entries,
                        "skipped": skipped,
                    }
                if scanned_entries >= scan_limit:
                    break
                scanned_entries += 1
                kind = _entry_kind(entry)
                if kind is None:
                    skipped += 1
                    continue
                relative = _relative_child(root, Path(entry.path))
                if kind == "directory" and relative.name.lower() in SKIPPED_DIRECTORY_NAMES:
                    skipped += 1
                    continue
                try:
                    resolved = resolve_workspace_path(root, relative, expect=kind)
                except PathPolicyError:
                    skipped += 1
                    continue
                if is_sensitive_path(relative):
                    skipped += 1
                    continue
                if len(entries) < max_entries:
                    entries.append({"path": display_workspace_path(root, resolved), "type": kind})

        return {
            "status": "ok",
            "path": display_path,
            "entries": entries,
            "truncated": scanned_entries > max_entries or scanned_entries >= scan_limit,
            "scanned_entries": scanned_entries,
            "skipped": skipped,
        }
    except (PathPolicyError, OSError, ValueError) as error:
        return _error(error)


def _read_prefix(target, max_bytes, *, cancelled=None, deadline=None):
    """Read bounded bytes and retain only the requested content prefix."""
    file_size = target.stat().st_size
    content_limit = min(max_bytes, file_size)
    probe_limit = content_limit
    content = bytearray()
    probe = bytearray()
    digest = hashlib.sha256()
    bytes_seen = 0
    with target.open("rb") as stream:
        while bytes_seen < probe_limit:
            abort = _abort_status(cancelled, deadline)
            if abort:
                return {"status": abort, "bytes_read": len(content)}
            chunk = stream.read(min(READ_CHUNK_SIZE, probe_limit - bytes_seen))
            if not chunk:
                break
            bytes_seen += len(chunk)
            if len(probe) < BINARY_PROBE_BYTES:
                probe.extend(chunk[: BINARY_PROBE_BYTES - len(probe)])
            if len(content) < content_limit:
                part = chunk[: content_limit - len(content)]
                content.extend(part)
                digest.update(part)

    if b"\x00" in probe:
        return {"status": "binary", "size_bytes": file_size, "bytes_read": len(content)}

    truncated = file_size > max_bytes
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        text = decoder.decode(bytes(content), final=not truncated)
    except UnicodeDecodeError:
        return {"status": "binary", "size_bytes": file_size, "bytes_read": len(content)}
    return {
        "status": "ok",
        "text": text,
        "size_bytes": file_size,
        "bytes_read": len(content),
        "sha256": digest.hexdigest(),
        "sha256_scope": "read_prefix" if truncated else "full_file",
        "truncated": truncated,
    }


def read_file(
    workspace_root,
    path,
    *,
    max_bytes=DEFAULT_MAX_BYTES,
    start_line=1,
    max_lines=DEFAULT_MAX_LINES,
    cancelled=None,
    deadline=None,
):
    try:
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_MAX_BYTES:
            raise ValueError(f"max_bytes must be from 1 to {MAX_MAX_BYTES}.")
        if type(start_line) is not int or start_line < 1:
            raise ValueError("start_line must be a positive integer.")
        if type(max_lines) is not int or not 1 <= max_lines <= MAX_MAX_LINES:
            raise ValueError(f"max_lines must be from 1 to {MAX_MAX_LINES}.")
        _validate_deadline(deadline)
        root = resolve_workspace_root(workspace_root)
        target = resolve_workspace_path(root, path, expect="file")
        display_path = display_workspace_path(root, target)
        abort = _abort_status(cancelled, deadline)
        if abort:
            return _abort_result(abort, path=display_path)

        evidence = _read_prefix(target, max_bytes, cancelled=cancelled, deadline=deadline)
        if evidence["status"] in {"cancelled", "timeout"}:
            return _abort_result(evidence["status"], path=display_path, bytes_read=evidence.get("bytes_read", 0))
        if evidence["status"] == "binary":
            return {
                "status": "denied",
                "path": display_path,
                "size_bytes": evidence["size_bytes"],
                "error": {"code": "binary_file", "message": "Reading binary files is denied by default."},
            }

        all_lines = evidence["text"].splitlines()
        begin = start_line - 1
        selected = all_lines[begin : begin + max_lines]
        numbered = [{"line": number, "text": line} for number, line in enumerate(selected, start=start_line)]
        end_line = start_line + len(selected) - 1 if selected else start_line - 1
        return {
            "status": "ok",
            "path": display_path,
            "content": "\n".join(item["text"] for item in numbered),
            "lines": numbered,
            "start_line": start_line,
            "end_line": end_line,
            "truncated": evidence["truncated"] or begin + max_lines < len(all_lines),
            "size_bytes": evidence["size_bytes"],
            "bytes_read": evidence["bytes_read"],
            "sha256": evidence["sha256"],
            "sha256_scope": evidence["sha256_scope"],
        }
    except (PathPolicyError, OSError, ValueError) as error:
        return _error(error)
