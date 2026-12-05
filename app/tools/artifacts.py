import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from uuid import uuid4

from app.policy.paths import resolve_workspace_root
from app.models.redaction import redact_serialized_text
from app.core.storage_budget import temporary_write


class ArtifactError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def safe_json(value):
    remaining = 10000

    def check(item, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 16:
            raise ArtifactError("artifact_budget_exhausted")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise ArtifactError("invalid_artifact")
            for nested in item.values():
                check(nested, depth + 1)
        elif isinstance(item, list):
            for nested in item:
                check(nested, depth + 1)
        elif item is not None and type(item) not in {str, int, float, bool}:
            raise ArtifactError("invalid_artifact")
        elif isinstance(item, float) and not math.isfinite(item):
            raise ArtifactError("invalid_artifact")

    check(value)
    try:
        serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(serialized.encode("utf-8")) > 1024 * 1024:
            raise ArtifactError("artifact_budget_exhausted")
        return redact_serialized_text(serialized)
    except (TypeError, ValueError, RecursionError, UnicodeError) as error:
        if isinstance(error, ArtifactError):
            raise
        raise ArtifactError("invalid_artifact") from None


class ArtifactStore:
    def __init__(self, workspace, run_id, *, max_item_bytes=1024 * 1024, max_total_bytes=4 * 1024 * 1024, max_items=32):
        if not isinstance(run_id, str) or not run_id.strip() or len(run_id) > 128:
            raise ValueError("invalid_artifact_scope")
        for value, maximum in ((max_item_bytes, 1024 * 1024), (max_total_bytes, 64 * 1024 * 1024), (max_items, 1024)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("invalid_artifact_limit")
        self._workspace = os.path.normcase(str(resolve_workspace_root(workspace)))
        self._run_id = run_id
        self._max_item_bytes = max_item_bytes
        self._max_total_bytes = max_total_bytes
        self._max_items = max_items
        self._temporary = tempfile.TemporaryDirectory(prefix="codeatlas-artifacts-")
        self._directory = Path(self._temporary.name).resolve()
        if self._directory.is_relative_to(resolve_workspace_root(workspace)):
            self._temporary.cleanup()
            raise ValueError("artifact_directory_inside_workspace")
        identity = self._directory.stat()
        self._identity = (identity.st_dev, identity.st_ino)
        self._records = {}
        self._total_bytes = 0
        self._closed = False
        self._lock = threading.RLock()

    def _check_directory(self):
        if self._closed:
            raise ArtifactError("artifact_store_closed")
        try:
            identity = self._directory.lstat()
            if not stat.S_ISDIR(identity.st_mode) or self._directory.is_symlink() or self._directory.is_junction() or (identity.st_dev, identity.st_ino) != self._identity:
                raise ArtifactError("artifact_unavailable")
        except OSError:
            raise ArtifactError("artifact_unavailable") from None

    def put(self, value):
        content = safe_json(value).encode("utf-8")
        with self._lock:
            self._check_directory()
            if len(content) > self._max_item_bytes or self._total_bytes + len(content) > self._max_total_bytes or len(self._records) >= self._max_items:
                raise ArtifactError("artifact_budget_exhausted")
            artifact_id = uuid4().hex
            target = self._directory / artifact_id
            descriptor = None
            try:
                with temporary_write(len(content)):
                    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    with os.fdopen(descriptor, "wb") as stream:
                        descriptor = None
                        stream.write(content)
                        stream.flush()
                        identity = os.fstat(stream.fileno())
                        if identity.st_nlink != 1:
                            raise ArtifactError("artifact_unavailable")
                self._check_directory()
            except (OSError, ArtifactError):
                if descriptor is not None:
                    os.close(descriptor)
                target.unlink(missing_ok=True)
                raise ArtifactError("artifact_unavailable") from None
            digest = hashlib.sha256(content).hexdigest()
            self._records[artifact_id] = (len(content), digest, identity.st_dev, identity.st_ino)
            self._total_bytes += len(content)
            return {"artifact_id": artifact_id, "bytes": len(content), "sha256": digest}

    def read(self, artifact_id, *, workspace, run_id):
        with self._lock:
            self._check_directory()
            try:
                allowed = os.path.normcase(str(resolve_workspace_root(workspace))) == self._workspace and run_id == self._run_id
            except (ValueError, OSError):
                allowed = False
            if not allowed:
                raise ArtifactError("artifact_forbidden")
            if not isinstance(artifact_id, str) or not re.fullmatch(r"[0-9a-f]{32}", artifact_id) or artifact_id not in self._records:
                raise ArtifactError("artifact_not_found")
            size, digest, device, inode = self._records[artifact_id]
            target = self._directory / artifact_id
            try:
                identity = target.lstat()
                if not stat.S_ISREG(identity.st_mode) or target.is_symlink() or target.is_junction() or identity.st_nlink != 1 or (identity.st_dev, identity.st_ino) != (device, inode) or identity.st_size != size:
                    raise ArtifactError("artifact_unavailable")
                with target.open("rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if opened.st_nlink != 1 or (opened.st_dev, opened.st_ino) != (device, inode):
                        raise ArtifactError("artifact_unavailable")
                    content = stream.read(size + 1)
                    final = os.fstat(stream.fileno())
                self._check_directory()
                if len(content) != size or final.st_nlink != 1 or final.st_size != size or hashlib.sha256(content).hexdigest() != digest:
                    raise ArtifactError("artifact_unavailable")
                return json.loads(content)
            except (OSError, ValueError, UnicodeError):
                raise ArtifactError("artifact_unavailable") from None

    def close(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._records.clear()
                self._temporary.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *arguments):
        self.close()
