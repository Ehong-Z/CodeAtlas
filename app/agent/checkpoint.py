import hashlib
import json
import re

from app.execution.snapshot import CapturedWorkspace, MAX_FILE_BYTES, MAX_FILES, MAX_MANIFEST_BYTES, MAX_SCAN_ENTRIES, MAX_SELECTED_PATHS, MAX_TOTAL_BYTES, SKIPPED_DIRECTORIES
from app.policy.paths import PathPolicyError, _check_existing_components, _relative_path, is_sensitive_path, resolve_workspace_root
from app.tools.git import discover_repository
from app.tools.git_diff import _head


SCHEMA_VERSION = 1
BUDGET_KEYS = frozenset({"model_calls", "tool_calls", "repair_attempts", "max_model_turns", "max_tool_calls", "max_output_chars", "max_repair_attempts"})
SNAPSHOT_STATUSES = frozenset({"not_captured", "unavailable", "cancelled", "timeout"})
_POLICY_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)


def _budgets(values):
    if values is None:
        return {}
    if not isinstance(values, dict) or set(values) - BUDGET_KEYS:
        raise ValueError("检查点预算字段不受支持。")
    if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in values.values()):
        raise ValueError("检查点预算必须是有限非负整数。")
    return dict(values)


def _git_head(root):
    try:
        marker = root / ".git"
        _check_existing_components(marker)
        discovered = discover_repository(root)
        if discovered["status"] != "ok":
            status = "not_repository" if discovered.get("error", {}).get("code") == "not_repository" else "unavailable"
            return None, status
        head = _head(marker)
        return head, "captured" if head is not None else "unborn"
    except (OSError, ValueError, RuntimeError, UnicodeError, PathPolicyError):
        return None, "unavailable"


def _manifest_path(value, *, directory=False):
    if not isinstance(value, str) or not value:
        raise ValueError("检查点快照路径无效。")
    relative = _relative_path(value)
    if relative.as_posix() != value or (value == "." and not directory):
        raise ValueError("检查点快照路径必须规范化。")
    if is_sensitive_path(relative) or any(part.casefold() in SKIPPED_DIRECTORIES for part in relative.parts):
        raise ValueError("检查点快照包含不可记录的路径。")
    return value


def _manifest(snapshot, root):
    if not isinstance(snapshot, CapturedWorkspace):
        raise ValueError("检查点需要已捕获的工作区快照。")
    if resolve_workspace_root(snapshot.workspace_root) != root:
        raise ValueError("检查点快照不属于当前工作区。")
    manifest = snapshot.manifest()
    if not isinstance(manifest, dict) or set(manifest) != {"files", "directories", "total_bytes", "snapshot_sha256"}:
        raise ValueError("检查点快照清单无效。")
    source_files = manifest["files"]
    source_directories = manifest["directories"]
    if not isinstance(source_files, list) or len(source_files) > MAX_FILES or not isinstance(source_directories, list) or len(source_directories) > MAX_SCAN_ENTRIES:
        raise ValueError("检查点快照清单超过范围。")
    files = []
    for source in source_files:
        if not isinstance(source, dict) or set(source) != {"path", "sha256", "size_bytes", "mode"}:
            raise ValueError("检查点文件元数据无效。")
        path = _manifest_path(source["path"])
        fingerprint = source["sha256"]
        size = source["size_bytes"]
        mode = source["mode"]
        if not isinstance(fingerprint, str) or _SHA256.fullmatch(fingerprint) is None:
            raise ValueError("检查点文件哈希无效。")
        if type(size) is not int or not 0 <= size <= MAX_FILE_BYTES or type(mode) is not int or mode not in {0o644, 0o755}:
            raise ValueError("检查点文件大小或模式无效。")
        files.append({"path": path, "sha256": fingerprint, "size_bytes": size, "mode": mode})
    directories = [_manifest_path(value, directory=True) for value in source_directories]
    if len({entry["path"] for entry in files}) != len(files) or len(set(directories)) != len(directories):
        raise ValueError("检查点快照路径不能重复。")
    total_bytes = manifest["total_bytes"]
    if type(total_bytes) is not int or not 0 <= total_bytes <= MAX_TOTAL_BYTES or total_bytes != sum(entry["size_bytes"] for entry in files):
        raise ValueError("检查点快照总大小无效。")
    projected = {"files": files, "directories": directories, "total_bytes": total_bytes}
    encoded = json.dumps(projected, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    fingerprint = manifest["snapshot_sha256"]
    if len(encoded) > MAX_MANIFEST_BYTES or not isinstance(fingerprint, str) or _SHA256.fullmatch(fingerprint) is None or hashlib.sha256(encoded).hexdigest() != fingerprint:
        raise ValueError("检查点快照指纹无效。")
    return files, directories, fingerprint


def _selected_paths(values):
    if values is None:
        return None
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= MAX_SELECTED_PATHS:
        raise ValueError("检查点选择范围无效。")
    normalized = []
    for value in values:
        if not isinstance(value, str) or not value:
            raise ValueError("检查点选择范围无效。")
        relative = _relative_path(value)
        if relative.as_posix() != value or is_sensitive_path(relative) or any(part.casefold() in SKIPPED_DIRECTORIES for part in relative.parts):
            raise ValueError("检查点选择范围不允许记录。")
        normalized.append(value)
    if len(set(normalized)) != len(normalized):
        raise ValueError("检查点选择范围不能重复。")
    return sorted(normalized)


def build_checkpoint(workspace, policy_version, *, snapshot=None, budgets=None, snapshot_status=None, selected_paths=None):
    if not isinstance(policy_version, str) or _POLICY_VERSION.fullmatch(policy_version) is None:
        raise ValueError("检查点策略版本无效。")
    root = resolve_workspace_root(workspace)
    recorded_budgets = _budgets(budgets)
    if snapshot is None:
        status = "not_captured" if snapshot_status is None else snapshot_status
        if not isinstance(status, str) or status not in SNAPSHOT_STATUSES:
            raise ValueError("检查点快照状态无效。")
        files, directories, fingerprint = [], [], None
    else:
        if snapshot_status is not None and snapshot_status != "captured":
            raise ValueError("已捕获快照的状态必须一致。")
        files, directories, fingerprint = _manifest(snapshot, root)
        if selected_paths is None:
            selected_paths = getattr(snapshot, "selected_paths", ()) or None
        status = "captured"
    selected_paths = _selected_paths(selected_paths)
    git_head, git_head_status = _git_head(root)
    result = {
        "workspace": str(root),
        "schema_version": SCHEMA_VERSION,
        "policy_version": policy_version,
        "git_head": git_head,
        "git_head_status": git_head_status,
        "snapshot_sha256": fingerprint,
        "snapshot_status": status,
        "files": files,
        "directories": directories,
        "budgets": recorded_budgets,
    }
    if selected_paths is not None:
        result["selected_paths"] = selected_paths
    return result
