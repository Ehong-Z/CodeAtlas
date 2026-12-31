from __future__ import annotations

import copy
import hashlib
import json

from app.execution.snapshot import SnapshotError, capture_snapshot
from app.agent.checkpoint import build_checkpoint
from app.agent.persistence import PersistenceError
from app.agent.session import SessionRecord
from app.agent.recovery import RecoveryManager
from app.models.messages import ProtocolError, checked_messages, checked_provider_state
from app.models.redaction import redact_serialized_text


CHAT_POLICY_VERSION = "phase6a-v1"
_MAX_MESSAGES = 8192
_MAX_HISTORY_BYTES = 8 * 1024 * 1024


class ConversationError(PersistenceError):
    def __init__(self, code, message, *, operation_session_id=None):
        super().__init__(message)
        self.code = code
        self.operation_session_id = operation_session_id


def _safe_text(value):
    text = value if isinstance(value, str) else str(value)
    return redact_serialized_text(text)


def _safe_identifier(value):
    if not isinstance(value, str) or _safe_text(value) == value:
        return value
    return "redacted_" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_message(message):
    if not isinstance(message, dict):
        raise ConversationError("protocol_error", "Invalid chat history message format.")
    result = {"role": message.get("role")}
    if "content" in message:
        result["content"] = _safe_text(message["content"]) if message["content"] is not None else None
    if message.get("role") == "assistant" and message.get("tool_calls"):
        calls = []
        for call in message["tool_calls"]:
            function = call.get("function", {}) if isinstance(call, dict) else {}
            calls.append({
                "id": _safe_identifier(call.get("id")),
                "type": "function",
                "function": {"name": _safe_identifier(function.get("name")), "arguments": _safe_text(function.get("arguments", ""))},
            })
        result["tool_calls"] = calls
    if message.get("role") == "assistant" and "provider_state" in message:
        try:
            state = checked_provider_state(message["provider_state"])
            result["provider_state"] = checked_provider_state(json.loads(_safe_text(json.dumps(state, ensure_ascii=False, allow_nan=False))))
        except (ProtocolError, ValueError, TypeError):
            raise ConversationError("protocol_error", "Chat provider state cannot be restored.") from None
    if message.get("role") == "tool":
        result = {"role": "tool", "tool_call_id": _safe_identifier(message.get("tool_call_id")), "content": _safe_text(message.get("content", ""))}
    return result


def safe_messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ConversationError("protocol_error", "Chat history must not be empty.")
    if len(messages) > _MAX_MESSAGES:
        raise ConversationError("history_budget_exhausted", "Chat history budget exhausted.")
    sanitized = [_safe_message(message) for message in messages]
    try:
        checked_messages(sanitized)
    except ProtocolError as error:
        raise ConversationError("protocol_error", "Chat history cannot be restored.") from error
    if len(json.dumps(sanitized, ensure_ascii=False).encode("utf-8")) > _MAX_HISTORY_BYTES:
        raise ConversationError("history_budget_exhausted", "Chat history budget exhausted.")
    return sanitized


def _checkpoint(workspace, *, required=False):
    try:
        snapshot = capture_snapshot(workspace, ["."], read_only=True)
        return build_checkpoint(workspace, CHAT_POLICY_VERSION, snapshot=snapshot, selected_paths=["."])
    except (OSError, ValueError, SnapshotError) as error:
        if required:
            reason = error.code if isinstance(error, SnapshotError) else "snapshot_unavailable"
            raise ConversationError("snapshot_unavailable", f"Cannot create a recovery snapshot for the current workspace ({reason}). Start a new task in a smaller source workspace; the original task records are retained.") from None
        return build_checkpoint(workspace, CHAT_POLICY_VERSION, snapshot_status="unavailable", selected_paths=["."])


def _snapshot_matches(previous, current):
    return bool(
        previous
        and current
        and previous.get("snapshot_status") == "captured"
        and current.get("snapshot_status") == "captured"
        and previous.get("snapshot_sha256") == current.get("snapshot_sha256")
        and previous.get("git_head_status") == current.get("git_head_status")
        and previous.get("git_head") == current.get("git_head")
    )


def _snapshot_matches_committed_patches(previous, current, operation_records):
    """Account for receipted writes after the last chat save, including crashes."""
    if not previous or previous.get("snapshot_status") != "captured" or current.get("snapshot_status") != "captured":
        return False
    if any(previous.get(key) != current.get(key) for key in ("git_head", "git_head_status", "directories")):
        return False
    expected = {item["path"]: item for item in previous["files"]}
    applied = False
    for records in operation_records:
        operations = {item["operation_id"]: item for item in records["operations"]}
        checkpoints = {item["event_id"]: item for item in records["checkpoints"]}
        for receipt in records["receipts"]:
            if receipt["created_at"] < previous["created_at"]:
                continue
            operation = operations[receipt["operation_id"]]
            if operation["action"] != "apply_patch" or operation["status"] != "succeeded" or receipt.get("status") != "succeeded":
                continue
            checkpoint = checkpoints.get(receipt["event_id"])
            if not checkpoint or checkpoint.get("snapshot_status") != "captured" or not checkpoint.get("files"):
                return False
            if operation["workspace"] != current["workspace"] or checkpoint["workspace"] != current["workspace"]:
                return False
            for item in checkpoint["files"]:
                if item["path"] not in expected:
                    return False
                expected[item["path"]] = item
            applied = True
    return applied and expected == {item["path"]: item for item in current["files"]}


class ChatConversation:
    def __init__(self, *, store, workspace, session_id=None):
        from app.agent.plan import PlanState
        self.plan = PlanState()
        self.task_batch = None
        self.recovery_attempt = None
        if store is None:
            self.store = None
            self.workspace = str(workspace)
            self.session_id = None
            self.messages = [{"role": "system", "content": "You are a controlled local coding agent. Use only read-only tools in the current registry; file changes and command execution are forbidden."}]
            self.turns = 0
            self.revision = None
            return
        self.store = store
        self.workspace = str(workspace)
        if session_id is None:
            session = SessionRecord(workspace=self.workspace, task="terminal chat", store=store, policy_version=CHAT_POLICY_VERSION)
            self.session_id = session.session_id
            self.messages = [{"role": "system", "content": "You are a controlled local coding agent. Use only read-only tools in the current registry; file changes and command execution are forbidden."}]
            self.turns = 0
            self.revision = 0
            self.store.append_event(self.session_id, "checkpoint_created", payload={"status": "running"}, checkpoint=_checkpoint(self.workspace))
            self.save(messages=self.messages, turns=0)
            return
        try:
            records = store.read_session(session_id)
        except PersistenceError as error:
            raise ConversationError("session_not_found", str(error)) from error
        session = records["session"]
        conversation = session.get("conversation")
        if session.get("policy_version") != CHAT_POLICY_VERSION or not isinstance(conversation, dict) or records["operations"]:
            raise ConversationError("not_chat_session", "The persisted session is not a terminal chat session.")
        operation_records = []
        for event in records["events"]:
            linked_task = event.get("task_operation")
            if linked_task is None:
                continue
            if not isinstance(linked_task, dict) or set(linked_task) != {"workspace", "session_id"}:
                raise ConversationError("operation_outcome_unknown", "Invalid subtask operation link record.")
            child_store = self.task_operation_store(linked_task["workspace"], existing=True)
            try:
                result = RecoveryManager(child_store).resume(linked_task["session_id"])
                if result.get("requires_reconciliation") or result["status"] == "unknown":
                    raise ConversationError("operation_outcome_unknown",
                                            f"Subtask operation outcome unknown; workspace: {child_store.workspace}; state directory: {child_store.state_directory}; operation session: {linked_task['session_id']}. Reconcile first without replaying the operation.",
                                            operation_session_id=linked_task["session_id"])
            finally:
                child_store.close()
        for operation_session_id in self.linked_operation_sessions(records):
            result = RecoveryManager(store).resume(operation_session_id)
            if result.get("requires_reconciliation") or result["status"] == "unknown":
                raise ConversationError("operation_outcome_unknown", "The linked operation outcome is unknown; inspect and reconcile the operation session first.",
                                        operation_session_id=operation_session_id)
            operation_records.append(store.read_session(operation_session_id))
        previous = records["checkpoints"][-1] if records["checkpoints"] else None
        current = _checkpoint(self.workspace, required=True)
        if not _snapshot_matches(previous, current) and not _snapshot_matches_committed_patches(previous, current, operation_records):
            if not previous or previous.get("snapshot_status") != "captured":
                raise ConversationError("snapshot_unavailable", "The historical task has no verifiable baseline snapshot and cannot be safely resumed. Start a new task; the original records are retained.")
            raise ConversationError("workspace_changed", "Workspace snapshot verification failed before recovery.")
        self.session_id = session_id
        self.messages = safe_messages(conversation.get("messages"))
        self.turns = conversation.get("turns", 0)
        if type(self.turns) is not int or self.turns < 0:
            raise ConversationError("protocol_error", "Invalid persisted chat turn count.")
        self.revision = session["revision"]
        try:
            self.plan = PlanState(session.get("plan"))
            if session.get("recovery_attempt") is not None:
                from app.agent.recovery_attempt import RecoveryAttempt
                attempt = RecoveryAttempt.restore(session["recovery_attempt"])
                if attempt.attempt_id != session_id or attempt.source_session_id == session_id:
                    raise ValueError("Invalid recovery source session identity.")
                self.recovery_attempt = attempt.export()
            if session.get("task_batch") is not None:
                from app.agent.scheduler import TaskScheduler
                self.task_batch = TaskScheduler.restore_state(session["task_batch"])
                if any(record["status"] in {"pending", "interrupted"} for record in self.task_batch["tasks"].values()):
                    self.plan.phase = "awaiting_approval"
        except ValueError as error:
            raise ConversationError("invalid_plan", str(error)) from error

    @staticmethod
    def linked_operation_sessions(records):
        return list(dict.fromkeys(event["operation_session_id"] for event in records["events"] if "operation_session_id" in event))

    def link_operation_session(self, operation_session_id):
        if self.store is not None:
            related = self.store.read_session(operation_session_id)
            if related["session"]["policy_version"] == CHAT_POLICY_VERSION:
                raise ConversationError("not_operation_session", "A chat session cannot be linked as an operation session.")
            self.store.append_event(self.session_id, "operation_changed", payload={"operation_session_id": operation_session_id})

    def task_operation_store(self, workspace, *, existing=False):
        from app.agent.persistence import SQLiteStore
        from app.policy.paths import resolve_workspace_root
        root = resolve_workspace_root(workspace)
        target = self.task_operation_directory(root)
        if existing and not (target / "state.sqlite3").is_file():
            raise ConversationError("operation_outcome_unknown", f"Subtask operation database missing; workspace: {root}; state directory: {target}. Retain original records and reconcile.")
        return SQLiteStore(target, workspace=root, state_max_bytes=getattr(self.store, "state_max_bytes", None))

    def task_operation_directory(self, workspace):
        from app.policy.paths import resolve_workspace_root
        root = resolve_workspace_root(workspace)
        directory = getattr(self.store, "state_directory", None)
        if directory is None:
            raise ConversationError("persistence_error", "Subtask persistence requires a SQLite state directory.")
        identifier = hashlib.sha256(str(root).encode("utf-8")).hexdigest()
        return directory / "task-operations" / identifier

    def link_task_operation_session(self, child_store, operation_session_id):
        related = child_store.read_session(operation_session_id)
        if related["session"]["policy_version"] == CHAT_POLICY_VERSION:
            raise ConversationError("not_operation_session", "Subtask links must refer to operation sessions.")
        self.append_event({"type": "task_operation_linked", "task_operation": {
            "workspace": str(child_store.workspace), "session_id": operation_session_id}})

    def restore_execution_evidence(self, gate):
        if self.store is not None:
            records = self.store.read_session(self.session_id)
            gate.restore_evidence(self.store.read_session(identifier) for identifier in self.linked_operation_sessions(records))

    def append_event(self, event):
        if self.store is not None:
            event_type = event.get("type", "custom") if isinstance(event, dict) else "custom"
            self.store.append_event(self.session_id, event_type, payload=event)

    def append_user(self, prompt):
        self.messages.append({"role": "user", "content": prompt})
        self.messages = safe_messages(self.messages)

    def save_task_batch(self, state):
        from app.agent.scheduler import TaskScheduler
        checked = TaskScheduler.restore_state(state, interrupted=False)
        previous = self.task_batch
        self.task_batch = checked
        try:
            self.save(messages=self.messages, turns=self.turns)
        except BaseException:
            self.task_batch = previous
            raise

    def save(self, *, messages, turns, status="running"):
        self.messages = safe_messages(messages)
        self.turns = turns
        if self.store is not None:
            result = self.store.save_conversation(
                self.session_id,
                messages=copy.deepcopy(self.messages),
                turns=turns,
                checkpoint=_checkpoint(self.workspace),
                expected_revision=self.revision,
                status=status,
                plan=self.plan.export(),
                **({"recovery_attempt": self.recovery_attempt} if self.recovery_attempt is not None else {}),
                **({"task_batch": self.task_batch} if self.task_batch is not None else {}),
            )
            self.revision = result["revision"]


__all__ = ["CHAT_POLICY_VERSION", "ChatConversation", "ConversationError", "safe_messages"]
