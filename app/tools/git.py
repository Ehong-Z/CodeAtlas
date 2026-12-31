import configparser
import json
import math
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from app.policy.paths import PathPolicyError, _is_reparse_point, _relative_path, is_sensitive_path, resolve_workspace_root

MAX_OUTPUT_CHARS = 20000
MAX_CAPTURE_BYTES = 64 * 1024


def discover_repository(workspace_root):
    try:
        root = resolve_workspace_root(workspace_root)
        marker = root / ".git"
        if not marker.exists():
            return {"status": "unavailable", "root": str(root), "repository": False, "error": {"code": "not_repository", "message": "The workspace is not a Git repository."}}
        if _is_reparse_point(marker):
            return {"status": "denied", "root": str(root), "repository": False, "error": {"code": "reparse_point", "message": "Access to Git metadata paths is denied by default."}}
        if not marker.is_dir():
            return {"status": "unavailable", "root": str(root), "repository": False, "error": {"code": "unsupported_repository_layout", "message": "Phase 1 supports only Git metadata directories at the workspace root."}}
        return {"status": "ok", "root": str(root), "repository_root": str(root), "repository": True}
    except PathPolicyError as error:
        return {"status": "denied", "error": {"code": error.code, "message": str(error)}}


def _safe_status(output):
    records = output.split(b"\0")[:-1]
    safe = []
    position = 0
    while position < len(records):
        record = records[position]
        position += 1
        if record.startswith(b"##"):
            safe.append(record.decode("utf-8", errors="replace"))
            continue
        if len(record) < 4 or record[2:3] != b" ":
            continue
        status = record[:2].decode("ascii", errors="replace")
        paths = [record[3:].decode("utf-8", errors="replace")]
        if "R" in status or "C" in status:
            if position >= len(records):
                break
            paths.insert(0, records[position].decode("utf-8", errors="replace"))
            position += 1
        if any(is_sensitive_path(Path(path)) for path in paths):
            continue
        rendered = [json.dumps(path, ensure_ascii=False) if any(character.isspace() or character in '\\"' or ord(character) < 32 for character in path) else path for path in paths]
        safe.append(f"{status} {' -> '.join(rendered)}")
    return "\n".join(safe) + ("\n" if safe else "")


def _capture_status(process, *, cancelled, deadline):
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
    stopped = threading.Event()
    read_failed = threading.Event()

    def enqueue(chunk):
        while not stopped.is_set():
            try:
                chunks.put(chunk, timeout=0.05)
                return
            except queue.Full:
                continue

    def read_output():
        try:
            while not stopped.is_set():
                chunk = process.stdout.read1(4096)
                if not chunk:
                    break
                enqueue(chunk)
        except OSError:
            read_failed.set()
        finally:
            enqueue(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    output = bytearray()
    truncated = False
    failure = None
    try:
        while True:
            if cancelled is not None and cancelled():
                failure = "cancelled"
                break
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                failure = "timeout"
                break
            try:
                chunk = chunks.get(timeout=min(0.05, remaining_seconds))
            except queue.Empty:
                continue
            if chunk is None:
                if read_failed.is_set():
                    failure = "git_failed"
                    break
                if process.poll() is not None:
                    break
                while process.poll() is None:
                    if cancelled is not None and cancelled():
                        failure = "cancelled"
                        break
                    remaining_seconds = deadline - time.monotonic()
                    if remaining_seconds <= 0:
                        failure = "timeout"
                        break
                    try:
                        process.wait(timeout=min(0.05, remaining_seconds))
                    except subprocess.TimeoutExpired:
                        continue
                break
            remaining_bytes = MAX_CAPTURE_BYTES - len(output)
            output.extend(chunk[:remaining_bytes])
            if len(chunk) > remaining_bytes:
                truncated = True
                break
    finally:
        stopped.set()
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        process.wait()
        reader.join(timeout=1)
        process.stdout.close()
    return bytes(output), truncated, failure


def _prepare_status_metadata(root, directory):
    from app.tools.git_diff import _prepare_metadata, _read_metadata

    safe, objects = _prepare_metadata(root, directory)
    original_head = _read_metadata(root / ".git", "HEAD", 4096).decode("utf-8").strip()
    if original_head.startswith("ref: refs/"):
        reference = original_head[5:]
        if "\\" in reference:
            raise ValueError("Invalid Git reference path.")
        relative = _relative_path(reference)
        resolved_head = _read_metadata(safe, "HEAD", 4096).decode("ascii").strip()
        if not resolved_head.startswith("ref: "):
            target = safe / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(resolved_head + "\n", encoding="ascii")
        (safe / "HEAD").write_text(original_head + "\n", encoding="utf-8")
    return safe, objects


def git_status(workspace_root, *, timeout_seconds=5, cancelled=None, deadline=None):
    discovered = discover_repository(workspace_root)
    if discovered["status"] != "ok":
        return discovered
    if cancelled is not None and cancelled():
        return {"status": "cancelled", "root": discovered["root"], "repository": True, "error": {"code": "cancelled", "message": "Operation cancelled."}}
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "invalid_timeout", "message": "Invalid Git status timeout."}}
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "invalid_timeout", "message": "Invalid Git status deadline."}}
    operation_deadline = time.monotonic() + timeout_seconds
    if deadline is not None:
        operation_deadline = min(operation_deadline, deadline)
    if time.monotonic() >= operation_deadline:
        return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "timeout", "message": "Git status check timed out."}}
    from app.tools.git_diff import _executable

    executable = _executable()
    if executable is None:
        return {"status": "unavailable", "root": discovered["root"], "repository": True, "error": {"code": "git_unavailable", "message": "Git executable unavailable."}}
    root = Path(discovered["root"])
    if Path(executable).resolve().is_relative_to(root):
        return {"status": "denied", "root": discovered["root"], "repository": True, "error": {"code": "untrusted_git_executable", "message": "The Git executable must be outside the workspace."}}
    try:
        with tempfile.TemporaryDirectory(prefix="codeatlas-git-status-") as directory:
            safe, objects = _prepare_status_metadata(root, directory)
            if cancelled is not None and cancelled():
                return {"status": "cancelled", "root": discovered["root"], "repository": True, "error": {"code": "cancelled", "message": "Operation cancelled."}}
            if time.monotonic() >= operation_deadline:
                return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "timeout", "message": "Git status check timed out."}}
            command = [executable, "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.attributesFile=" + os.devnull, "-c", "core.hooksPath=" + directory, "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false", f"--git-dir={safe}", f"--work-tree={root}", "-C", str(root), "status", "--short", "--branch", "--porcelain=v1", "-z", "--ignore-submodules=all"]
            environment = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}
            environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_OBJECT_DIRECTORY": str(objects), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"})
            process = subprocess.Popen(command, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, shell=False, env=environment)
            captured, truncated, failure = _capture_status(process, cancelled=cancelled, deadline=operation_deadline)
    except FileNotFoundError:
        return {"status": "unavailable", "root": discovered["root"], "repository": True, "error": {"code": "git_unavailable", "message": "Git executable unavailable."}}
    except OSError:
        return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "git_failed", "message": "Git status check failed."}}
    except (ValueError, configparser.Error, UnicodeError, PathPolicyError):
        return {"status": "unavailable", "root": discovered["root"], "repository": True, "error": {"code": "git_metadata_unavailable", "message": "Git metadata cannot be read safely."}}
    if failure is not None:
        messages = {"cancelled": "Operation cancelled.", "timeout": "Git status check timed out.", "git_failed": "Git status check failed."}
        return {"status": "cancelled" if failure == "cancelled" else "error", "root": discovered["root"], "repository": True, "error": {"code": failure, "message": messages[failure]}}
    if cancelled is not None and cancelled():
        return {"status": "cancelled", "root": discovered["root"], "repository": True, "error": {"code": "cancelled", "message": "Operation cancelled."}}
    if process.returncode != 0 and not truncated:
        return {"status": "error", "root": discovered["root"], "repository": True, "error": {"code": "git_failed", "message": "Git status check failed."}}
    output = _safe_status(captured)
    return {"status": "ok", "root": discovered["root"], "repository": True, "porcelain": output[:MAX_OUTPUT_CHARS], "truncated": truncated or len(output) > MAX_OUTPUT_CHARS}
