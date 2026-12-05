"""Read-only TUI inspection adapters. Merely browsing never resumes a session."""

from __future__ import annotations

import ast
from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice
import math
from pathlib import Path
import time

from app.agent.persistence import PersistenceError
from app.core.workspace_recovery import WorkspaceRecoveryRegistry
from app.policy.paths import PathPolicyError, resolve_workspace_path, resolve_workspace_root
from app.tools.filesystem import list_files, read_file
from app.tools.git_history import conflict_patch_draft, git_conflicts, git_history
from app.tools.registry import ReadOnlyToolRegistry


_GRAPH_SKIP = frozenset({".venv", "venv", "node_modules", "build", "dist", "site-packages"})


def _stamp(result, source):
    return {"source": source, "observed_at": datetime.now(timezone.utc).isoformat(), "truncated": False, **result}


def _error(code, status="denied"):
    return {"status": status, "error": {"code": code}}


def _valid_limit(value, maximum):
    return type(value) is int and 1 <= value <= maximum


def _bounded(value, *, text_limit=4000, item_limit=100, depth=0):
    """Bound store/identity projections without mutating persisted records."""
    if depth >= 10:
        return "<omitted>", True
    if isinstance(value, str):
        return value[:text_limit], len(value) > text_limit
    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, (list, tuple, dict)):
        maximum = 64 if isinstance(value, dict) else item_limit
        truncated = len(value) > maximum
        result: dict[str, object] | list[object] = {} if isinstance(value, dict) else []
        for key, item in islice(value.items() if isinstance(value, dict) else enumerate(value), maximum):
            bounded, shortened = _bounded(item, text_limit=text_limit, item_limit=item_limit, depth=depth + 1)
            truncated |= shortened
            if isinstance(result, dict):
                result[str(key)[:128]] = bounded
            else:
                result.append(bounded)
        return result, truncated
    return "<unsupported>", True


class InspectionService:
    def __init__(self, workspace, config=None, store=None, backend=None, *, cancelled=None):
        if cancelled is not None and not callable(cancelled):
            raise TypeError("cancelled must be callable")
        self.workspace = resolve_workspace_root(workspace)
        self.config = config
        self.store = store
        self.backend = backend
        self.cancelled = cancelled or (lambda: False)
        self.registry = ReadOnlyToolRegistry(self.workspace, max_output_chars=200000, cancelled=self.cancelled)
        self._last_backend_check = None

    def directory(self, path=".", *, max_entries=200):
        result = self.registry.execute("list_files", {"path": path, "max_entries": max_entries})
        if result.get("status") == "ok":
            result["entries"] = sorted(result["entries"], key=lambda item: (item["type"] != "directory", item["path"].casefold()))
        return _stamp(result, "workspace_directory")

    def file(self, path, *, max_bytes=64 * 1024, start_line=1, max_lines=400):
        return _stamp(self.registry.execute("read_file", {"path": path, "max_bytes": max_bytes, "start_line": start_line, "max_lines": max_lines}), "workspace_file")

    def git_status(self):
        return _stamp(self.registry.execute("git_status", {}), "git_status")

    def git_diff(self):
        return _stamp(self.registry.execute("git_diff", {}), "git_staged_and_unstaged")

    def git_history(self, *, limit=50):
        return git_history(self.workspace, limit=limit, cancelled=self.cancelled)

    def conflicts(self, path=None, *, limit=50, max_bytes=64 * 1024):
        return git_conflicts(self.workspace, path, limit=limit, max_bytes=max_bytes, cancelled=self.cancelled)

    def conflict_draft(self, path, side):
        return conflict_patch_draft(self.workspace, path, side, cancelled=self.cancelled)

    def sessions(self, *, limit=100):
        if self.cancelled():
            return _stamp(_error("cancelled", "cancelled"), "session_store")
        if not _valid_limit(limit, 200):
            return _stamp(_error("invalid_session_limit"), "session_store")
        if self.store is None:
            return _stamp({"status": "unavailable", "sessions": [], "error": {"code": "session_store_unavailable"}}, "session_store")
        try:
            page = self.store.list_sessions_page(limit=limit)
            if self.cancelled():
                return _stamp(_error("cancelled", "cancelled"), "session_store")
            selected = [item for item in page["sessions"] if item.get("workspace") == str(self.workspace)]
            projected, shortened = _bounded(selected[:limit], item_limit=limit)
            return _stamp({"status": "ok", "sessions": projected, "truncated": shortened or page.get("truncated", False)}, "session_store")
        except (PersistenceError, OSError, ValueError, TypeError, AttributeError):
            return _stamp(_error("session_store_unavailable", "unavailable"), "session_store")

    def session(self, session_id, *, max_events=100, max_text_chars=4000):
        if self.cancelled():
            return _stamp(_error("cancelled", "cancelled"), "session_store")
        if not _valid_limit(max_events, 500) or not _valid_limit(max_text_chars, 20000):
            return _stamp(_error("invalid_session_limit"), "session_store")
        if self.store is None:
            return _stamp(_error("session_store_unavailable", "unavailable"), "session_store")
        try:
            data = self.store.read_session_page(session_id, max_events=max_events, max_records=max_events)
            if self.cancelled():
                return _stamp(_error("cancelled", "cancelled"), "session_store")
            if data.get("session", {}).get("workspace") != str(self.workspace):
                return _stamp(_error("session_workspace_mismatch"), "session_store")
            projected, shortened = _bounded(data, text_limit=max_text_chars, item_limit=max_events)
            return _stamp({"status": "ok", **projected, "truncated": shortened or data.get("truncated", False), "read_only": True}, "session_store")
        except (PersistenceError, OSError, ValueError, TypeError, AttributeError):
            return _stamp(_error("session_unavailable", "unavailable"), "session_store")

    def backend_status(self, *, check=False):
        if self.cancelled():
            return _stamp(_error("cancelled", "cancelled"), "execution_backend")
        if type(check) is not bool:
            return _stamp(_error("invalid_check"), "execution_backend")
        if self.backend is None:
            return _stamp({"status": "unavailable", "execution_enabled": False, "error": {"code": "backend_unavailable"}}, "execution_backend")
        try:
            identity, shortened = _bounded(self.backend.identity(), text_limit=512, item_limit=32)
            if check:
                checked, truncated = _bounded(WorkspaceRecoveryRegistry(self.workspace).check_backend(self.backend), text_limit=2000, item_limit=64)
                identity, shortened = _bounded(self.backend.identity(), text_limit=512, item_limit=32)
                if self.cancelled():
                    return _stamp(_error("cancelled", "cancelled"), "execution_backend")
                self._last_backend_check = _stamp({**checked, "identity": identity, "checked": True, "truncated": shortened or truncated}, "execution_backend")
            if self._last_backend_check is not None:
                return deepcopy(self._last_backend_check)
            return _stamp({"status": "unchecked", "identity": identity, "checked": False, "truncated": shortened}, "execution_backend")
        except PersistenceError as error:
            return _stamp({**_error(getattr(error, "code", "persistence_error"), "unknown"), "checked": check, "requires_reconciliation": True}, "execution_backend")
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            return _stamp({**_error("backend_check_failed", "unavailable"), "checked": check}, "execution_backend")

    def import_graph(self, path=".", *, max_files=200, max_file_bytes=128 * 1024, max_total_bytes=4 * 1024 * 1024):
        return python_import_graph(self.workspace, path, max_files=max_files, max_file_bytes=max_file_bytes, max_total_bytes=max_total_bytes, cancelled=self.cancelled)


def _module(path, source_roots=()):
    pieces = list(Path(path).with_suffix("").parts)
    for source_root in source_roots:
        prefix = Path(source_root).parts
        if tuple(pieces[:len(prefix)]) == prefix:
            pieces = pieces[len(prefix):]
            break
    package = pieces[-1] == "__init__"
    if package:
        pieces.pop()
    return ".".join(pieces), package


def _cycles(nodes, edges):
    """Iterative strongly connected components keep even deep graphs bounded."""
    adjacency: dict[str, set[str]] = {node: set() for node in nodes}
    reverse: dict[str, set[str]] = {node: set() for node in nodes}
    for edge in edges:
        if edge["target"] in adjacency:
            adjacency[edge["source"]].add(edge["target"])
            reverse[edge["target"]].add(edge["source"])
    visited, order = set(), []
    for start in adjacency:
        if start in visited:
            continue
        pending = [(start, False)]
        while pending:
            node, exiting = pending.pop()
            if exiting:
                order.append(node)
            elif node not in visited:
                visited.add(node)
                pending.append((node, True))
                pending.extend((child, False) for child in sorted(adjacency[node], reverse=True) if child not in visited)
    visited, cycles = set(), []
    for start in reversed(order):
        if start in visited:
            continue
        component, component_pending = [], [start]
        while component_pending:
            node = component_pending.pop()
            if node in visited:
                continue
            visited.add(node)
            component.append(node)
            component_pending.extend(reverse[node] - visited)
        if len(component) > 1 or component[0] in adjacency[component[0]]:
            cycles.append(sorted(component))
    return sorted(cycles)


def python_import_graph(workspace, path=".", *, max_files=200, max_file_bytes=128 * 1024, max_total_bytes=4 * 1024 * 1024, cancelled=None, deadline=None):
    """Parse Python imports without importing or executing workspace code."""
    source = "python_ast_static"
    if not _valid_limit(max_files, 500) or not _valid_limit(max_file_bytes, 256 * 1024) or not _valid_limit(max_total_bytes, 16 * 1024 * 1024):
        return _stamp(_error("invalid_graph_budget"), source)
    if cancelled is not None and not callable(cancelled):
        return _stamp(_error("invalid_cancellation"), source)
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        return _stamp(_error("invalid_deadline"), source)

    def abort():
        reason = "cancelled" if cancelled is not None and cancelled() else "timeout" if deadline is not None and time.monotonic() >= deadline else None
        return _stamp(_error(reason, reason), source) if reason else None

    if stopped := abort():
        return stopped
    try:
        root = resolve_workspace_root(workspace)
        target = resolve_workspace_path(root, path)
    except PathPolicyError as error:
        return _stamp(_error(error.code), source)
    pending = [target.relative_to(root).as_posix()]
    source_roots = []
    try:
        src = resolve_workspace_path(root, "src", expect="directory")
        if not (src / "__init__.py").exists():
            source_roots.append("src")
    except PathPolicyError:
        pass
    files: list[str] = []
    errors, truncated = [], False
    scanned = 0
    while pending and len(files) < max_files and scanned < 5000:
        if stopped := abort():
            return stopped
        current = pending.pop()
        try:
            current_path = resolve_workspace_path(root, current)
        except PathPolicyError as error:
            errors.append({"path": current, "code": error.code})
            continue
        if current_path.is_file():
            if current_path.suffix == ".py":
                files.append(current)
            continue
        listed = list_files(root, current, max_entries=min(1000, 5000 - scanned), cancelled=cancelled, deadline=deadline)
        scanned += listed.get("scanned_entries", 0)
        truncated |= listed.get("truncated", False)
        if listed["status"] != "ok":
            if listed["status"] in {"cancelled", "timeout"}:
                return _stamp(listed, source)
            errors.append({"path": current, "code": listed.get("error", {}).get("code", "directory_unavailable")})
            continue
        children = [item["path"] for item in sorted(listed["entries"], key=lambda item: item["path"], reverse=True) if not (item["type"] == "directory" and Path(item["path"]).name.casefold() in _GRAPH_SKIP)]
        pending.extend(children)
    truncated |= bool(pending)
    nodes, parsed, bytes_read = [], {}, 0
    for file_path in sorted(files):
        if stopped := abort():
            return stopped
        remaining = max_total_bytes - bytes_read
        if remaining <= 0:
            truncated = True
            break
        read = read_file(root, file_path, max_bytes=min(max_file_bytes, remaining), max_lines=10000, cancelled=cancelled, deadline=deadline)
        bytes_read += read.get("bytes_read", 0)
        module, package = _module(file_path, source_roots)
        nodes.append({"id": file_path, "path": file_path, "module": module, "package": package, "source_root": "src" if "src" in source_roots and Path(file_path).parts[0] == "src" else "."})
        if read["status"] != "ok" or read.get("truncated"):
            if read["status"] in {"cancelled", "timeout"}:
                return _stamp(read, source)
            errors.append({"path": file_path, "code": "file_budget_exhausted" if read.get("truncated") else read.get("error", {}).get("code", "file_unavailable")})
            truncated |= read.get("truncated", False)
            continue
        try:
            parsed[file_path] = ast.parse(read["content"], filename=file_path)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            errors.append({"path": file_path, "code": "invalid_python_syntax"})
    module_paths: dict[str, list[str]] = {}
    for node in nodes:
        module_paths.setdefault(node["module"], []).append(node["id"])
    modules = {module: paths[0] for module, paths in module_paths.items() if len(paths) == 1}
    by_path = {node["id"]: node for node in nodes}
    edges, seen = [], set()
    for file_path, tree in parsed.items():
        node = by_path[file_path]
        package = node["module"] if node["package"] else node["module"].rpartition(".")[0]
        for statement in ast.walk(tree):
            if stopped := abort():
                return stopped
            candidates = []
            if isinstance(statement, ast.Import):
                candidates = [alias.name for alias in statement.names]
            elif isinstance(statement, ast.ImportFrom):
                if statement.level:
                    pieces = package.split(".") if package else []
                    if statement.level > len(pieces):
                        errors.append({"path": file_path, "code": "relative_import_outside_package", "line": statement.lineno})
                        continue
                    prefix = pieces[:len(pieces) - statement.level + 1]
                    base = ".".join([*prefix, *([statement.module] if statement.module else [])])
                else:
                    base = statement.module or ""
                candidates = [base + "." + alias.name if base + "." + alias.name in modules else base for alias in statement.names]
            for candidate in candidates:
                target_id = modules.get(candidate, "external:" + candidate)
                resolution = "local" if candidate in modules else "ambiguous" if candidate in module_paths else "unresolved"
                parent = candidate.rpartition(".")[0]
                while parent and parent not in modules:
                    parent = parent.rpartition(".")[0]
                local_parent = modules.get(parent)
                if resolution == "unresolved" and local_parent:
                    resolution = "partial"
                key = (file_path, target_id, getattr(statement, "lineno", 0))
                if key in seen:
                    continue
                seen.add(key)
                edges.append({"source": file_path, "target": target_id, "module": candidate, "line": key[2], "external": target_id.startswith("external:"), "resolution": resolution, **({"local_parent": local_parent} if local_parent and resolution == "partial" else {})})
                if len(edges) >= 2000:
                    truncated = True
                    break
            if len(edges) >= 2000:
                break
        if len(edges) >= 2000:
            break
    return _stamp({"status": "ok", "nodes": nodes, "edges": edges, "cycles": _cycles(by_path, edges), "errors": errors[:500], "files_scanned": len(nodes), "bytes_read": bytes_read, "truncated": truncated, "static_only": True, "source_roots": [".", *source_roots]}, source)
