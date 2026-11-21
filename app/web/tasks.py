"""Persistent local tasks backed by conversations and the execution gate."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
import threading
import time
from uuid import uuid4

from app.cli.contract import build_event
from app.core.config import CodeAtlasConfig, environment_value
import os
from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.harness.persistence import PersistenceError
from app.harness.recovery import RecoveryManager
from app.harness.spec import AgentSpec
from app.policy.authorization import AuthorizationContext
from app.policy.paths import resolve_workspace_root
from app.runtime.chat import ChatRunner
from app.runtime.conversation import CHAT_POLICY_VERSION, ChatConversation, ConversationError
from app.runtime.model import OpenAICompatibleModel
from app.runtime.model_factory import model_adapter_type
from app.runtime.redaction import redact_value, redaction_secrets
from app.tools.chat import ChatToolRegistry
from app.tools.registry import ReadOnlyToolRegistry
from app.web.model_settings import ModelSettingsError, model_settings_snapshot, prepare_model_settings
from app.web.model_discovery import discover_models


class WebTaskError(ValueError):
    def __init__(self, code, message, *, status_code=400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class _LocalModel:
    def __init__(self, tool_name, arguments):
        self.tool_name = tool_name
        self.arguments = arguments
        self.called = False

    def stream(self, messages, tools=None):
        if not self.called:
            self.called = True
            yield {"type": "delta", "text": "正在通过受控工具检查工作区。"}
            yield {"type": "tool_call_delta", "index": 0, "id": str(uuid4()), "function": {"name": self.tool_name, "arguments": json.dumps(self.arguments, ensure_ascii=False)}}
            yield {"type": "done", "finish_reason": "tool_calls"}
        else:
            for text in ("工具调用已结束。", "结果与完成报告请分别查看；只读检查不证明修改已经完成。"):
                yield {"type": "delta", "text": text}
            yield {"type": "done", "finish_reason": "stop"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


class TaskManager:
    def __init__(self, workspace, *, store, config=None, backend=None, model_factory=None, approval_timeout_seconds=300):
        self.workspace = str(resolve_workspace_root(workspace))
        if store is None or str(store.workspace) != self.workspace:
            raise ValueError("Web任务需要绑定同一工作区的持久化存储。")
        if type(approval_timeout_seconds) not in (int, float) or not math.isfinite(approval_timeout_seconds) or not 0 < approval_timeout_seconds <= 300:
            raise ValueError("审批等待时间必须在0至300秒之间。")
        self.store = store
        self.config = config or CodeAtlasConfig()
        self._model_api_key = None
        self._discovering_models = False
        self.backend = backend if backend is not None else UnavailableBackend()
        self.model_factory = model_factory
        self.approval_timeout_seconds = approval_timeout_seconds
        self._condition = threading.Condition(threading.RLock())
        self._runs = {}
        self._live_events = {}
        self._reports = {}
        self._active = None
        self._closed = False
        for session in store.list_sessions():
            if session["policy_version"] != CHAT_POLICY_VERSION:
                continue
            records = store.read_session(session["session_id"])
            if not any("web_mode" in event for event in records["events"]):
                continue
            summary = self._summary(records)
            if summary["status"] in {"running", "awaiting_approval", "cancelling"}:
                unknown = False
                for linked in ChatConversation.linked_operation_sessions(records):
                    recovery = RecoveryManager(store).resume(linked)
                    unknown = unknown or recovery.get("requires_reconciliation", False)
                status = "unknown" if unknown else "interrupted"
                conversation = records["session"]["conversation"]
                store.save_conversation(session["session_id"], messages=conversation["messages"], turns=conversation["turns"], checkpoint=records["checkpoints"][-1], expected_revision=records["session"]["revision"], status=status)
                self._record(session["session_id"], {"type": "task_interrupted", "web_status": status, "web_approval_status": "expired" if summary["approval_status"] == "pending" else summary["approval_status"], "web_report_status": "blocked", "web_error_code": "operation_outcome_unknown" if unknown else "server_restarted"})

    def bootstrap(self):
        readonly = ReadOnlyToolRegistry(self.workspace).schemas()
        return {"workspace": self.workspace, "model_configured": self.get_model_settings()["model_configured"], "modes": ["demo", "model", "tool"], "tools": [*readonly, {"name": "propose_patch", "description": "提议补丁并逐项审批"}, {"name": "run_tests", "description": "提议隔离测试并逐项审批"}], "active_task_id": self._active, "approval_timeout_seconds": self.approval_timeout_seconds}

    def get_model_settings(self):
        with self._condition:
            return model_settings_snapshot(self.config, self._model_api_key)

    def update_model_settings(self, payload):
        with self._condition:
            self._available()
            config, api_key = prepare_model_settings(self.config, self._model_api_key, payload)
            self.config, self._model_api_key = config, api_key
            return self.get_model_settings()

    def list_models(self, payload):
        with self._condition:
            self._available()
            if self._discovering_models:
                raise WebTaskError("model_list_busy", "正在读取模型，请稍候。", status_code=409)
            if not isinstance(payload, dict) or set(payload) - {"model_endpoint", "model_protocol", "api_key", "clear_api_key"}:
                raise ModelSettingsError()
            config, key = prepare_model_settings(self.config, self._model_api_key, {**payload, "model_endpoint": payload.get("model_endpoint", self.config.model_endpoint)}, validate_options=False)
            if not config.model_endpoint:
                raise ModelSettingsError()
            if key is None:
                key = environment_value(os.environ, "CODEATLAS_MODEL_API_KEY", "")
            self._discovering_models = True
        try:
            with redaction_secrets(key):
                return discover_models(config, key)
        finally:
            with self._condition:
                self._discovering_models = False

    def _records(self, task_id):
        try:
            records = self.store.read_session(task_id)
        except PersistenceError as error:
            raise WebTaskError("task_not_found", "任务不存在。", status_code=404) from error
        if records["session"]["policy_version"] != CHAT_POLICY_VERSION or "conversation" not in records["session"]:
            raise WebTaskError("task_not_found", "任务不是聊天会话。", status_code=404)
        return records

    def _summary(self, records):
        session = records["session"]
        metadata = {}
        for event in records["events"]:
            metadata.update({key: value for key, value in event.items() if key.startswith("web_")})
            if event.get("web_event_type") == "task_started":
                metadata.pop("web_error_code", None)
        messages = session.get("conversation", {}).get("messages", [])
        title = next((message.get("content", "") for message in messages if message.get("role") == "user"), "聊天会话")
        summary = {"task_id": session["session_id"], "session_id": session["session_id"], "title": title[:120], "mode": metadata.get("web_mode", "model"), "status": metadata.get("web_status", session["status"]), "report_status": metadata.get("web_report_status", "blocked"), "approval_status": metadata.get("web_approval_status", "none"), "run_id": metadata.get("web_run_id", session["run_id"]), "updated_at": records["events"][-1]["created_at"] if records["events"] else session["updated_at"], "workspace": self.workspace, "active": self._active == session["session_id"], "error_code": metadata.get("web_error_code")}
        if self._runs.get(session["session_id"], {}).get("persistence_failed"):
            summary.update(status="unknown", report_status="blocked", error_code="persistence_error")
        return summary

    def list_tasks(self):
        with self._condition:
            return [self._summary(self.store.read_session(session["session_id"])) for session in self.store.list_sessions() if session["policy_version"] == CHAT_POLICY_VERSION]

    def get_task(self, task_id):
        with self._condition:
            records = self._records(task_id)
            summary = self._summary(records)
            report = self._reports.get(task_id)
            if task_id not in self._reports and any(event.get("web_event_type") == "task_finished" for event in records["events"]):
                report = {"status": summary["report_status"], "is_complete": summary["report_status"] == "ready", "summary_only": True}
            run = self._runs.get(task_id, {})
            return {**summary, "messages": deepcopy(records["session"]["conversation"]["messages"]), "events": self.events(task_id), "pending_approval": deepcopy(run.get("pending")), "completion_report": deepcopy(report)}

    def events(self, task_id, after=-1):
        if type(after) is not int or after < -1:
            raise WebTaskError("invalid_cursor", "事件序号必须为大于等于-1的整数。")
        with self._condition:
            records = self._records(task_id)
            run_id = records["session"]["run_id"]
            result = []
            for event in records["events"]:
                run_id = event.get("web_run_id", run_id)
                if event["sequence"] <= after:
                    continue
                payload = deepcopy(self._live_events.get(event["event_id"], event))
                event_type = event.get("web_event_type", event["type"])
                payload["type"] = event_type
                payload.setdefault("status", event.get("web_status", "progress"))
                result.append(build_event(payload, command="chat", invocation_id=run_id, session_id=task_id, sequence=event["sequence"], event_type=event_type, event_id=event["event_id"], timestamp=datetime.fromtimestamp(event["created_at"], timezone.utc).isoformat()))
            return result

    def _record(self, task_id, payload):
        with self._condition, redaction_secrets(self._model_api_key):
            payload = redact_value(payload)
            payload = {**payload, "web_event_type": payload.get("type")}
            event = self.store.append_event(task_id, payload.get("type", "custom"), payload=payload)
            self._live_events[event["event_id"]] = payload
            if len(self._live_events) > 4096:
                self._live_events.pop(next(iter(self._live_events)))
            self._condition.notify_all()
            return event

    def _validate(self, payload, *, continuing=False, default_mode="demo"):
        allowed = {"request_id", "prompt", "mode"} if continuing else {"request_id", "prompt", "mode", "tool_name", "arguments"}
        if not isinstance(payload, dict) or set(payload) - allowed:
            raise WebTaskError("invalid_arguments", "请求字段无效。")
        request_id, prompt, mode = payload.get("request_id"), payload.get("prompt"), payload.get("mode", default_mode)
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128 or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000 or not isinstance(mode, str) or mode not in {"demo", "model", "tool"}:
            raise WebTaskError("invalid_arguments", "请求编号、消息或运行模式无效。")
        if continuing and mode == "tool":
            raise WebTaskError("invalid_arguments", "新的工具提议需要创建独立任务。")
        if mode != "tool" and ({"tool_name", "arguments"} & set(payload)):
            raise WebTaskError("invalid_arguments", "仅工具模式接受工具参数。")
        if mode == "tool":
            names = {tool["name"] for tool in self.bootstrap()["tools"]}
            if not isinstance(payload.get("tool_name"), str) or payload["tool_name"] not in names or not isinstance(payload.get("arguments", {}), dict):
                raise WebTaskError("invalid_arguments", "只能调用注册表中的工具。")
        normalized = deepcopy({**payload, "prompt": prompt.strip(), "mode": mode})
        try:
            if len(json.dumps(normalized, ensure_ascii=False, allow_nan=False)) > 48000:
                raise ValueError()
            fingerprint = _digest(payload)
        except (ValueError, TypeError, RecursionError) as error:
            raise WebTaskError("invalid_arguments", "请求不是有界JSON。") from error
        return normalized, _digest(request_id), fingerprint

    def _duplicate(self, request_hash, fingerprint, task_id=None):
        sessions = [self._records(task_id)["session"]] if task_id else self.store.list_sessions()
        for session in sessions:
            if session["policy_version"] != CHAT_POLICY_VERSION:
                continue
            records = self.store.read_session(session["session_id"])
            for event in records["events"]:
                if event.get("web_request_id_sha256") == request_hash:
                    if event.get("web_request_sha256") != fingerprint:
                        raise WebTaskError("idempotency_conflict", "请求编号已用于不同内容。", status_code=409)
                    return self._summary(records)
        return None

    def _available(self):
        if self._closed:
            raise WebTaskError("service_closed", "任务服务已关闭。", status_code=503)
        if self._active is not None:
            raise WebTaskError("workspace_busy", "当前工作区已有运行中的任务。", status_code=409)

    def create_task(self, payload):
        with self._condition, redaction_secrets(self._model_api_key):
            payload, request_hash, fingerprint = self._validate(payload)
            duplicate = self._duplicate(request_hash, fingerprint)
            if duplicate is not None:
                return duplicate
            self._available()
            self._check_model(payload["mode"])
            conversation = ChatConversation(store=self.store, workspace=self.workspace)
            return self._start(conversation, payload, request_hash, fingerprint)

    def continue_task(self, task_id, payload):
        with self._condition, redaction_secrets(self._model_api_key):
            summary = self._summary(self._records(task_id))
            default_mode = summary["mode"] if summary["mode"] != "tool" else "demo"
            payload, request_hash, fingerprint = self._validate(payload, continuing=True, default_mode=default_mode)
            duplicate = self._duplicate(request_hash, fingerprint, task_id)
            if duplicate is not None:
                return duplicate
            self._available()
            self._check_model(payload["mode"])
            try:
                conversation = ChatConversation(store=self.store, workspace=self.workspace, session_id=task_id)
            except ConversationError as error:
                raise WebTaskError(error.code, str(error), status_code=409) from error
            return self._start(conversation, payload, request_hash, fingerprint)

    def _check_model(self, mode):
        if mode == "model" and self.model_factory is None and not self.config.model_endpoint:
            raise WebTaskError("model_not_configured", "尚未配置真实模型端点。", status_code=409)

    def _start(self, conversation, payload, request_hash, fingerprint):
        task_id = conversation.session_id
        previous_messages = deepcopy(conversation.messages)
        conversation.append_user(payload["prompt"])
        conversation.save(messages=conversation.messages, turns=conversation.turns)
        run: dict[str, threading.Event | threading.Thread | str | None] = {"cancelled": threading.Event(), "pending": None, "decision": None, "approval_status": "none", "run_id": str(uuid4())}
        self._runs[task_id] = run
        self._active = task_id
        self._reports.pop(task_id, None)
        try:
            self._record(task_id, {"type": "task_started", "web_mode": payload["mode"], "web_request_id_sha256": request_hash, "web_request_sha256": fingerprint, "web_run_id": run["run_id"], "web_status": "running", "web_approval_status": "none", "web_report_status": "progress"})
        except BaseException:
            self._active = None
            raise
        thread = threading.Thread(target=self._execute, args=(conversation, previous_messages, payload, run, self._model_api_key), name=f"codeatlas-{task_id}", daemon=True)
        run["thread"] = thread
        thread.start()
        return self._summary(self._records(task_id))

    def _model(self, payload, *, api_key=None):
        if payload["mode"] == "model":
            if self.model_factory is not None:
                return self.model_factory(self.config)
            adapter = OpenAICompatibleModel if self.config.model_protocol == "openai_chat" else model_adapter_type(self.config.model_protocol)
            return adapter(self.config.model_endpoint, self.config.model_name, timeout_seconds=self.config.model_timeout_seconds, reasoning_effort=self.config.model_reasoning_effort, api_key=api_key)
        return _LocalModel(payload.get("tool_name", "list_files"), payload.get("arguments", {"path": ".", "max_entries": 30}))

    def _execute(self, conversation, previous_messages, payload, run, api_key):
        # A thread does not inherit ContextVars. Capture under the settings lock;
        # this context stays valid if close cancels a blocked provider stream.
        with redaction_secrets(api_key):
            return self._execute_turn(conversation, previous_messages, payload, run, api_key)

    def _execute_turn(self, conversation, previous_messages, payload, run, api_key):
        task_id = conversation.session_id
        gate = None
        status, error_code, report = "failed", None, None
        try:
            context = AuthorizationContext(actor="local-web-user", run_id=run["run_id"], workspace=self.workspace, capabilities=frozenset({"apply_patch", "run_tests"}))
            gate = ExecutionGate(context, self.backend, store=self.store, cancelled=run["cancelled"].is_set)
            conversation.link_operation_session(gate.approvals.session_id)
            runner = ChatRunner(model=self._model(payload, api_key=api_key), workspace=self.workspace, spec=AgentSpec(max_model_turns=self.config.max_model_turns, max_tool_calls=self.config.max_tool_calls, max_output_chars=self.config.max_output_chars), tool_registry=ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars), on_event=lambda event: self._record(task_id, event), approval_handler=lambda preview: self._wait_approval(task_id, run, preview))
            runner.restore_history(previous_messages)
            turn = runner.ask(payload["prompt"], cancelled=run["cancelled"].is_set)
            status, error_code, report = turn.status, turn.error_code, turn.completion_report
            if run["cancelled"].is_set() and status not in {"unknown", "completed"}:
                status, error_code = "cancelled", "cancelled"
            conversation.save(messages=runner.messages, turns=conversation.turns + 1, status=status)
        except PersistenceError:
            status, error_code = "unknown", "persistence_error"
            if gate is not None:
                gate.freeze()
        except Exception:
            status, error_code = "failed", "model_error"
        finally:
            if gate is not None:
                gate.close()
            with self._condition:
                if run["approval_status"] == "expired":
                    error_code = "approval_expired"
                if run["cancelled"].is_set() and status not in {"unknown", "completed"}:
                    status, error_code = "cancelled", "cancelled"
                if status == "conflict":
                    run["approval_status"] = "conflict"
                report_status = "ready" if report and report.get("is_complete") else "dropped" if status == "cancelled" else "failed" if status == "failed" else "blocked"
                self._reports[task_id] = redact_value(report) if report else None
                run["pending"] = None
                try:
                    self._record(task_id, {"type": "task_finished", "status": status, "web_status": status, "web_approval_status": run["approval_status"], "web_report_status": report_status, "web_error_code": error_code, "completion_report": report, "is_complete": bool(report and report.get("is_complete"))})
                except PersistenceError:
                    run["persistence_failed"] = True
                self._active = None
                self._condition.notify_all()

    def _wait_approval(self, task_id, run, preview):
        with self._condition:
            operation = preview["operation"]
            now = time.monotonic()
            expires = min(now + self.approval_timeout_seconds, operation["created_at"] + operation["ttl_seconds"])
            pending = {**redact_value(preview), "operation_id": operation["operation_id"], "snapshot_sha256": operation["target_snapshot"], "expires_at": time.time() + max(0, expires - now)}
            run.update(pending=pending, decision=None, approval_status="pending", expires=expires)
            self._record(task_id, {"type": "approval_preview", **pending, "web_status": "awaiting_approval", "web_approval_status": "pending", "web_report_status": "waiting"})
            while run["decision"] is None and not run["cancelled"].is_set():
                remaining = run["expires"] - time.monotonic()
                if remaining <= 0:
                    run["approval_status"] = "expired"
                    break
                self._condition.wait(timeout=remaining)
            if run["cancelled"].is_set():
                run["approval_status"] = "cancelled"
            approved = run["decision"] == "approve" and run["approval_status"] == "approved" and not run["cancelled"].is_set()
            run["pending"] = None
            return approved

    def approve(self, task_id, payload):
        with self._condition:
            self._records(task_id)
            if not isinstance(payload, dict) or set(payload) != {"operation_id", "snapshot_sha256", "decision"} or not isinstance(payload.get("decision"), str) or payload["decision"] not in {"approve", "deny"}:
                raise WebTaskError("invalid_arguments", "审批需要操作编号、快照与明确决定。")
            run = self._runs.get(task_id, {})
            pending = run.get("pending")
            if pending is None or run.get("decision") is not None or run["cancelled"].is_set():
                raise WebTaskError("approval_conflict", "审批不存在或已经处理。", status_code=409)
            if time.monotonic() >= run["expires"]:
                run["approval_status"] = "expired"
                self._condition.notify_all()
                raise WebTaskError("approval_expired", "审批已经过期。", status_code=409)
            if payload["operation_id"] != pending["operation_id"] or payload["snapshot_sha256"] != pending["snapshot_sha256"]:
                raise WebTaskError("approval_conflict", "审批操作或快照不匹配。", status_code=409)
            approval_status = "approved" if payload["decision"] == "approve" else "denied"
            self._record(task_id, {"type": "approval_decided", "web_approval_status": approval_status, "web_status": "running", "web_report_status": "progress"})
            run["decision"] = payload["decision"]
            run["approval_status"] = approval_status
            self._condition.notify_all()
            return self._summary(self._records(task_id))

    def cancel(self, task_id):
        with self._condition:
            run = self._runs.get(task_id)
            if self._active == task_id and run is not None:
                run["cancelled"].set()
                if run["pending"] is not None:
                    run["approval_status"] = "cancelled"
                self._condition.notify_all()
                self._record(task_id, {"type": "task_cancelled", "web_status": "cancelling", "web_approval_status": run["approval_status"], "web_report_status": "dropped"})
            return self._summary(self._records(task_id))

    def recover(self, task_id):
        with self._condition:
            self._available()
            self._records(task_id)
            try:
                conversation = ChatConversation(store=self.store, workspace=self.workspace, session_id=task_id)
            except ConversationError as error:
                raise WebTaskError(error.code, str(error), status_code=409) from error
            return {"status": "ok", "task_id": task_id, "session_id": task_id, "workspace_check": "unchanged", "turns": conversation.turns, "replayed": False}

    def reconcile(self, task_id, payload):
        with self._condition:
            self._available()
            records = self._records(task_id)
            if not isinstance(payload, dict) or set(payload) != {"session_id", "operation_id"} or payload.get("session_id") not in ChatConversation.linked_operation_sessions(records):
                raise WebTaskError("invalid_arguments", "只能核对当前任务关联的操作会话。")
            try:
                return RecoveryManager(self.store).reconcile(payload["session_id"], payload["operation_id"])
            except PersistenceError as error:
                raise WebTaskError("operation_not_found", "关联操作不存在。", status_code=404) from error

    def list_sessions(self):
        return self.store.list_sessions()

    def inspect_session(self, session_id):
        try:
            result = RecoveryManager(self.store).inspect(session_id)
            if "conversation" in result["session"]:
                result["operation_sessions"] = [RecoveryManager(self.store).inspect(linked) for linked in ChatConversation.linked_operation_sessions(result)]
            return result
        except PersistenceError as error:
            raise WebTaskError("session_not_found", "会话不存在。", status_code=404) from error

    def close(self):
        with self._condition:
            self._closed = True
            if self._active is not None:
                try:
                    self.cancel(self._active)
                except (PersistenceError, WebTaskError):
                    self._runs[self._active]["persistence_failed"] = True
            threads = [run["thread"] for run in self._runs.values() if "thread" in run]
        for thread in threads:
            thread.join(timeout=2)
        with self._condition:
            self._model_api_key = ""


__all__ = ["TaskManager", "WebTaskError"]
