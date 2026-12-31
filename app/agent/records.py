"""Shared audit schema, validation and record operations."""

import hashlib
import json
import math
from pathlib import Path
import re
from time import time
from uuid import uuid4

from app.core.errors import PersistenceError, PersistenceConflict
from app.execution.docker import PROBE_CHECKS
from app.policy.paths import PathPolicyError, _relative_path, is_sensitive_path, resolve_workspace_root
from app.tools.filesystem import SKIPPED_DIRECTORY_NAMES
from app.models.redaction import redact_value
from app.agent.task_metrics import token_usage_from_event
from app.agent.usage import checked_observation


SCHEMA_VERSION = 2
CHECKPOINT_SCHEMA_VERSION = 1
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_POLICY_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z", re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_GIT_HEAD = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z", re.ASCII)
_ACTIONS = frozenset({"apply_patch", "run_tests", "run_command", "propose_patch", "read_file", "list_files", "search_text", "git_status", "git_diff"})
_TOOLS = _ACTIONS | frozenset({"rules", "semantic_search", "load_skill", "read_skill_file"})
_OPERATION_STATUSES = frozenset({"proposed", "approved", "executing", "succeeded", "failed", "cancelled", "unknown"})
_TERMINAL_OPERATIONS = frozenset({"succeeded", "failed", "cancelled", "unknown"})
_STATUSES = _OPERATION_STATUSES | frozenset({"running", "started", "completed", "incomplete", "truncated", "budget_exhausted", "awaiting_approval", "denied", "unavailable", "timeout", "error", "success", "ok", "deferred", "repair_exhausted", "not_captured", "captured", "not_repository", "unborn", "stop", "tool_calls", "length", "conflict", "backend_unavailable", "interrupted"})
_EVENT_TYPES = frozenset({"session_created", "session_updated", "message_recorded", "session_cancelled", "run_started", "run_finished", "model_started", "model_finished", "model_sample", "tool_started", "tool_finished", "tool_skipped", "approval_required", "approval_decided", "approval_resolved", "process_started", "process_output", "process_finished", "operation_changed", "operation_proposed", "operation_previewed", "operation_approved", "operation_executing", "operation_finished", "operation_cancelled", "checkpoint_created", "custom"})
_EVENT_TYPES |= frozenset({"task_approval_requested", "task_approval_decided"})
_BUDGET_KEYS = frozenset({"model_calls", "tool_calls", "repair_attempts", "max_model_turns", "max_tool_calls", "max_output_chars", "max_repair_attempts"})
_INTEGER_FIELDS = _BUDGET_KEYS | frozenset({"model_call", "exit_code", "tests_run", "files_changed", "total_bytes", "size_bytes", "output_chars", "count", "visible_chars", "delta_chars", "result_chars", "detail_chars", "output_bytes", "pid", "remaining_model_calls", "remaining_tool_calls", "remaining_output_chars"})
_BOOLEAN_FIELDS = frozenset({"is_complete", "cleanup_confirmed", "timed_out", "cancelled", "truncated"})
_HASH_FIELDS = frozenset({"result_sha256", "output_sha256", "diff_sha256", "snapshot_sha256", "before_sha256", "after_sha256", "patch_sha256", "stdout_sha256", "stderr_sha256"})
_TRANSITIONS = {"proposed": {"approved", "cancelled"}, "approved": {"executing", "cancelled"}, "executing": _TERMINAL_OPERATIONS}
_SCHEMA_V1 = (
    "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, workspace TEXT NOT NULL, policy_version TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, data TEXT NOT NULL)",
    "CREATE TABLE events (event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), sequence INTEGER NOT NULL CHECK(sequence >= 0), type TEXT NOT NULL, created_at REAL NOT NULL, data TEXT NOT NULL, UNIQUE(session_id, sequence), UNIQUE(event_id, session_id))",
    "CREATE TABLE checkpoints (checkpoint_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), event_id TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, data TEXT NOT NULL, FOREIGN KEY(event_id, session_id) REFERENCES events(event_id, session_id))",
    "CREATE TABLE operations (operation_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), action TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL, data TEXT NOT NULL, UNIQUE(operation_id, session_id))",
    "CREATE TABLE receipts (receipt_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(session_id), operation_id TEXT NOT NULL UNIQUE, event_id TEXT NOT NULL UNIQUE, created_at REAL NOT NULL, data TEXT NOT NULL, FOREIGN KEY(operation_id, session_id) REFERENCES operations(operation_id, session_id), FOREIGN KEY(event_id, session_id) REFERENCES events(event_id, session_id))",
)
_SCHEMA = _SCHEMA_V1 + (
    "CREATE TABLE requests (workspace TEXT NOT NULL, scope TEXT NOT NULL, request_id_sha256 TEXT NOT NULL, payload_sha256 TEXT NOT NULL, session_id TEXT NOT NULL REFERENCES sessions(session_id), PRIMARY KEY(workspace, scope, request_id_sha256))",
    "CREATE TABLE task_metadata (session_id TEXT PRIMARY KEY REFERENCES sessions(session_id), updated_at REAL NOT NULL, data TEXT NOT NULL)",
)
_INDEXES = (
    "CREATE INDEX sessions_page ON sessions(workspace, updated_at DESC, session_id)",
    "CREATE INDEX chat_sessions_page ON sessions(workspace, policy_version, updated_at DESC, session_id)",
    "CREATE INDEX event_runs ON events(session_id, sequence) WHERE json_extract(data,'$.web_run_id') IS NOT NULL",
)
_COLUMNS = {
    "sessions": {"session_id", "run_id", "workspace", "policy_version", "status", "revision", "created_at", "updated_at", "data"},
    "events": {"event_id", "session_id", "sequence", "type", "created_at", "data"},
    "checkpoints": {"checkpoint_id", "session_id", "event_id", "created_at", "data"},
    "operations": {"operation_id", "session_id", "action", "status", "revision", "data"},
    "receipts": {"receipt_id", "session_id", "operation_id", "event_id", "created_at", "data"},
    "requests": {"workspace", "scope", "request_id_sha256", "payload_sha256", "session_id"},
    "task_metadata": {"session_id", "updated_at", "data"},
}


def _encoded(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        raise PersistenceError("Audit data is not valid JSON.") from error


def _summary(value):
    encoded = _encoded(value).encode("utf-8")
    return {"sha256": hashlib.sha256(encoded).hexdigest(), "size_bytes": len(encoded)}


def _identifier(value):
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise PersistenceError("Invalid audit record ID.")
    return value


def _policy(value):
    if not isinstance(value, str) or _POLICY_VERSION.fullmatch(value) is None:
        raise PersistenceError("Invalid audit policy version.")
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
    for key in ("elapsed_ms", "duration_ms", "turn_duration_ms", "approval_wait_ms"):
        number = value.get(key)
        if isinstance(number, (int, float)) and not isinstance(number, bool) and 0 <= number <= 2**63 - 1 and math.isfinite(number):
            projected[key] = number
    usage = token_usage_from_event(value)
    if usage is not None:
        projected["token_usage"] = usage
    if "usage_observation" in value:
        try:
            projected["usage_observation"] = checked_observation(value["usage_observation"])
        except ValueError:
            pass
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
    diagnosis = value.get("diagnosis")
    if isinstance(diagnosis, dict):
        details = {}
        categories = {"backend_unavailable", "container_isolation_unverified", "runtime_isolation_unverified", "startup_failed", "oom", "test_failed", "succeeded", "timeout", "cancelled", "output_limit", "backend_disconnected", "cleanup_unconfirmed"}
        if isinstance(diagnosis.get("category"), str) and diagnosis["category"] in categories:
            details["category"] = diagnosis["category"]
        for key in ("oom_killed", "state_error"):
            if type(diagnosis.get(key)) is bool:
                details[key] = diagnosis[key]
        if _integer(diagnosis.get("exit_code"), signed=True):
            details["exit_code"] = diagnosis["exit_code"]
        if isinstance(diagnosis.get("container_status"), str) and diagnosis["container_status"] in {"created", "running", "paused", "restarting", "removing", "exited", "dead"}:
            details["container_status"] = diagnosis["container_status"]
        if details:
            projected["diagnosis"] = details
    metrics = value.get("metrics")
    if isinstance(metrics, dict):
        measurements = {}
        for key in ("containers_created", "docker_commands", "snapshot_bytes"):
            if _integer(metrics.get(key)):
                measurements[key] = metrics[key]
        for key in ("duration_ms", "work_ms", "diagnostic_ms", "cleanup_ms"):
            number = metrics.get(key)
            if isinstance(number, (int, float)) and not isinstance(number, bool) and 0 <= number <= 2**63 - 1 and math.isfinite(number):
                measurements[key] = number
        if measurements:
            projected["metrics"] = measurements
    if "operation_session_id" in value:
        projected["operation_session_id"] = _identifier(value["operation_session_id"])
    if "task_operation" in value:
        linked = value["task_operation"]
        if not isinstance(linked, dict) or set(linked) != {"workspace", "session_id"}:
            raise PersistenceError("Invalid subtask operation link.")
        projected["task_operation"] = {"workspace": str(resolve_workspace_root(linked["workspace"])),
                                       "session_id": _identifier(linked["session_id"])}
    web_enums = {
        "web_mode": {"demo", "model", "tool"},
        "web_status": {"running", "pausing", "paused", "awaiting_approval", "cancelling", "cancelled", "incomplete", "completed", "truncated", "failed", "denied", "conflict", "unknown", "interrupted", "backend_unavailable", "budget_exhausted", "repair_exhausted"},
        "web_approval_status": {"none", "pending", "approved", "denied", "expired", "cancelled", "conflict"},
        "web_report_status": {"progress", "waiting", "ready", "blocked", "failed", "dropped"},
        "web_event_type": {"task_started", "task_finished", "task_recovered", "approval_preview", "approval_decided", "model_delta", "chat_turn", "task_interrupted", "task_cancelled", "task_pause_requested", "task_paused", "task_resumed"},
        "web_error_code": {"approval_expired", "approval_denied", "approval_conflict", "workspace_changed", "snapshot_unavailable", "operation_outcome_unknown", "persistence_error", "model_error", "protocol_error", "tool_error", "cancelled", "server_restarted", "isolation_unavailable", "configuration_error", "authentication_error", "rate_limited", "timeout", "network_error", "provider_error", "output_budget_exhausted", "model_turn_budget_exhausted", "tool_budget_exhausted", "repair_budget_exhausted", "invalid_arguments"},
    }
    for key, allowed in web_enums.items():
        if isinstance(value.get(key), str) and value[key] in allowed:
            projected[key] = value[key]
    for key in ("web_request_id_sha256", "web_request_sha256"):
        if _hash(value.get(key)) is not None:
            projected[key] = value[key]
    for key in ("web_run_id", "web_model_state_id"):
        if key in value:
            projected[key] = _identifier(value[key])
    return projected


class RecordStore:
    """Shared audit validation and record operations for SQLite and PostgreSQL."""

    workspace: Path

    def _execute(self, query, parameters=()):
        raise NotImplementedError

    def _transaction(self, *, write=True):
        raise NotImplementedError

    def check_new_work(self):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError

    def atomic(self):
        return self._transaction()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    @staticmethod
    def _json_text(column, key):
        return f"json_extract({column},'$.{key}')"

    @staticmethod
    def _byte_length(column):
        return f"length(CAST({column} AS BLOB))"

    def _session(self, session_id):
        row = self._execute("SELECT * FROM sessions WHERE session_id=?", (_identifier(session_id),)).fetchone()
        if row is None:
            raise PersistenceConflict("Audit session not found.")
        if row["workspace"] != str(self.workspace):
            raise PersistenceConflict("The audit session belongs to another workspace.")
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
        sequence = self._execute("SELECT COALESCE(MAX(sequence), -1) + 1 AS sequence FROM events WHERE session_id=?", (session_id,)).fetchone()["sequence"]
        event = {"event_id": str(uuid4()), "session_id": session_id, "sequence": sequence, "type": event_type, "created_at": time(), **data}
        self._execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)", (event["event_id"], session_id, sequence, event_type, event["created_at"], _encoded(data)))
        self._update_task_metadata(event)
        return event

    def _update_task_metadata(self, event, *, backfill=False):
        changes = {key: value for key, value in event.items() if key.startswith('web_')}
        if not changes:
            return
        row = self._execute("SELECT data FROM task_metadata WHERE session_id=?", (event['session_id'],)).fetchone()
        data = json.loads(row["data"]) if row else {}
        if changes.get('web_event_type') == 'task_started':
            data.pop('web_error_code', None)
        data.update(changes)
        if 'title' not in data:
            session = self._decode(self._execute('SELECT * FROM sessions WHERE session_id=?', (event['session_id'],)).fetchone())
            data['title'] = next((message.get('content', '')[:120] for message in session.get('conversation', {}).get('messages', []) if message.get('role') == 'user'), 'Chat session')
        self._execute("INSERT INTO task_metadata VALUES (?,?,?) ON CONFLICT(session_id) DO UPDATE SET updated_at=excluded.updated_at,data=excluded.data", (event['session_id'], event['created_at'], _encoded(data)))
        if not backfill:
            self._execute("UPDATE sessions SET updated_at=? WHERE session_id=?", (event['created_at'], event['session_id']))

    def _checkpoint(self, session, source):
        if not isinstance(source, dict):
            raise PersistenceError("A checkpoint must be an object.")
        if source.get("workspace") != session["workspace"] or source.get("policy_version") != session["policy_version"]:
            raise PersistenceConflict("Checkpoint binding does not match the audit session.")
        schema_version = source.get("schema_version", CHECKPOINT_SCHEMA_VERSION)
        if type(schema_version) is not int or schema_version != CHECKPOINT_SCHEMA_VERSION:
            raise PersistenceError("Invalid checkpoint schema version.")
        git_head = source.get("git_head")
        if git_head is not None and (not isinstance(git_head, str) or _GIT_HEAD.fullmatch(git_head) is None):
            raise PersistenceError("Invalid checkpoint Git fingerprint.")
        git_status = source.get("git_head_status")
        if git_status not in {"captured", "not_repository", "unavailable", "unborn"}:
            raise PersistenceError("Invalid checkpoint Git state.")
        snapshot_hash = source.get("snapshot_sha256")
        if snapshot_hash is not None and _hash(snapshot_hash) is None:
            raise PersistenceError("Invalid checkpoint snapshot fingerprint.")
        snapshot_status = source.get("snapshot_status", "captured" if snapshot_hash else "not_captured")
        if snapshot_status not in {"captured", "not_captured", "unavailable", "cancelled", "timeout"}:
            raise PersistenceError("Invalid checkpoint snapshot state.")
        if (snapshot_status == "captured") != (snapshot_hash is not None):
            raise PersistenceError("Checkpoint snapshot state and fingerprint are inconsistent.")
        source_files = source.get("files", [])
        source_directories = source.get("directories", [])
        if not isinstance(source_files, list) or len(source_files) > 10000 or not isinstance(source_directories, list) or len(source_directories) > 100000:
            raise PersistenceError("Invalid checkpoint path manifest.")
        files = []
        for item in source_files:
            if not isinstance(item, dict) or _hash(item.get("sha256")) is None or not _integer(item.get("size_bytes")) or type(item.get("mode")) is not int or item["mode"] not in {0o644, 0o755}:
                raise PersistenceError("Invalid checkpoint file metadata.")
            files.append({"path": self._manifest_path(item.get("path")), "sha256": item["sha256"], "size_bytes": item["size_bytes"], "mode": item["mode"]})
        directories = [self._manifest_path(path, directory=True) for path in source_directories]
        if len({item["path"] for item in files}) != len(files) or len(set(directories)) != len(directories):
            raise PersistenceError("Checkpoint paths must be unique.")
        if snapshot_status != "captured" and (files or directories):
            raise PersistenceError("Uncaptured snapshots must not include a manifest.")
        budgets = source.get("budgets", {})
        if not isinstance(budgets, dict):
            raise PersistenceError("Invalid checkpoint budget.")
        projected_budgets = {}
        for key in _BUDGET_KEYS:
            if key in budgets:
                if not _integer(budgets[key]):
                    raise PersistenceError("Invalid checkpoint budget.")
                projected_budgets[key] = budgets[key]
        result = {"workspace": session["workspace"], "schema_version": schema_version, "policy_version": session["policy_version"], "git_head": git_head, "git_head_status": git_status, "snapshot_sha256": snapshot_hash, "snapshot_status": snapshot_status, "files": files, "directories": directories, "budgets": projected_budgets}
        if "selected_paths" in source:
            selected_paths = source["selected_paths"]
            if not isinstance(selected_paths, list) or not 1 <= len(selected_paths) <= 32:
                raise PersistenceError("Invalid checkpoint selection scope.")
            selected_paths = [self._manifest_path(path, directory=True) for path in selected_paths]
            if len(set(selected_paths)) != len(selected_paths):
                raise PersistenceError("Checkpoint selection scopes must be unique.")
            result["selected_paths"] = selected_paths
        return result

    @staticmethod
    def _manifest_path(value, *, directory=False):
        if not isinstance(value, str) or not value:
            raise PersistenceError("Invalid checkpoint path.")
        try:
            relative = _relative_path(value)
            if relative.as_posix() != value or (value == "." and not directory) or is_sensitive_path(relative) or any(part.casefold() in SKIPPED_DIRECTORY_NAMES or part.casefold() in {".migration-backups", ".document-backups"} for part in relative.parts):
                raise PersistenceError("The checkpoint path cannot be recorded.")
        except PathPolicyError as error:
            raise PersistenceError("The checkpoint path cannot be recorded.") from error
        return value

    def _write_checkpoint(self, session, event, checkpoint):
        data = self._checkpoint(session, checkpoint)
        self._execute("INSERT INTO checkpoints VALUES (?, ?, ?, ?, ?)", (str(uuid4()), session["session_id"], event["event_id"], time(), _encoded(data)))

    def create_session(self, *, session_id, run_id, workspace, policy_version, task=""):
        session_id, run_id = _identifier(session_id), _identifier(run_id)
        policy_version = _policy(policy_version)
        if str(resolve_workspace_root(workspace)) != str(self.workspace):
            raise PersistenceConflict("The session workspace does not match the database binding.")
        task_summary = _summary(task)
        data = {"task_sha256": task_summary["sha256"], "task_size_bytes": task_summary["size_bytes"]}
        created_at = time()
        with self._transaction():
            self.check_new_work()
            if self._execute("SELECT 1 FROM sessions WHERE session_id=?", (session_id,)).fetchone() is not None:
                raise PersistenceConflict("The audit session ID already exists.")
            self._execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (session_id, run_id, str(self.workspace), policy_version, "running", 0, created_at, created_at, _encoded(data)))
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
            raise PersistenceError("Invalid operation audit data.")
        operation_id = _identifier(source.get("operation_id"))
        for key in ("run_id", "workspace", "policy_version"):
            if source.get(key) != session[key]:
                raise PersistenceConflict("Operation binding does not match the audit session.")
        action, status = source.get("action"), source.get("status")
        if not isinstance(action, str) or action not in _ACTIONS or not isinstance(status, str) or status not in _OPERATION_STATUSES:
            raise PersistenceError("Unsupported operation action or state.")
        arguments = _summary(source.get("arguments", {}))
        target_snapshot = _hash(source.get("target_snapshot"))
        if target_snapshot is None:
            raise PersistenceConflict("Invalid operation target snapshot fingerprint.")
        identity = _summary({key: source.get(key) for key in ("session_id", "actor", "run_id", "workspace", "policy_version", "created_at", "ttl_seconds")})
        data = {"operation_id": operation_id, "action": action, "run_id": session["run_id"], "workspace": session["workspace"], "policy_version": session["policy_version"], "identity_sha256": identity["sha256"], "arguments_sha256": arguments["sha256"], "arguments_size_bytes": arguments["size_bytes"], "target_snapshot_sha256": target_snapshot}
        return data, status

    def transition_operation(self, session_id, operation, *, checkpoint, receipt=None, expected_status=None, event_type="operation_changed", completion_evidence=None):
        with self._transaction():
            session = self._session(session_id)
            data, status = self._operation(session, operation)
            operation_id = data["operation_id"]
            previous = self._execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if expected_status is None:
                if previous is not None or status != "proposed" or receipt is not None:
                    raise PersistenceConflict("Only proposed operations may be recorded initially.")
                revision = 0
                self._execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?)", (operation_id, session_id, data["action"], status, revision, _encoded(data)))
            else:
                preview = expected_status == status == "proposed" and event_type == "operation_previewed" and receipt is None
                if previous is None or previous["session_id"] != session_id or previous["status"] != expected_status or not (preview or status in _TRANSITIONS.get(expected_status, set())):
                    raise PersistenceConflict("Operation state changed or the transition is not allowed.")
                if json.loads(previous["data"]) != data:
                    raise PersistenceConflict("Immutable operation identity, arguments, or target changed.")
                revision = previous["revision"] + 1
                changed = self._execute("UPDATE operations SET status=?, revision=? WHERE operation_id=? AND session_id=? AND status=? AND revision=?", (status, revision, operation_id, session_id, expected_status, previous["revision"]))
                if changed.rowcount != 1:
                    raise PersistenceConflict("Operation state update conflict.")
            if receipt is None and isinstance(operation, dict) and operation.get("receipt") is not None:
                receipt = operation["receipt"]
            if receipt is not None and status not in _TERMINAL_OPERATIONS:
                raise PersistenceConflict("Execution receipts may be linked only to terminal states.")
            if expected_status == "executing" and status in _TERMINAL_OPERATIONS and not isinstance(receipt, dict):
                raise PersistenceError("Execution terminal states must include a persisted receipt.")
            if receipt is not None:
                if not isinstance(receipt, dict):
                    raise PersistenceError("Execution receipts must be objects.")
                receipt_status = receipt.get("status")
                if receipt_status != status and not (status == "failed" and receipt_status == "unavailable"):
                    raise PersistenceConflict("The execution receipt does not match the operation terminal state.")
            event = self._write_event(session_id, event_type, {"status": status, "action": data["action"]}, operation_id=operation_id, revision=revision)
            self._write_checkpoint(session, event, checkpoint)
            if receipt is not None:
                if not isinstance(receipt, dict):
                    raise PersistenceError("Execution receipts must be objects.")
                projected = _payload(receipt)
                self._execute("INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)", (str(uuid4()), session_id, operation_id, event["event_id"], time(), _encoded(projected)))
            if completion_evidence is not None:
                if expected_status != "executing" or receipt is None:
                    raise PersistenceError("Completion evidence must be bound to an execution receipt.")
                from app.models.redaction import redact_serialized_text
                encoded = _encoded(completion_evidence)
                if len(encoded.encode("utf-8")) > 1024 * 1024:
                    raise PersistenceError("Completion evidence exceeds the budget.")
                # Redaction may make historical source unverifiable; restoration then fails closed.
                evidence = json.loads(redact_serialized_text(encoded))
                session_data = json.loads(session["data"])
                session_data.setdefault("completion_evidence", []).append(evidence)
                if len(_encoded(session_data).encode("utf-8")) > 4 * 1024 * 1024:
                    raise PersistenceError("Session completion evidence exceeds the budget.")
                self._execute("UPDATE sessions SET data=? WHERE session_id=?", (_encoded(session_data), session_id))
            result = {**data, "session_id": session_id, "status": status, "revision": revision}
        return result

    def update_session(self, session_id, *, status, payload=None, checkpoint=None, event_type="session_updated"):
        if not isinstance(status, str) or status not in _STATUSES:
            raise PersistenceError("Unsupported session state.")
        with self._transaction():
            session = self._session(session_id)
            if session["status"] != "running":
                raise PersistenceConflict("The audit session has ended.")
            event = self._write_event(session_id, event_type, {"status": status, "payload": payload})
            if checkpoint is not None:
                self._write_checkpoint(session, event, checkpoint)
            self._execute("UPDATE sessions SET status=?, revision=revision+1, updated_at=? WHERE session_id=? AND revision=?", (status, time(), session_id, session["revision"]))
            result = self._decode(self._session(session_id))
        return result

    def read_session(self, session_id):
        with self._transaction(write=False):
            result = {"session": self._decode(self._session(session_id))}
            for table, ordering in (("events", "sequence"), ("operations", "operation_id")):
                result[table] = [self._decode(row) for row in self._execute(f"SELECT * FROM {table} WHERE session_id=? ORDER BY {ordering}", (session_id,))]
            for table in ("checkpoints", "receipts"):
                query = f"SELECT record.* FROM {table} AS record JOIN events ON record.event_id=events.event_id AND record.session_id=events.session_id WHERE record.session_id=? ORDER BY events.sequence"
                result[table] = [self._decode(row) for row in self._execute(query, (session_id,))]
        return result

    def list_sessions(self):
        """Return compact session metadata for the store's bound workspace."""
        with self._transaction(write=False):
            rows = self._execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC, session_id"
            ).fetchall()
            return [{key: row[key] for key in ("session_id", "run_id", "workspace", "policy_version", "status", "revision", "created_at", "updated_at")} for row in rows if row["workspace"] == str(self.workspace)]

    @staticmethod
    def _read_limit(value, maximum):
        if type(value) is not int or not 1 <= value <= maximum:
            raise PersistenceError("Invalid history read budget.")
        return value

    def _session_metadata(self, session_id):
        columns = "session_id,run_id,workspace,policy_version,status,revision,created_at,updated_at"
        row = self._execute(f"SELECT {columns} FROM sessions WHERE session_id=?", (_identifier(session_id),)).fetchone()
        if row is None or row["workspace"] != str(self.workspace):
            raise PersistenceConflict("The audit session does not exist or belongs to another workspace.")
        return dict(row)

    def list_sessions_page(self, *, limit=50, before=None, policy_version=None):
        """Read bounded session metadata without loading conversation bodies."""
        limit = self._read_limit(limit, 200)
        with self._transaction(write=False):
            query = "SELECT sessions.session_id,run_id,workspace,policy_version,status,revision,created_at,sessions.updated_at,task_metadata.data AS web_data FROM sessions LEFT JOIN task_metadata USING(session_id) WHERE workspace=?"
            parameters: list[object] = [str(self.workspace)]
            if policy_version is not None:
                query += ' AND policy_version=?'
                parameters.append(_policy(policy_version))
            if before is not None:
                try:
                    stamp, session_id = json.loads(before)
                    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0:
                        raise ValueError()
                    _identifier(session_id)
                    anchor = self._session_metadata(session_id)
                    if anchor['updated_at'] != stamp:
                        raise ValueError()
                except (ValueError, TypeError, OverflowError, PersistenceError) as error:
                    raise PersistenceError('The history cursor is invalid or expired.') from error
                query += ' AND (sessions.updated_at<? OR (sessions.updated_at=? AND sessions.session_id>?))'
                parameters.extend((stamp, stamp, session_id))
            query += ' ORDER BY sessions.updated_at DESC,sessions.session_id LIMIT ?'
            rows = self._execute(query, (*parameters, limit + 1)).fetchall()
        items = []
        for row in rows[:limit]:
            item = dict(row)
            web_data = item.pop('web_data')
            if web_data:
                item['web_metadata'] = json.loads(web_data)
            items.append(item)
        cursor = _encoded([items[-1]['updated_at'], items[-1]['session_id']]) if len(rows) > limit else None
        return {'items': items, 'next_cursor': cursor, 'sessions': items, 'truncated': len(rows) > limit}

    def task_state(self, session_id):
        with self._transaction(write=False):
            session = self._session_metadata(session_id)
            row = self._execute('SELECT data FROM task_metadata WHERE session_id=?', (session_id,)).fetchone()
            session['web_metadata'] = json.loads(row["data"]) if row else {}
            return session

    def interrupted_web_tasks(self):
        with self._transaction(write=False):
            return [row["session_id"] for row in self._execute(f"SELECT session_id FROM task_metadata JOIN sessions USING(session_id) WHERE workspace=? AND {self._json_text('task_metadata.data', 'web_status')} IN ('running','pausing','paused','awaiting_approval','cancelling')", (str(self.workspace),))]

    def conversation_state(self, session_id):
        with self._transaction(write=False):
            return self._decode(self._session(session_id))

    def event_run_id(self, session_id, sequence):
        with self._transaction(write=False):
            session = self._session_metadata(session_id)
            row = self._execute(f"SELECT {self._json_text('data', 'web_run_id')} AS run_id FROM events WHERE session_id=? AND sequence<=? AND {self._json_text('data', 'web_run_id')} IS NOT NULL ORDER BY sequence DESC LIMIT 1", (session_id, sequence)).fetchone()
            return row['run_id'] if row else session['run_id']

    def read_events_page(self, session_id, *, after=-1, limit=50):
        limit = self._read_limit(limit, 200)
        if type(after) is not int or not -1 <= after < 2**63:
            raise PersistenceError('Invalid event cursor.')
        with self._transaction(write=False):
            self._session_metadata(session_id)
            rows = self._execute('SELECT * FROM events WHERE session_id=? AND sequence>? ORDER BY sequence LIMIT ?', (session_id, after, limit + 1)).fetchall()
        items = [self._decode(row) for row in rows[:limit]]
        return {'items': items, 'next_cursor': items[-1]['sequence'] if len(rows) > limit else None}

    @staticmethod
    def _request_key(request_id_sha256, scope):
        if _hash(request_id_sha256) is None or not isinstance(scope, str) or not (scope == 'create' or scope.startswith('continue:') and _IDENTIFIER.fullmatch(scope[9:])):
            raise PersistenceError('Invalid request ID or scope.')

    def find_request(self, request_id_sha256, scope):
        self._request_key(request_id_sha256, scope)
        with self._transaction(write=False):
            row = self._execute('SELECT session_id,payload_sha256 FROM requests WHERE workspace=? AND scope=? AND request_id_sha256=?', (str(self.workspace), scope, request_id_sha256)).fetchone()
            return dict(row) if row else None

    def register_request(self, request_id_sha256, payload_sha256, scope, session_id):
        self._request_key(request_id_sha256, scope)
        if _hash(payload_sha256) is None:
            raise PersistenceError('Invalid request content digest.')
        with self._transaction():
            self._session_metadata(session_id)
            self._execute('INSERT INTO requests VALUES (?,?,?,?,?)', (str(self.workspace), scope, request_id_sha256, payload_sha256, session_id))

    def _record_page(self, table, session_id, limit, *, event_type=None):
        # A checkpoint manifest can itself be large. Skip its JSON body in SQL
        # before crossing into Python; callers still receive record identity.
        columns = ",".join(f"record.{key}" for key in sorted(_COLUMNS[table] - {"data"}))
        size = self._byte_length("record.data")
        columns += f",CASE WHEN {size}<=16384 THEN record.data ELSE '{{}}' END AS data,{size}>16384 AS data_truncated"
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
        rows = self._execute(query, (*parameters, limit + 1)).fetchall()
        records = [self._decode(row) for row in reversed(rows[:limit])]
        for record in records:
            record["data_truncated"] = bool(record["data_truncated"])
        return records, len(rows) > limit or any(record["data_truncated"] for record in records)

    def read_events(self, session_id, *, limit=100, event_type=None):
        """Read at most limit latest projected events, in sequence order."""
        limit = self._read_limit(limit, 1000)
        if event_type is not None and event_type not in _EVENT_TYPES:
            raise PersistenceError("Invalid historical event type.")
        with self._transaction(write=False):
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
        with self._transaction(write=False):
            result = {"session": self._session_metadata(session_id), "truncation": {}}
            for table in ("events", "operations", "checkpoints", "receipts"):
                result[table], truncated = self._record_page(table, session_id, max_events if table == "events" else max_records)
                result["truncation"][table] = truncated
        result["truncated"] = any(result["truncation"].values())
        return result

    def claim_recovery_attempt(self, session_id):
        """Consume a retry identity durably; a crash never renews its allowance."""
        with self._transaction():
            session = self._session(session_id)
            data = json.loads(session["data"])
            from app.agent.recovery_attempt import RecoveryAttempt
            attempt = RecoveryAttempt.restore(data.get("recovery_attempt"))
            if attempt.attempt_id != session_id or data.get("recovery_claimed"):
                raise PersistenceConflict("The recovery attempt has started or its identity does not match.")
            data["recovery_claimed"] = True
            changed = self._execute("UPDATE sessions SET revision=revision+1, data=? WHERE session_id=? AND revision=?",
                                    (_encoded(data), session_id, session["revision"]))
            if changed.rowcount != 1:
                raise PersistenceConflict("Recovery attempt authorization conflict.")
            return self._decode(self._session(session_id))

    def save_conversation(self, session_id, *, messages, turns, checkpoint, expected_revision=None, status="running", plan=None, task_batch=None, recovery_attempt=None):
        """Atomically save a redacted chat history and its checkpoint.

        Chat data uses a separate validator from hash-only audit payloads.
        """
        session_id = _identifier(session_id)
        if type(turns) is not int or not 0 <= turns <= 2**63 - 1:
            raise PersistenceError("Invalid chat session data.")
        if not isinstance(status, str) or status not in _STATUSES:
            raise PersistenceError("Unsupported chat session state.")
        from app.agent.conversation import CHAT_POLICY_VERSION, safe_messages
        with self._transaction():
            session = self._session(session_id)
            if session["policy_version"] != CHAT_POLICY_VERSION or self._execute("SELECT 1 FROM operations WHERE session_id=?", (session_id,)).fetchone() is not None:
                raise PersistenceConflict("Only read-only chat sessions may save chat history.")
            if expected_revision is not None and session["revision"] != expected_revision:
                raise PersistenceConflict("The chat session was updated by another process.")
            messages = safe_messages(messages)
            data = json.loads(session["data"])
            if recovery_attempt is not None:
                from app.agent.recovery_attempt import RecoveryAttempt
                attempt = RecoveryAttempt.restore(recovery_attempt)
                if attempt.attempt_id != session_id or attempt.source_session_id == session_id:
                    raise PersistenceError("Invalid recovery attempt session identity.")
                previous = data.get("recovery_attempt")
                if previous is not None and previous != attempt.export():
                    raise PersistenceConflict("Recovery source binding cannot be changed.")
                data["recovery_attempt"] = attempt.export()
            if plan is not None:
                from app.agent.plan import PlanState
                # Validate without converting a live executing phase into approval.
                checked_plan = PlanState(redact_value(plan)).export()
                checked_plan["phase"] = plan["phase"]
                data["plan"] = checked_plan
            if task_batch is not None:
                from app.agent.scheduler import TaskScheduler
                data["task_batch"] = TaskScheduler.restore_state(redact_value(task_batch), interrupted=False)
            from app.agent.context import summarize
            data["conversation"] = {"messages": messages, "turns": turns, "summary": summarize(messages[1:])}
            event = self._write_event(session_id, "session_updated", {"status": status, "turns": turns})
            self._write_checkpoint(session, event, checkpoint)
            changed = self._execute(
                "UPDATE sessions SET status=?, revision=revision+1, updated_at=?, data=? WHERE session_id=? AND revision=?",
                (status, time(), _encoded(data), session_id, session["revision"]),
            )
            if changed.rowcount != 1:
                raise PersistenceConflict("Chat session update conflict.")
            return self._decode(self._session(session_id))

    def recover_operation(self, session_id, operation_id, *, status, checkpoint, receipt=None, expected_status="executing", event_type="operation_recovered"):
        """Persist a conservative recovery decision without execution authority."""
        session_id = _identifier(session_id)
        operation_id = _identifier(operation_id)
        if status not in _TERMINAL_OPERATIONS or status not in {"cancelled", "unknown"}:
            raise PersistenceError("Invalid recovery terminal state.")
        allowed_recovery = {"proposed": "cancelled", "approved": "cancelled", "executing": "unknown"}
        if expected_status not in allowed_recovery or allowed_recovery[expected_status] != status:
            raise PersistenceError("Invalid pre-recovery state.")
        with self._transaction():
            session = self._session(session_id)
            row = self._execute("SELECT * FROM operations WHERE operation_id=? AND session_id=?", (operation_id, session_id)).fetchone()
            if row is None:
                raise PersistenceConflict("Audit operation not found.")
            if row["status"] != expected_status:
                raise PersistenceConflict("Operation state changed; the recovery decision is no longer valid.")
            if not isinstance(receipt, dict) or receipt.get("status") != status:
                raise PersistenceError("Invalid recovery receipt.")
            revision = row["revision"] + 1
            changed = self._execute(
                "UPDATE operations SET status=?, revision=? WHERE operation_id=? AND session_id=? AND status=? AND revision=?",
                (status, revision, operation_id, session_id, expected_status, row["revision"]),
            )
            if changed.rowcount != 1:
                raise PersistenceConflict("Recovery state update conflict.")
            event = self._write_event(session_id, event_type, {"status": status, "action": row["action"]}, operation_id=operation_id, revision=revision)
            self._write_checkpoint(session, event, checkpoint)
            self._execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                (str(uuid4()), session_id, operation_id, event["event_id"], time(), _encoded(_payload(receipt))),
            )
            data = json.loads(row["data"])
            return {**data, "session_id": session_id, "status": status, "revision": revision}
