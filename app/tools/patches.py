from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

from app.execution.snapshot import capture_snapshot
from app.policy.paths import resolve_workspace_path, resolve_workspace_root
from app.core.workspace_lock import workspace_serialized
from app.tools.filesystem import SKIPPED_DIRECTORY_NAMES


MAX_PATCH_FILES = 16
MAX_PATCH_BYTES = 64 * 1024
MAX_DIFF_BYTES = 128 * 1024


class PatchError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_abort(cancelled, deadline):
    if cancelled is not None and cancelled():
        raise PatchError("cancelled", "补丁操作已取消。")
    if deadline is not None and time.monotonic() >= deadline:
        raise PatchError("timeout", "补丁操作超过时间预算。")


def normalize_patch(workspace, arguments):
    if not isinstance(arguments, dict) or set(arguments) != {"changes"}:
        raise PatchError("invalid_patch", "补丁必须仅包含 changes。")
    changes = arguments["changes"]
    if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_PATCH_FILES:
        raise PatchError("invalid_patch", "补丁需要1到16个已有文件修改。")
    root = resolve_workspace_root(workspace)
    normalized = []
    seen = set()
    total = 0
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"path", "base_sha256", "content"}:
            raise PatchError("invalid_patch", "每项修改必须提供 path、base_sha256 和完整 content。")
        if not isinstance(change["path"], str) or not change["path"].strip():
            raise PatchError("invalid_patch", "补丁路径必须是非空相对路径。")
        target = resolve_workspace_path(root, change["path"], expect="file")
        relative = target.relative_to(root).as_posix()
        if any(part.casefold() in SKIPPED_DIRECTORY_NAMES | {".document-backups", ".migration-backups"} for part in Path(relative).parts):
            raise PatchError("internal_path", "内部缓存和运行记录不能修改。")
        key = os.path.normcase(relative)
        if key in seen:
            raise PatchError("duplicate_path", "一个补丁不能重复修改同一文件。")
        seen.add(key)
        fingerprint = change["base_sha256"]
        content = change["content"]
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise PatchError("invalid_patch", "补丁必须提供完整原文件 SHA-256。")
        if not isinstance(content, str) or "\x00" in content:
            raise PatchError("invalid_patch", "补丁内容必须为无 NUL 的 UTF-8 文本。")
        try:
            total += len(content.encode("utf-8"))
        except UnicodeError as error:
            raise PatchError("invalid_patch", "补丁内容不是有效 UTF-8。") from error
        if total > MAX_PATCH_BYTES:
            raise PatchError("patch_budget_exhausted", "补丁内容超过64 KiB。")
        normalized.append({"path": relative, "base_sha256": fingerprint, "content": content})
    return {"changes": sorted(normalized, key=lambda item: item["path"])}


@dataclass(frozen=True)
class PreparedPatch:
    workspace: Path
    request_json: str
    snapshot_sha256: str
    diff: str
    originals: tuple

    def request(self):
        return json.loads(self.request_json)

    def verify(self, *, cancelled=None, deadline=None):
        request = normalize_patch(self.workspace, self.request())
        snapshot = capture_snapshot(self.workspace, [item["path"] for item in request["changes"]], cancelled=cancelled, deadline=deadline)
        if snapshot.fingerprint != self.snapshot_sha256:
            raise PatchError("workspace_changed", "补丁基准已变化，必须重新预览审批。")
        return snapshot


def prepare_patch(workspace, arguments, *, cancelled=None, deadline=None):
    check_abort(cancelled, deadline)
    request = normalize_patch(workspace, arguments)
    root = resolve_workspace_root(workspace)
    snapshot = capture_snapshot(root, [item["path"] for item in request["changes"]], cancelled=cancelled, deadline=deadline)
    captured = {path: content for path, content, mode in snapshot._files}
    original_files = []
    diffs = []
    for change in request["changes"]:
        original = captured[change["path"]]
        if hashlib.sha256(original).hexdigest() != change["base_sha256"]:
            raise PatchError("base_hash_mismatch", "补丁原文件 SHA-256 不匹配。")
        try:
            text = original.decode("utf-8")
        except UnicodeError as error:
            raise PatchError("non_text_file", "补丁只修改有效 UTF-8 文本文件。") from error
        if "\x00" in text:
            raise PatchError("non_text_file", "补丁拒绝二进制文件。")
        if original == change["content"].encode("utf-8"):
            raise PatchError("empty_patch", "补丁不能包含无变化项。")
        original_files.append((change["path"], original))
        delta = difflib.unified_diff(text.splitlines(keepends=True), change["content"].splitlines(keepends=True), fromfile=f"a/{change['path']}", tofile=f"b/{change['path']}")
        for line in delta:
            diffs.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    diff = "".join(diffs)
    if len(diff.encode("utf-8")) > MAX_DIFF_BYTES:
        raise PatchError("diff_budget_exhausted", "补丁 Diff 超过128 KiB。")
    return PreparedPatch(root, json.dumps(request, ensure_ascii=False, sort_keys=True, allow_nan=False), snapshot.fingerprint, diff, tuple(original_files))


@workspace_serialized
def apply_prepared_patch(plan, *, cancelled=None, deadline=None):
    plan.verify(cancelled=cancelled, deadline=deadline)
    staged = []
    applied = []
    attempted = []
    try:
        for change in plan.request()["changes"]:
            check_abort(cancelled, deadline)
            target = resolve_workspace_path(plan.workspace, change["path"], expect="file")
            mode = target.stat().st_mode & 0o777
            descriptor, temporary_name = tempfile.mkstemp(prefix=".codeatlas-patch-", dir=target.parent)
            staged.append((target, Path(temporary_name), change))
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(change["content"].encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary_name, mode)
        plan.verify(cancelled=cancelled, deadline=deadline)
        for target, temporary, change in staged:
            check_abort(cancelled, deadline)
            current = capture_snapshot(plan.workspace, [change["path"]], cancelled=cancelled, deadline=deadline)
            if current.manifest()["files"][0]["sha256"] != change["base_sha256"]:
                raise PatchError("workspace_changed", "写入前补丁目标已变化。")
            if resolve_workspace_path(plan.workspace, change["path"], expect="file") != target:
                raise PatchError("workspace_changed", "写入前补丁路径已变化。")
            attempted.append(change["path"])
            os.replace(temporary, target)
            applied.append(change["path"])
        return {"status": "succeeded", "changed_files": applied, "diff": plan.diff}
    except (OSError, ValueError, KeyboardInterrupt) as error:
        code = getattr(error, "code", "patch_write_failed")
        status = "unknown" if attempted else "cancelled" if code == "cancelled" or isinstance(error, KeyboardInterrupt) else "failed"
        return {"status": status, "changed_files": applied, "attempted_files": attempted, "error": {"code": "partial_patch_outcome" if attempted else code}, "requires_reconciliation": bool(attempted)}
    finally:
        for target, temporary, change in staged:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
