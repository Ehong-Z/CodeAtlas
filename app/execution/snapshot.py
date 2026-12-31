from copy import deepcopy
from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import tarfile
import time

from app.policy.paths import PathPolicyError, _is_reparse_point, is_sensitive_path, resolve_workspace_path, resolve_workspace_root
from app.tools.filesystem import SKIPPED_DIRECTORY_NAMES


MAX_FILES = 1000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_SCAN_ENTRIES = 10000
MAX_PATH_DEPTH = 64
MAX_MANIFEST_BYTES = 512 * 1024
MAX_SELECTED_PATHS = 32
READ_CHUNK_BYTES = 64 * 1024
SKIPPED_DIRECTORIES = SKIPPED_DIRECTORY_NAMES | {".migration-backups", ".document-backups"}


class SnapshotError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _encoded_manifest(manifest):
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class CapturedWorkspace:
    workspace_root: Path
    _files: tuple
    _directories: tuple
    _manifest: dict
    selected_paths: tuple = ()

    @property
    def fingerprint(self):
        return self._manifest["snapshot_sha256"]

    def manifest(self):
        return deepcopy(self._manifest)

    def as_tar(self):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for directory in self._directories:
                name = "workspace" if directory == "." else f"workspace/{directory}"
                member = tarfile.TarInfo(name)
                member.type = tarfile.DIRTYPE
                member.mode = 0o755
                archive.addfile(member)
                if output.tell() > 20 * 1024**2:
                    raise SnapshotError('archive_budget_exhausted', 'The snapshot archive exceeds 20 MiB.')
            for relative, content, mode in self._files:
                member = tarfile.TarInfo(f"workspace/{relative}")
                member.size = len(content)
                member.mode = mode
                archive.addfile(member, io.BytesIO(content))
                if output.tell() > 20 * 1024**2:
                    raise SnapshotError('archive_budget_exhausted', 'The snapshot archive exceeds 20 MiB.')
        if output.tell() > 20 * 1024**2:
            raise SnapshotError('archive_budget_exhausted', 'The snapshot archive exceeds 20 MiB.')
        return output.getvalue()


def _identity(metadata):
    fields = (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns)
    return fields if os.name == "nt" else fields + (metadata.st_ctime_ns,)


def capture_snapshot(workspace_root, paths, *, cancelled=None, deadline=None, read_only=False):
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= MAX_SELECTED_PATHS or not all(isinstance(path, str) and path for path in paths):
        raise SnapshotError("invalid_paths", "A snapshot requires a bounded, nonempty list of relative paths.")
    if cancelled is not None and not callable(cancelled):
        raise SnapshotError("invalid_cancellation", "Cancellation state must be callable.")
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise SnapshotError("invalid_deadline", "The deadline must be a finite monotonic timestamp.")
    if type(read_only) is not bool:
        raise SnapshotError("invalid_scope", "Read-only snapshot scope must be a boolean.")

    def check_abort():
        if cancelled is not None and cancelled():
            raise SnapshotError("cancelled", "Snapshot cancelled.")
        if deadline is not None and time.monotonic() >= deadline:
            raise SnapshotError("timeout", "Snapshot time budget exceeded.")

    check_abort()
    try:
        root = resolve_workspace_root(workspace_root)
        selections = [resolve_workspace_path(root, path) for path in paths]
        selected_paths = tuple(sorted({target.relative_to(root).as_posix() or "." for target in selections}))
        files: dict[str, tuple[bytes, int]] = {}
        directories = {"."}
        total_bytes = 0
        scanned_entries = 0

        def add_parent_directories(relative):
            for parent in relative.parents:
                directories.add(parent.as_posix())

        def capture_file(target, relative, before):
            nonlocal total_bytes
            relative_text = relative.as_posix()
            if relative_text in files:
                return
            if before.st_nlink != 1:
                raise SnapshotError("hard_link", "Snapshots reject files with multiple hard links.")
            if len(files) >= MAX_FILES:
                raise SnapshotError("file_limit", "Snapshot file count limit exceeded.")
            if before.st_size > MAX_FILE_BYTES or before.st_size + total_bytes > MAX_TOTAL_BYTES:
                raise SnapshotError("byte_limit", "Snapshot byte limit exceeded.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(target, flags)
            with os.fdopen(descriptor, "rb") as stream:
                if _identity(os.fstat(stream.fileno())) != _identity(before):
                    raise SnapshotError("workspace_changed", "File state changed before reading.")
                content = bytearray()
                while True:
                    check_abort()
                    remaining = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total_bytes) - len(content)
                    chunk = stream.read(min(READ_CHUNK_BYTES, remaining + 1))
                    if not chunk:
                        break
                    content.extend(chunk)
                    if len(content) > MAX_FILE_BYTES or total_bytes + len(content) > MAX_TOTAL_BYTES:
                        raise SnapshotError("byte_limit", "Snapshot byte limit exceeded.")
                after = os.fstat(stream.fileno())
                if _identity(after) != _identity(before) or _identity(target.lstat()) != _identity(before):
                    raise SnapshotError("workspace_changed", "File state changed while reading.")
            mode = 0o755 if before.st_mode & 0o111 else 0o644
            files[relative_text] = (bytes(content), mode)
            total_bytes += len(content)
            add_parent_directories(relative)

        def visit(target, *, selected=False):
            nonlocal scanned_entries
            check_abort()
            scanned_entries += 1
            if scanned_entries > MAX_SCAN_ENTRIES:
                raise SnapshotError("scan_limit", "Snapshot scan entry limit exceeded.")
            relative = target.relative_to(root)
            if read_only and not selected and (is_sensitive_path(relative) or any(part.casefold() in {".venv", "venv", "node_modules", "build", "dist"} or part.casefold().endswith(".egg-info") for part in relative.parts)):
                return
            if len(relative.parts) > MAX_PATH_DEPTH:
                raise SnapshotError("depth_limit", "Snapshot path depth limit exceeded.")
            if selected and any(part.casefold() in SKIPPED_DIRECTORIES for part in relative.parts):
                raise SnapshotError("internal_path", "Internal caches and run records cannot be snapshot inputs.")
            before = target.lstat()
            if _is_reparse_point(target):
                raise SnapshotError("reparse_point", "Snapshots reject symbolic links and reparse points.")
            if not selected and stat.S_ISDIR(before.st_mode) and target.name.casefold() in SKIPPED_DIRECTORIES:
                return
            if is_sensitive_path(relative):
                raise SnapshotError("sensitive_path", "The selected scope contains sensitive paths.")
            resolved = resolve_workspace_path(root, relative)
            if resolved != target:
                raise SnapshotError("workspace_changed", "Snapshot path resolution changed.")
            if stat.S_ISREG(before.st_mode):
                capture_file(target, relative, before)
                return
            if not stat.S_ISDIR(before.st_mode):
                raise SnapshotError("special_file", "Snapshots accept only regular files and directories.")
            relative_text = relative.as_posix()
            directories.add(relative_text)
            add_parent_directories(relative)
            children: list[Path] = []
            with os.scandir(target) as iterator:
                for entry in iterator:
                    check_abort()
                    if len(children) + scanned_entries >= MAX_SCAN_ENTRIES:
                        raise SnapshotError("scan_limit", "Snapshot scan entry limit exceeded.")
                    children.append(Path(entry.path))
            for child in sorted(children, key=lambda item: item.name):
                visit(child)
            if _identity(target.lstat()) != _identity(before):
                raise SnapshotError("workspace_changed", "Directory state changed while reading.")

        for target in sorted(set(selections)):
            visit(target, selected=True)
        check_abort()
        ordered_files = tuple((path, content, mode) for path, (content, mode) in sorted(files.items()))
        ordered_directories = tuple(sorted(directories))
        manifest = {
            "files": [{"path": path, "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content), "mode": mode} for path, content, mode in ordered_files],
            "directories": list(ordered_directories),
            "total_bytes": total_bytes,
        }
        encoded = _encoded_manifest(manifest)
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise SnapshotError("manifest_limit", "Snapshot manifest limit exceeded.")
        manifest["snapshot_sha256"] = hashlib.sha256(encoded).hexdigest()
        if len(_encoded_manifest(manifest)) > MAX_MANIFEST_BYTES:
            raise SnapshotError("manifest_limit", "Snapshot manifest limit exceeded.")
        return CapturedWorkspace(root, ordered_files, ordered_directories, manifest, selected_paths)
    except SnapshotError:
        raise
    except PathPolicyError as error:
        raise SnapshotError(error.code, str(error)) from error
    except (OSError, RuntimeError) as error:
        raise SnapshotError("snapshot_unavailable", "The workspace snapshot is inaccessible.") from error
