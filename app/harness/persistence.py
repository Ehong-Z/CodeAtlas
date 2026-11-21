from contextlib import contextmanager
import hashlib
import json
import math
import ntpath
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import RLock
from time import time
from uuid import uuid4

from app.execution.docker import PROBE_CHECKS
from app.policy.paths import PathPolicyError, _check_existing_components, _relative_path, _reject_bad_component_names, _reject_device_or_unc, is_sensitive_path, resolve_workspace_root
from app.tools.filesystem import SKIPPED_DIRECTORY_NAMES


SCHEMA_VERSION = 1
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_POLICY_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_GIT_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_ACTIONS = frozenset({"apply_patch", "run_tests", "propose_patch", "read_file", "list_files", "search_text", "git_status", "git_diff"})
_TOOLS = _ACTIONS | frozenset({"rules"})
_OPERATION_STATUSES = frozenset({"proposed", "approved", "executing", "succeeded", "failed", "cancelled", "unknown"})
_TERMINAL_OPERATIONS = frozenset({"succeeded", "failed", "cancelled", "unknown"})
_STATUSES = _OPERATION_STATUSES | frozenset({"running", "started", "completed", "incomplete", "truncated", "budget_exhausted", "awaiting_approval", "denied", "unavailable", "timeout", "error", "success", "ok", "deferred", "repair_exhausted", "not_captured", "captured", "not_repository", "unborn", "stop", "tool_calls", "length", "conflict", "backend_unavailable", "interrupted"})
_EVENT_TYPES = frozenset({"session_created", "session_updated", "message_recorded", "session_cancelled", "run_started", "run_finished", "model_started", "model_finished", "model_sample", "tool_started", "tool_finished", "tool_skipped", "approval_required", "approval_decided", "approval_resolved", "process_started", "process_output", "process_finished", "operation_changed", "operation_proposed", "operation_previewed", "operation_approved", "operation_executing", "operation_finished", "operation_cancelled", "checkpoint_created", "custom"})
_BUDGET_KEYS = frozenset({"model_calls", "tool_calls", "repair_attempts", "max_model_turns", "max_tool_calls", "max_output_chars", "max_repair_attempts"})
_INTEGER_FIELDS = _BUDGET_KEYS | frozenset({"model_call", "exit_code", "tests_run", "files_changed", "total_bytes", "size_bytes", "output_chars", "count", "visible_chars", "delta_chars", "result_chars", "detail_chars", "output_bytes", "pid", "remaining_model_calls", "remaining_tool_calls", "remaining_output_chars"})
_BOOLEAN_FIELDS = frozenset({"is_complete", "cleanup_confirmed", "timed_out", "cancelled", "truncated"})
_HASH_FIELDS = frozenset({"result_sha256", "output_sha256", "diff_sha256", "snapshot_sha256", "before_sha256", "after_sha256", "patch_sha256", "stdout_sha256", "stderr_sha256"})
_TRANSITIONS = {"proposed": {"approved", "cancelled"}, "approved": {"executing", "cancelled"}, "executing": _TERMINAL_OPERATIONS}
_SCHEMA = (
    "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, workspace TEXT NOT NULL, policy_version TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, data TEXT NOT NULL)",
    "CREATE TABLE events (event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), sequence INTEGER NOT NULL CHECK(sequence >= 0), type TEXT NOT NULL, created_at REAL NOT NULL, data TEXT NOT NULL, UNIQUE(session_id, sequence), UNIQUE(event_id, session_id))",
    "CREATE TABLE checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), event_id TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, data TEXT NOT NULL, FOREIGN KEY(event_id, session_id) REFERENCES events(event_id, session_id))",
    "CREATE TABLE operations (operation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), action TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE(operation_id, session_id))",
    "CREATE TABLE receipts (receipt_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), operation_id TEXT NOT NULL UNIQUE, event_id TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, data TEXT NOT NULL, FOREIGN KEY(operation_id, session_id) REFERENCES operations(operation_id, session_id), FOREIGN KEY(event_id, session_id) REFERENCES events(event_id, session_id))",
)
_COLUMNS = {
    "sessions": {"session_id", "run_id", "workspace", "policy_version", "status", "revision", "created_at", "updated_at", "data"},
    "events": {"event_id", "session_id", "sequence", "type", "created_at", "data"},
    "checkpoints": {"checkpoint_id", "session_id", "event_id", "created_at", "data"},
    "operations": {"operation_id", "session_id", "action", "status", "revision", "data"},
    "receipts": {"receipt_id", "session_id", "operation_id", "event_id", "created_at", "data"},
}


class PersistenceError(RuntimeError):
    pass


class PersistenceConflict(PersistenceError):
    pass


def _encoded(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        raise PersistenceError("审计数据不是有效的 JSON。") from error


def _summary(value):
    encoded = _encoded(value).encode("utf-8")
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "size_bytes": len(encoded)}


def _identifier(value):
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise PersistenceError("审计记录编号无效。")
    return value


def _policy(value):
    if not isinstance(value, str) or _POLICY_VERSION.fullmatch(value) is None:
        raise PersistenceError("审计策略版本无效。")
    return value


def _hash(value):
    return value if isinstance(value, str) and _SHA256.fullmatch(value) is not None else None


def _integer(value, *, signed=False):
    return type(value) is int and -(2**63 if signed else 0) <= value <= 2**63 - 1


def _payload(value):
    summary = _summary(value)
    projected = {"payload_sha256": summary["sha256"], "payload_size_bytes": summary["size_bytes"]}
    if not isinstance(value, dict):
        return projected
    for key in ("status", "finish_reason"):
        if isinstance(value.get(key), str) and value[key] in _STATUSES:
            projected[key] = value[key]
    if isinstance(value.get("action"), str) and value["action"] in _ACTIONS:
        projected["action"] = value["action"]
    if isinstance(value.get("tool_name"), str) and value["tool_name"] in _TOOLS:
        projected["tool_name"] = value["tool_name"]
    for key in _INTEGER_FIELDS:
        if _integer(value.get(key), signed=key == "exit_code"):
            projected[key] = value[key]
    for key in ("elapsed_ms", "duration_ms", "turn_duration_ms"):
        number = value.get(key)
        if isinstance(number, (int, float)) and not isinstance(number, bool) and 0 <= number <= 2**63 - 1 and math.isfinite(number):
            projected[key] = number
    if type(value.get("telemetry_version")) is int and value["telemetry_version"] == 1:
        projected["telemetry_version"] = 1
        for key in ("turn_id", "span_id", "parent_span_id", "call_id", "operation_id"):
            identifier = value.get(key)
            if isinstance(identifier, str) and _IDENTIFIER.fullmatch(identifier) is not None:
                projected[key] = identifier
    timestamp = value.get("timestamp")
    if isinstance(timestamp, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", timestamp, re.ASCII) is not None:
        projected["timestamp"] = timestamp
    if isinstance(value.get("decision"), str) and value["decision"] in {"approved", "denied", "pending"}:
        projected["decision"] = value["decision"]
    for key in _BOOLEAN_FIELDS:
        if type(value.get(key)) is bool:
            projected[key] = value[key]
    for key in _HASH_FIELDS:
        if _hash(value.get(key)) is not None:
            projected[key] = value[key]
    runtime = value.get("runtime")
    if isinstance(runtime, dict):
        evidence: dict[str, object] = {}
        for key in ("client_version", "server_version", "python_version"):
            version = runtime.get(key)
            if isinstance(version, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+_-]{0,63}", version) is not None:
                evidence[key] = version
        checks = runtime.get("checks")
        if isinstance(checks, dict):
            evidence["checks"] = {key: checks[key] for key in PROBE_CHECKS if type(checks.get(key)) is bool}
        if type(runtime.get("cleanup_confirmed")) is bool:
            evidence["cleanup_confirmed"] = runtime["cleanup_confirmed"]
        if evidence:
            projected["runtime"] = evidence
    if "operation_session_id" in value:
        projected["operation_session_id"] = _identifier(value["operation_session_id"])
    web_enums = {
        "web_mode": {"demo", "model", "tool"},
        "web_status": {"running", "awaiting_approval", "cancelling", "cancelled", "incomplete", "completed", "truncated", "failed", "denied", "conflict", "unknown", "interrupted", "backend_unavailable", "budget_exhausted", "repair_exhausted"},
        "web_approval_status": {"none", "pending", "approved", "denied", "expired", "cancelled", "conflict"},
        "web_report_status": {"progress", "waiting", "ready", "blocked", "failed", "dropped"},
        "web_event_type": {"task_started", "task_finished", "task_recovered", "approval_preview", "approval_decided", "model_delta", "chat_turn", "task_interrupted", "task_cancelled"},
        "web_error_code": {"approval_expired", "approval_denied", "approval_conflict", "workspace_changed", "snapshot_unavailable", "operation_outcome_unknown", "persistence_error", "model_error", "protocol_error", "tool_error", "cancelled", "server_restarted", "isolation_unavailable", "configuration_error", "authentication_error", "rate_limited", "timeout", "network_error", "provider_error", "output_budget_exhausted", "model_turn_budget_exhausted", "tool_budget_exhausted", "repair_budget_exhausted", "invalid_arguments"},
    }
    for key, allowed in web_enums.items():
        if isinstance(value.get(key), str) and value[key] in allowed:
            projected[key] = value[key]
    for key in ("web_request_id_sha256", "web_request_sha256"):
        if _hash(value.get(key)) is not None:
            projected[key] = value[key]
    if "web_run_id" in value:
        projected["web_run_id"] = _identifier(value["web_run_id"])
    return projected


class SQLiteStore:
    def __init__(self, state_directory, *, workspace):
        self._lock = RLock()
        self._connection = None
        try:
            self.workspace = resolve_workspace_root(workspace)
            raw = os.fspath(state_directory)
            if not isinstance(raw, str) or not raw or "\x00" in raw:
                raise PersistenceError("状态目录无效。")
            _reject_device_or_unc(raw)
            _reject_bad_component_names(raw)
            if ":" in ntpath.splitdrive(raw)[1]:
                raise PersistenceError("状态目录不允许 ADS 路径。")
            candidate = Path(os.path.abspath(os.path.expanduser(raw)))
            _check_existing_components(candidate)
            self.state_directory = candidate.resolve()
            if self.state_directory.is_relative_to(self.workspace) or self.workspace.is_relative_to(self.state_directory):
                raise PersistenceError("状态目录必须独立位于工作区之外。")
            self.state_directory.mkdir(parents=True, exist_ok=True)
            _check_existing_components(self.state_directory)
            if not self.state_directory.is_dir():
                raise PersistenceError("状态目录不是普通目录。")
            self.db_path = self.state_directory / "state.sqlite3"
            self._validate_paths()
            existed = self.db_path.exists()
            if not existed:
                descriptor = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
            self._validate_paths()
            self._database_identity = self._identity(self.db_path)
            self._connection = sqlite3.connect(self.db_path, timeout=10, isolation_level=None, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            version = self._database.execute("PRAGMA user_version").fetchone()[0]
            tables = self._database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
            if version != SCHEMA_VERSION and (existed or version != 0 or tables):
                raise PersistenceError("状态数据库版本不受支持。")
            if self._database.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise PersistenceError("状态数据库已损坏。")
            if existed:
                self._validate_schema()
            self._database.execute("PRAGMA foreign_keys=ON")
            self._database.execute("PRAGMA synchronous=FULL")
            self._database.execute("PRAGMA journal_mode=DELETE")
            self._database.execute("PRAGMA trusted_schema=OFF")
            if not existed:
                with self._transaction():
                    for statement in _SCHEMA:
                        self._database.execute(statement)
                    self._database.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                self._validate_schema()
            if self._database.execute("PRAGMA foreign_key_check").fetchall():
                raise PersistenceError("状态数据库关联损坏。")
        except PersistenceError:
            self.close()
            raise
        except (OSError, sqlite3.Error, PathPolicyError, ValueError, RuntimeError) as error:
            self.close()
            raise PersistenceError("无法安全打开状态数据库。") from error

    @property
    def _database(self) -> sqlite3.Connection:
        connection = self._connection
        if connection is None:
            raise PersistenceError("状态数据库已关闭。")
        return connection

    @staticmethod
    def _identity(path):
        metadata = path.lstat()
        return metadata.st_dev, metadata.st_ino

    def _validate_paths(self):
        try:
            _check_existing_components(self.state_directory)
            for suffix in ("", "-journal", "-wal", "-shm"):
                candidate = self.db_path.with_name(self.db_path.name + suffix)
                _check_existing_components(candidate)
                if candidate.exists():
                    metadata = candidate.lstat()
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        raise PersistenceError("数据库与辅助文件必须是独立普通文件。")
            if hasattr(self, "_database_identity") and self._identity(self.db_path) != self._database_identity:
                raise PersistenceError("状态数据库文件身份已变化。")
        except (OSError, PathPolicyError) as error:
            raise PersistenceError("状态数据库路径不安全。") from error

    def _validate_schema(self):
        tables = {row[0] for row in self._database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables != set(_COLUMNS):
            raise PersistenceError("状态数据库结构不受支持。")
        for table, expected in _COLUMNS.items():
            columns = {row[1] for row in self._database.execute(f"PRAGMA table_info({table})")}
            if columns != expected:
                raise PersistenceError("状态数据库字段不受支持。")
        actual = {row[0]: row[1] for row in self._database.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        for statement in _SCHEMA:
            name = statement.split()[2]
            if " ".join(actual[name].split()) != " ".join(statement.split()):
                raise PersistenceError("状态数据库约束不受支持。")
        if self._database.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            raise PersistenceError("状态数据库不允许附加触发器。")

    @contextmanager
    def _transaction(self):
        with self._lock:
            if self._connection is None:
                raise PersistenceError("状态数据库已关闭。")
            try:
                self._validate_paths()
                self._database.execute("BEGIN IMMEDIATE")
                yield
                self._validate_paths()
                self._database.execute("COMMIT")
            except BaseException as error:
                try:
                    if self._connection.in_transaction:
                        self._database.execute("ROLLBACK")
                except sqlite3.Error as rollback_error:
                    self.close()
                    raise PersistenceError("审计事务回滚失败，数据库连接已关闭。") from rollback_error
                if isinstance(error, PersistenceError):
                    raise
                if isinstance(error, (sqlite3.Error, OSError, ValueError, TypeError)):
                    raise PersistenceError("审计事务失败，未提交状态。") from error
                raise

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _session(self, session_id):
        row = self._database.execute("SELECT * FROM sessions WHERE session_id=?", (_identifier(session_id),)).fetchone()
        if row is None:
            raise PersistenceConflict("审计会话不存在。")
        if row["workspace"] != str(self.workspace):
            raise PersistenceConflict("审计会话属于其他工作区。")
        return row

    @staticmethod
    def _decode(row):
        value = dict(row)
        value.update(json.loads(value.pop("data")))
        return value

    def _write_event(self, session_id, event_type, payload, *, operation_id=None, revision=None):
        original = event_type
        event_type = event_type if isinstance(event_type, str) and event_type in _EVENT_TYPES else "custom"
        data = _payload(payload)
        if operation_id is not None:
            data["operation_id"] = _identifier(operation_id)
            data["revision"] = revision
        if event_type == "custom":
            data["type_sha256"] = _summary(original)["sha256"]
        sequence = self._database.execute("SELECT COALESCE(MAX(sequence), -1) + 1 FROM events WHERE session_id=?", (session_id,)).fetchone()[0]
        event = {"event_id": str(uuid4()), "session_id": session_id, "sequence": sequence, "type": event_type, "created_at": time(), **data}
        self._database.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", (event["event_id"], session_id, sequence, event_type, event["created_at"], _encoded(data)))
        return event

    def _checkpoint(self, session, source):
        if not isinstance(source, dict):
            raise PersistenceError("检查点必须是对象。")
        if source.get("workspace") != session["workspace"] or source.get("policy_version") != session["policy_version"]:
            raise PersistenceConflict("检查点绑定与审计会话不一致。")
        schema_version = source.get("schema_version", SCHEMA_VERSION)
        if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
            raise PersistenceError("检查点结构版本无效。")
        git_head = source.get("git_head")
        if git_head is not None and (not isinstance(git_head, str) or _GIT_HEAD.fullmatch(git_head) is None):
            raise PersistenceError("检查点 Git 指纹无效。")
        git_status = source.get("git_head_status")
        if git_status not in {"captured", "not_repository", "unavailable", "unborn"}:
            raise PersistenceError("检查点 Git 状态无效。")
        snapshot_hash = source.get("snapshot_sha256")
        if snapshot_hash is not None and _hash(snapshot_hash) is None:
            raise PersistenceError("检查点快照指纹无效。")
        snapshot_status = source.get("snapshot_status", "captured" if snapshot_hash else "not_captured")
        if snapshot_status not in {"captured", "not_captured", "unavailable", "cancelled", "timeout"}:
            raise PersistenceError("检查点快照状态无效。")
        if (snapshot_status == "captured") != (snapshot_hash is not None):
            raise PersistenceError("检查点快照状态与指纹不一致。")
        source_files = source.get("files", [])
        source_directories = source.get("directories", [])
        if not isinstance(source_files, list) or len(source_files) > 10000 or not isinstance(source_directories, list) or len(source_directories) > 100000:
            raise PersistenceError("检查点路径清单无效。")
        files = []
        for item in source_files:
            if not isinstance(item, dict) or _hash(item.get("sha256")) is None or not _integer(item.get("size_bytes")) or type(item.get("mode")) is not int or item["mode"] not in {0o644, 0o755}:
                raise PersistenceError("检查点文件元数据无效。")
            files.append({"path": self._manifest_path(item.get("path")), "sha256": item["sha256"], "size_bytes": item["size_bytes"], "mode": item["mode"]})
        directories = [self._manifest_path(path, directory=True) for path in source_directories]
        if len({item["path"] for item in files}) != len(files) or len(set(directories)) != len(directories):
            raise PersistenceError("检查点路径不能重复。")
        if snapshot_status != "captured" and (files or directories):
            raise PersistenceError("未捕获快照不能附带清单。")
        budgets = source.get("budgets", {})
        if not isinstance(budgets, dict):
            raise PersistenceError("检查点预算无效。")
        projected_budgets = {}
        for key in _BUDGET_KEYS:
            if key in budgets:
                if not _integer(budgets[key]):
                    raise PersistenceError("检查点预算无效。")
                projected_budgets[key] = budgets[key]
        result = {"workspace": session["workspace"], "schema_version": schema_version, "policy_version": session["policy_version"], "git_head": git_head, "git_head_status": git_status, "snapshot_sha256": snapshot_hash, "snapshot_status": snapshot_status, "files": files, "directories": directories, "budgets": projected_budgets}
        if "selected_paths" in source:
            selected_paths = source["selected_paths"]
            if not isinstance(selected_paths, list) or not 1 <= len(selected_paths) <= 32:
                raise PersistenceError("检查点选择范围无效。")
            selected_paths = [self._manifest_path(path, directory=True) for path in selected_paths]
            if len(set(selected_paths)) != len(selected_paths):
                raise PersistenceError("检查点选择范围不能重复。")
            result["selected_paths"] = selected_paths
        return result

    @staticmethod
    def _manifest_path(value, *, directory=False):
        if not isinstance(value, str) or not value:
            raise PersistenceError("检查点路径无效。")
        try:
            relative = _relative_path(value)
            if relative.as_posix() != value or (value == "." and not directory) or is_sensitive_path(relative) or any(part.casefold() in SKIPPED_DIRECTORY_NAMES or part.casefold() in {".migration-backups", ".document-backups"} for part in relative.parts):
                raise PersistenceError("检查点路径不允许记录。")
        except PathPolicyError as error:
            raise PersistenceError("检查点路径不允许记录。") from error
        return value

    def _write_checkpoint(self, session, event, checkpoint):
        data = self._checkpoint(session, checkpoint)
        self._database.execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)", (str(uuid4()), session["session_id"], event["event_id"], time(), _encoded(data)))

    def create_session(self, *, session_id, run_id, workspace, policy_version, task=""):
        session_id, run_id = _identifier(session_id), _identifier(run_id)
        policy_version = _policy(policy_version)
        if str(resolve_workspace_root(workspace)) != str(self.workspace):
            raise PersistenceConflict("会话工作区与数据库绑定不一致。")
        task_summary = _summary(task)
        data = {"task_sha256": task_summary["sha256"], "task_size_bytes": task_summary["size_bytes"]}
        created_at = time()
        with self._transaction():
            if self._database.execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone() is not None:
                raise PersistenceConflict("审计会话编号已存在。")
            self._database.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (session_id, run_id, str(self.workspace), policy_version, "running", 0, created_at, created_at, _encoded(data)))
            self._write_event(session_id, "session_created", {"status": "running"})
            result = self._decode(self._session(session_id))
        return result

    def append_event(self, session_id, event_type, *, payload=None, checkpoint=None):
        with self._transaction():
            session = self._session(session_id)
            event = self._write_event(session_id, event_type, payload)
            if checkpoint is not None:
                self._write_checkpoint(session, event, checkpoint)
        return event

    def _operation(self, session, source):
        if not isinstance(source, dict):
            raise PersistenceError("操作审计数据无效。")
        operation_id = _identifier(source.get("operation_id"))
        for key in ("run_id", "workspace", "policy_version"):
            if source.get(key) != session[key]:
                raise PersistenceConflict("操作绑定与审计会话不一致。")
        action, status = source.get("action"), source.get("status")
        if not isinstance(action, str) or action not in _ACTIONS or not isinstance(status, str) or status not in _OPERATION_STATUSES:
            raise PersistenceError("操作动作或状态不受支持。")
        arguments = _summary(source.get("arguments", {}))
        target_snapshot = _hash(source.get("target_snapshot"))
        if target_snapshot is None:
            raise PersistenceConflict("操作目标快照指纹无效。")
        identity = _summary({key: source.get(key) for key in ("session_id", "actor", "run_id", "workspace", "policy_version", "created_at", "ttl_seconds")})
        data = {"operation_id": operation_id, "action": action, "run_id": session["run_id"], "workspace": session["workspace"], "policy_version": session["policy_version"], "identity_sha256": identity["sha256"], "arguments_sha256": arguments["sha256"], "arguments_size_bytes": arguments["size_bytes"], "target_snapshot_sha256": target_snapshot}
        return data, status

    def transition_operation(self, session_id, operation, *, checkpoint, receipt=None, expected_status=None, event_type="operation_changed"):
        with self._transaction():
            session = self._session(session_id)
            data, status = self._operation(session, operation)
            operation_id = data["operation_id"]
            previous = self._database.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if expected_status is None:
                if previous is not None or status != "proposed" or receipt is not None:
                    raise PersistenceConflict("只能首次记录 proposed 操作。")
                revision = 0
                self._database.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)", (operation_id, session_id, data["action"], status, revision, _encoded(data)))
            else:
                preview = expected_status == status == "proposed" and event_type == "operation_previewed" and receipt is None
                if previous is None or previous["session_id"] != session_id or previous["status"] != expected_status or not (preview or status in _TRANSITIONS.get(expected_status, set())):
                    raise PersistenceConflict("操作状态已变化或转换不被允许。")
                if json.loads(previous["data"]) != data:
                    raise PersistenceConflict("操作不可变身份、参数或目标发生变化。")
                revision = previous["revision"] + 1
                changed = self._database.execute("UPDATE operations SET status=?, revision=? WHERE operation_id=? AND session_id=? AND status=? AND revision=?", (status, revision, operation_id, session_id, expected_status, previous["revision"]))
                if changed.rowcount != 1:
                    raise PersistenceConflict("操作状态更新发生冲突。")
            if receipt is None and isinstance(operation, dict) and operation.get("receipt") is not None:
                receipt = operation["receipt"]
            if receipt is not None and status not in _TERMINAL_OPERATIONS:
                raise PersistenceConflict("执行回执只能关联终态。")
            if expected_status == "executing" and status in _TERMINAL_OPERATIONS and not isinstance(receipt, dict):
                raise PersistenceError("执行终态必须附带持久化回执。")
            if receipt is not None:
                if not isinstance(receipt, dict):
                    raise PersistenceError("执行回执必须是对象。")
                receipt_status = receipt.get("status")
                if receipt_status != status and not (status == "failed" and receipt_status == "unavailable"):
                    raise PersistenceConflict("执行回执与操作终态不一致。")
            event = self._write_event(session_id, event_type, {"status": status, "action": data["action"]}, operation_id=operation_id, revision=revision)
            self._write_checkpoint(session, event, checkpoint)
            if receipt is not None:
                if not isinstance(receipt, dict):
                    raise PersistenceError("执行回执必须是对象。")
                projected = _payload(receipt)
                self._database.execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)", (str(uuid4()), session_id, operation_id, event["event_id"], time(), _encoded(projected)))
            result = {**data, "session_id": session_id, "status": status, "revision": revision}
        return result

    def update_session(self, session_id, *, status, payload=None, checkpoint=None, event_type="session_updated"):
        if not isinstance(status, str) or status not in _STATUSES:
            raise PersistenceError("会话状态不受支持。")
        with self._transaction():
            session = self._session(session_id)
            if session["status"] != "running":
                raise PersistenceConflict("审计会话已经结束。")
            event = self._write_event(session_id, event_type, {"status": status, "payload": payload})
            if checkpoint is not None:
                self._write_checkpoint(session, event, checkpoint)
            self._database.execute("UPDATE sessions SET status=?, revision=revision+1, updated_at=? WHERE session_id=? AND revision=?", (status, time(), session_id, session["revision"]))
            result = self._decode(self._session(session_id))
        return result

    def read_session(self, session_id):
        with self._transaction():
            result = {"session": self._decode(self._session(session_id))}
            for table, ordering in (("events", "sequence"), ("operations", "operation_id")):
                result[table] = [self._decode(row) for row in self._database.execute(f"SELECT * FROM {table} WHERE session_id=? ORDER BY {ordering}", (session_id,))]
            for table in ("checkpoints", "receipts"):
                query = f"SELECT record.* FROM {table} AS record JOIN events ON record.event_id=events.event_id AND record.session_id=events.session_id WHERE record.session_id=? ORDER BY events.sequence"
                result[table] = [self._decode(row) for row in self._database.execute(query, (session_id,))]
        return result

    def list_sessions(self):
        """Return compact session metadata for the store's bound workspace."""
        with self._transaction():
            rows = self._database.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC, session_id"
            ).fetchall()
            return [{key: row[key] for key in ("session_id", "run_id", "workspace", "policy_version", "status", "revision", "created_at", "updated_at")} for row in rows if row["workspace"] == str(self.workspace)]

    @staticmethod
    def _read_limit(value, maximum):
        if type(value) is not int or not 1 <= value <= maximum:
            raise PersistenceError("历史读取预算无效。")
        return value

    def _session_metadata(self, session_id):
        columns = "session_id,run_id,workspace,policy_version,status,revision,created_at,updated_at"
        row = self._database.execute(f"SELECT {columns} FROM sessions WHERE session_id=?", (_identifier(session_id),)).fetchone()
        if row is None or row["workspace"] != str(self.workspace):
            raise PersistenceConflict("审计会话不存在或属于其他工作区。")
        return dict(row)

    def list_sessions_page(self, *, limit=100, offset=0):
        """Read bounded session metadata without loading conversation bodies."""
        limit = self._read_limit(limit, 200)
        if type(offset) is not int or not 0 <= offset <= 2**31 - 1:
            raise PersistenceError("历史读取偏移无效。")
        with self._transaction():
            rows = self._database.execute(
                "SELECT session_id,run_id,workspace,policy_version,status,revision,created_at,updated_at FROM sessions WHERE workspace=? ORDER BY updated_at DESC,session_id LIMIT ? OFFSET ?",
                (str(self.workspace), limit + 1, offset),
            ).fetchall()
        return {"sessions": [dict(row) for row in rows[:limit]], "truncated": len(rows) > limit}

    def _record_page(self, table, session_id, limit, *, event_type=None):
        # A checkpoint manifest can itself be large. Skip its JSON body in SQL
        # before crossing into Python; callers still receive record identity.
        columns = ",".join(f"record.{key}" for key in sorted(_COLUMNS[table] - {"data"}))
        columns += ",CASE WHEN length(CAST(record.data AS BLOB))<=16384 THEN record.data ELSE '{}' END AS data,length(CAST(record.data AS BLOB))>16384 AS data_truncated"
        parameters = [session_id]
        query = f"SELECT {columns} FROM {table} AS record"
        if table in {"checkpoints", "receipts"}:
            query += " JOIN events ON record.event_id=events.event_id AND record.session_id=events.session_id"
            ordering = "events.sequence"
        else:
            ordering = "record.sequence" if table == "events" else "record.operation_id"
        query += " WHERE record.session_id=?"
        if event_type is not None:
            query += " AND record.type=?"
            parameters.append(event_type)
        query += f" ORDER BY {ordering} DESC LIMIT ?"
        rows = self._database.execute(query, (*parameters, limit + 1)).fetchall()
        records = [self._decode(row) for row in reversed(rows[:limit])]
        for record in records:
            record["data_truncated"] = bool(record["data_truncated"])
        return records, len(rows) > limit or any(record["data_truncated"] for record in records)

    def read_events(self, session_id, *, limit=100, event_type=None):
        """Read at most limit latest projected events, in sequence order."""
        limit = self._read_limit(limit, 1000)
        if event_type is not None and event_type not in _EVENT_TYPES:
            raise PersistenceError("历史事件类型无效。")
        with self._transaction():
            self._session_metadata(session_id)
            events, truncated = self._record_page("events", session_id, limit, event_type=event_type)
        return {"events": events, "truncated": truncated}

    def read_session_page(self, session_id, *, max_events=100, max_records=100):
        """Browse bounded audit records; session metadata excludes chat bodies.

        Oversized record JSON is omitted and marked data_truncated. Recovery
        continues to use read_session(), whose complete contract is unchanged.
        """
        max_events = self._read_limit(max_events, 1000)
        max_records = self._read_limit(max_records, 1000)
        with self._transaction():
            result = {"session": self._session_metadata(session_id), "truncation": {}}
            for table in ("events", "operations", "checkpoints", "receipts"):
                result[table], truncated = self._record_page(table, session_id, max_events if table == "events" else max_records)
                result["truncation"][table] = truncated
        result["truncated"] = any(result["truncation"].values())
        return result

    def save_conversation(self, session_id, *, messages, turns, checkpoint, expected_revision=None, status="running"):
        """Atomically save a redacted chat history and its checkpoint.

        Chat data uses a separate validator from hash-only audit payloads.
        """
        session_id = _identifier(session_id)
        if type(turns) is not int or not 0 <= turns <= 2**63 - 1:
            raise PersistenceError("聊天会话数据无效。")
        if not isinstance(status, str) or status not in _STATUSES:
            raise PersistenceError("聊天会话状态不受支持。")
        from app.runtime.conversation import CHAT_POLICY_VERSION, safe_messages
        with self._transaction():
            session = self._session(session_id)
            if session["policy_version"] != CHAT_POLICY_VERSION or self._database.execute("SELECT 1 FROM operations WHERE session_id=?", (session_id,)).fetchone() is not None:
                raise PersistenceConflict("只有只读聊天会话可以保存聊天历史。")
            if expected_revision is not None and session["revision"] != expected_revision:
                raise PersistenceConflict("聊天会话已被其他进程更新。")
            messages = safe_messages(messages)
            data = json.loads(session["data"])
            data["conversation"] = {"messages": messages, "turns": turns}
            event = self._write_event(session_id, "session_updated", {"status": status, "turns": turns})
            self._write_checkpoint(session, event, checkpoint)
            changed = self._database.execute(
                "UPDATE sessions SET status=?, revision=revision+1, updated_at=?, data=? WHERE session_id=? AND revision=?",
                (status, time(), _encoded(data), session_id, session["revision"]),
            )
            if changed.rowcount != 1:
                raise PersistenceConflict("聊天会话更新发生冲突。")
            return self._decode(self._session(session_id))

    def recover_operation(self, session_id, operation_id, *, status, checkpoint, receipt=None, expected_status="executing", event_type="operation_recovered"):
        """Persist a conservative recovery decision without execution authority."""
        session_id = _identifier(session_id)
        operation_id = _identifier(operation_id)
        if status not in _TERMINAL_OPERATIONS or status not in {"cancelled", "unknown"}:
            raise PersistenceError("恢复终态无效。")
        allowed_recovery = {"proposed": "cancelled", "approved": "cancelled", "executing": "unknown"}
        if expected_status not in allowed_recovery or allowed_recovery[expected_status] != status:
            raise PersistenceError("恢复前状态无效。")
        with self._transaction():
            session = self._session(session_id)
            row = self._database.execute("SELECT * FROM operations WHERE operation_id=? AND session_id=?", (operation_id, session_id)).fetchone()
            if row is None:
                raise PersistenceConflict("审计操作不存在。")
            if row["status"] != expected_status:
                raise PersistenceConflict("操作状态已变化，恢复决策失效。")
            if not isinstance(receipt, dict) or receipt.get("status") != status:
                raise PersistenceError("恢复回执无效。")
            revision = row["revision"] + 1
            changed = self._database.execute(
                "UPDATE operations SET status=?, revision=? WHERE operation_id=? AND session_id=? AND status=? AND revision=?",
                (status, revision, operation_id, session_id, expected_status, row["revision"]),
            )
            if changed.rowcount != 1:
                raise PersistenceConflict("恢复状态更新发生冲突。")
            event = self._write_event(session_id, event_type, {"status": status, "action": row["action"]}, operation_id=operation_id, revision=revision)
            self._write_checkpoint(session, event, checkpoint)
            self._database.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid4()), session_id, operation_id, event["event_id"], time(), _encoded(_payload(receipt))),
            )
            data = json.loads(row["data"])
            return {**data, "session_id": session_id, "status": status, "revision": revision}

