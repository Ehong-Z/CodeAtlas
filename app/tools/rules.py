from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable

from app.policy.paths import PathPolicyError, _is_reparse_point, is_sensitive_path, resolve_workspace_path, resolve_workspace_root


DEFAULT_RULE_MAX_BYTES = 64 * 1024
DEFAULT_RULE_MAX_CHARS = 64 * 1024


class RuleLoadError(ValueError):
    pass


def _normal_relative(path: Path) -> str:
    text = path.as_posix()
    return "." if text in ("", ".") else text


def resolve_authorized_path(workspace_root: str | Path, target: str | Path = ".") -> tuple[Path, Path]:
    try:
        root = resolve_workspace_root(workspace_root)
        resolved = resolve_workspace_path(root, target)
    except PathPolicyError as error:
        raise RuleLoadError(str(error)) from error
    return root, resolved


def _scope_chain(root: Path, target: Path) -> Iterable[Path]:
    scope = target if target.is_dir() else target.parent
    chain = []
    cursor = scope
    while True:
        chain.append(cursor)
        if cursor == root:
            return reversed(chain)
        try:
            cursor.relative_to(root)
        except ValueError as error:
            raise RuleLoadError("Rule scope exceeds the authorized workspace_root.") from error
        cursor = cursor.parent


def _read_rule(path: Path, root: Path, max_bytes: int, max_chars: int) -> tuple[dict | None, dict | None]:
    relative = path.relative_to(root)
    if is_sensitive_path(relative) or _is_reparse_point(path):
        return None, {"path": _normal_relative(relative), "code": "sensitive_or_reparse"}
    try:
        size = path.stat().st_size
    except OSError as error:
        return None, {"path": _normal_relative(relative), "code": "stat_failed", "detail": str(error)}
    if size > max_bytes:
        return None, {"path": _normal_relative(relative), "code": "too_large", "max_bytes": max_bytes}
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None, {"path": _normal_relative(relative), "code": "too_large", "max_bytes": max_bytes}
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, {"path": _normal_relative(relative), "code": "invalid_utf8"}
    except OSError as error:
        return None, {"path": _normal_relative(relative), "code": "read_failed", "detail": str(error)}
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    return {
        "path": _normal_relative(relative),
        "scope": _normal_relative(path.parent.relative_to(root)),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "content": content,
        "truncated": truncated,
        "trusted": False,
    }, None


def load_project_rules(
    workspace_root: str | Path,
    target: str | Path = ".",
    *,
    max_bytes: int = DEFAULT_RULE_MAX_BYTES,
    max_chars: int = DEFAULT_RULE_MAX_CHARS,
) -> dict:
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer.")
    if type(max_chars) is not int or max_chars <= 0:
        raise ValueError("max_chars must be a positive integer.")
    root, resolved_target = resolve_authorized_path(workspace_root, target)
    rules = []
    errors = []
    for directory in _scope_chain(root, resolved_target):
        candidate = directory / "AGENTS.md"
        if not candidate.exists() and not candidate.is_symlink():
            continue
        rule, error = _read_rule(candidate, root, max_bytes, max_chars)
        if rule is not None:
            rules.append(rule)
        if error is not None:
            errors.append(error)
    status = "ok" if not errors else ("partial" if rules else "error")
    return {
        "status": status,
        "workspace_root": str(root),
        "target": _normal_relative(resolved_target.relative_to(root)),
        "rules": rules,
        "errors": errors,
        "truncated": any(rule.get("truncated", False) for rule in rules),
    }

