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
        raise ConversationError("protocol_error", "聊天历史消息格式无效。")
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
            raise ConversationError("protocol_error", "聊天供应商状态无法恢复。") from None
    if message.get("role") == "tool":
        result = {"role": "tool", "tool_call_id": _safe_identifier(message.get("tool_call_id")), "content": _safe_text(message.get("content", ""))}
    return result


def safe_messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ConversationError("protocol_error", "聊天历史不能为空。")
    if len(messages) > _MAX_MESSAGES:
        raise ConversationError("history_budget_exhausted", "聊天历史预算已耗尽。")
    sanitized = [_safe_message(message) for message in messages]
    try:
        checked_messages(sanitized)
    except ProtocolError as error:
        raise ConversationError("protocol_error", "聊天历史无法恢复。") from error
    if len(json.dumps(sanitized, ensure_ascii=False).encode("utf-8")) > _MAX_HISTORY_BYTES:
        raise ConversationError("history_budget_exhausted", "聊天历史预算已耗尽。")
    return sanitized


def _checkpoint(workspace, *, required=False):
    try:
        snapshot = capture_snapshot(workspace, ["."], read_only=True)
        return build_checkpoint(workspace, CHAT_POLICY_VERSION, snapshot=snapshot, selected_paths=["."])
    except (OSError, ValueError, SnapshotError) as error:
        if required:
            reason = error.code if isinstance(error, SnapshotError) else "snapshot_unavailable"
            raise ConversationError("snapshot_unavailable", f"当前工作区无法生成恢复快照（{reason}）。请使用较小的源码工作区新建任务；原任务记录仍保留。") from None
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


class ChatConversation:
    def __init__(self, *, store, workspace, session_id=None):
        if store is None:
            self.store = None
            self.workspace = str(workspace)
            self.session_id = None
            self.messages = [{"role": "system", "content": "你是受控的本地编码 Agent。只允许调用当前注册表中的只读工具；禁止修改文件或执行命令。"}]
            self.turns = 0
            self.revision = None
            return
        self.store = store
        self.workspace = str(workspace)
        if session_id is None:
            session = SessionRecord(workspace=self.workspace, task="terminal chat", store=store, policy_version=CHAT_POLICY_VERSION)
            self.session_id = session.session_id
            self.messages = [{"role": "system", "content": "你是受控的本地编码 Agent。只允许调用当前注册表中的只读工具；禁止修改文件或执行命令。"}]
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
            raise ConversationError("not_chat_session", "持久化会话不是终端聊天会话。")
        for operation_session_id in self.linked_operation_sessions(records):
            result = RecoveryManager(store).resume(operation_session_id)
            if result.get("requires_reconciliation") or result["status"] == "unknown":
                raise ConversationError("operation_outcome_unknown", "关联操作结果未知，必须先检查和核对操作会话。",
                                        operation_session_id=operation_session_id)
        previous = records["checkpoints"][-1] if records["checkpoints"] else None
        current = _checkpoint(self.workspace, required=True)
        if not _snapshot_matches(previous, current):
            if not previous or previous.get("snapshot_status") != "captured":
                raise ConversationError("snapshot_unavailable", "历史任务没有可核对的基准快照，无法安全恢复。请新建任务；原任务记录仍保留。")
            raise ConversationError("workspace_changed", "恢复前工作区快照未通过核对。")
        self.session_id = session_id
        self.messages = safe_messages(conversation.get("messages"))
        self.turns = conversation.get("turns", 0)
        if type(self.turns) is not int or self.turns < 0:
            raise ConversationError("protocol_error", "持久化聊天轮数无效。")
        self.revision = session["revision"]

    @staticmethod
    def linked_operation_sessions(records):
        return list(dict.fromkeys(event["operation_session_id"] for event in records["events"] if "operation_session_id" in event))

    def link_operation_session(self, operation_session_id):
        if self.store is not None:
            related = self.store.read_session(operation_session_id)
            if related["session"]["policy_version"] == CHAT_POLICY_VERSION:
                raise ConversationError("not_operation_session", "不能将聊天会话关联为操作会话。")
            self.store.append_event(self.session_id, "operation_changed", payload={"operation_session_id": operation_session_id})

    def append_event(self, event):
        if self.store is not None:
            event_type = event.get("type", "custom") if isinstance(event, dict) else "custom"
            self.store.append_event(self.session_id, event_type, payload=event)

    def append_user(self, prompt):
        self.messages.append({"role": "user", "content": prompt})
        self.messages = safe_messages(self.messages)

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
            )
            self.revision = result["revision"]


__all__ = ["CHAT_POLICY_VERSION", "ChatConversation", "ConversationError", "safe_messages"]
