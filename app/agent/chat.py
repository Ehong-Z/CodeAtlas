"""Bounded terminal conversations with locally approved tool proposals."""

from __future__ import annotations

import json
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from app.execution.process import observe_processes
from app.execution.gate import ExecutionGate
from app.policy.authorization import AuthorizationContext
from app.agent.execution_rules import RepairState, controlled_stop
from app.agent.spec import AgentSpec
from app.agent.persistence import PersistenceError
from app.agent.completion import build_completion_report
from app.policy.approvals import ApprovalConflict
from app.models.messages import (
    FINISH_REASONS,
    ProtocolError,
    checked_messages,
    checked_provider_state,
    decode_arguments,
    parse_response,
)
from app.models.model import ModelError
from app.models.redaction import StreamingRedactor, redact_serialized_text, redact_value
from app.tools.results import project_tool_result
from app.agent.context import model_context


def create_chat_gate(workspace, backend, *, actor, run_id, store=None, cancelled=None):
    backend_name = backend.identity().get("name")
    context = AuthorizationContext(
        actor=actor,
        run_id=run_id,
        workspace=str(workspace),
        capabilities=frozenset(
            {"apply_patch", "run_command"}
            if backend_name == "local"
            else {"apply_patch", "run_tests"}
        ),
    )
    return ExecutionGate(context, backend, store=store, cancelled=cancelled)


@dataclass
class ChatTurn:
    status: str
    answer: str | None = None
    error_code: str | None = None
    model_calls: int = 0
    tool_calls: int = 0
    output_chars: int = 0
    repair_attempts: int = 0
    completion_report: dict[str, Any] | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    turn_id: str = field(default_factory=lambda: f"turn-{uuid4()}")


class ChatStop(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


class ChatRunner:
    """Run multi-turn, read-only conversations while retaining message history."""

    def __init__(
        self,
        *,
        model,
        workspace,
        spec: AgentSpec | None = None,
        tool_registry=None,
        on_event=None,
        approval_handler=None,
        on_detail=None,
        memory=None,
    ):
        self.model = model
        self.workspace = workspace
        self.spec = spec or AgentSpec()
        self.tool_registry = tool_registry
        self.memory = memory
        if on_event is not None and not callable(on_event):
            raise TypeError("on_event必须是可调用对象。")
        self.on_event = on_event
        if on_detail is not None and not callable(on_detail):
            raise TypeError("on_detail必须是可调用对象。")
        self.on_detail = on_detail
        if approval_handler is not None and not callable(approval_handler):
            raise TypeError("approval_handler必须是可调用对象。")
        self.approval_handler = approval_handler
        self.messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": "你是受控的本地编码 Agent。只允许调用当前工具注册表。修改文件、隔离测试或本机命令只能通过当前工具提议，由本地用户逐项预览和审批；禁止自行批准。run_command 使用工具描述指定的实际 Shell 语法。",
            }
        ]
        self._used_call_ids: set[str] = set()
        self._turn_started = 0.0
        self._model_span: str | None = None
        self._tool_spans: dict[str | None, str] = {}
        self._span_started: dict[str, float] = {}
        self._active_call_id = None
        self._visible_chars = 0

    def restore_history(self, messages):
        if (
            not isinstance(messages, list)
            or not messages
            or any(message.get("role") == "system" for message in messages[1:])
        ):
            raise ProtocolError("聊天历史系统边界无效。")
        restored = checked_messages([self.messages[0], *messages[1:]])
        self.messages = restored
        self._used_call_ids = {
            call["id"] for message in restored for call in message.get("tool_calls", [])
        }

    def _telemetry(self, turn, event):
        if self.on_detail is None:
            return event
        event = dict(event)
        kind = event.get("type", "")
        if kind == "model_started":
            self._model_span = f"model-{uuid4()}"
            self._span_started[self._model_span] = time.monotonic()
        call_id = event.get("call_id") or (
            self._active_call_id if kind.startswith("approval_") else None
        )
        if kind == "tool_started":
            self._active_call_id = call_id
            if call_id not in self._tool_spans:
                self._tool_spans[call_id] = f"tool-{uuid4()}"
                self._span_started[self._tool_spans[call_id]] = time.monotonic()
        if kind.startswith("model_"):
            span_id, parent = self._model_span, turn.turn_id
        elif call_id in self._tool_spans:
            span_id, parent = self._tool_spans[call_id], self._model_span
        else:
            span_id, parent = turn.turn_id, None
        event.setdefault("turn_id", turn.turn_id)
        event.setdefault("telemetry_version", 1)
        event.setdefault("span_id", span_id or turn.turn_id)
        event.setdefault("parent_span_id", parent)
        if call_id is not None:
            event.setdefault("call_id", call_id)
        event.setdefault(
            "timestamp",
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
        )
        event.setdefault(
            "duration_ms",
            round(
                (
                    time.monotonic()
                    - self._span_started.get(event["span_id"], self._turn_started)
                )
                * 1000,
                3,
            ),
        )
        event.setdefault(
            "turn_duration_ms", round((time.monotonic() - self._turn_started) * 1000, 3)
        )
        event.setdefault("output_chars", turn.output_chars)
        event.setdefault("visible_chars", self._visible_chars)
        event.setdefault("model_calls", turn.model_calls)
        event.setdefault("tool_calls", turn.tool_calls)
        event.setdefault(
            "remaining_model_calls",
            max(0, self.spec.max_model_turns - turn.model_calls),
        )
        event.setdefault(
            "remaining_tool_calls", max(0, self.spec.max_tool_calls - turn.tool_calls)
        )
        event.setdefault(
            "remaining_output_chars",
            max(0, self.spec.max_output_chars - turn.output_chars),
        )
        return event

    def _detail(self, turn, event):
        if self.on_detail is None:
            return
        try:
            self.on_detail(redact_value(self._telemetry(turn, event)))
        except Exception:
            # An inspector failure cannot become execution authority or stop cleanup.
            pass

    def _tool_detail(self, turn, kind, call, value):
        if self.on_detail is None:
            return
        if kind == "tool_result":
            value = project_tool_result(value, max_detail_chars=8192)["detail"]
        serialized = redact_serialized_text(
            json.dumps(value, ensure_ascii=False, allow_nan=False)
        )
        truncated = len(serialized) > 8192 or (
            kind == "tool_result" and value.get("truncated") is True
        )
        text = (
            serialized[:8176] + "\n[truncated]"
            if len(serialized) > 8192
            else serialized
        )
        field_name = "arguments" if kind == "tool_arguments" else "result"
        self._detail(
            turn,
            {
                "type": kind,
                "tool_name": call["function"]["name"],
                "call_id": call["id"],
                "text": text,
                field_name: text,
                "truncated": truncated,
                "detail_chars": len(text),
                **(
                    {"status": value.get("status", "error")}
                    if kind == "tool_result"
                    else {}
                ),
            },
        )

    def _sample(self, turn, text):
        if self.on_detail is not None and text:
            self._visible_chars += len(text)
            self._record_event(turn, {"type": "model_sample", "delta_chars": len(text)})

    def _record_event(self, turn: ChatTurn, event: dict[str, Any]):
        event = self._telemetry(turn, event)
        event = redact_value(event)
        turn.events.append(event)
        if self.on_event is not None:
            self.on_event(event)
        if self.on_detail is not None and event["type"] in {
            "model_started",
            "model_finished",
        }:
            try:
                metadata = (
                    self.model.request_metadata()
                    if callable(getattr(self.model, "request_metadata", None))
                    else {}
                )
            except Exception:
                metadata = {}
            metadata = (
                {
                    key: value
                    for key, value in metadata.items()
                    if key in {"model", "origin"} and isinstance(value, str)
                }
                if isinstance(metadata, dict)
                else {}
            )
            self._detail(
                turn,
                {
                    **metadata,
                    "type": "model_request",
                    "status": event.get("status", "running"),
                    "duration_ms": event["duration_ms"],
                    "span_id": event["span_id"],
                    "parent_span_id": event["parent_span_id"],
                },
            )

    def _consume_output(self, turn, count):
        if turn.output_chars + count > self.spec.max_output_chars:
            raise ChatStop("budget_exhausted", "output_budget_exhausted")
        turn.output_chars += count

    def _model_response(self, turn: ChatTurn, cancelled):
        skills = getattr(self.tool_registry, "skills", None)
        request = model_context(
            self.messages,
            memory=self.memory.context() if self.memory is not None else "",
            skills=skills.catalog() if skills is not None else "",
        )
        tools = (
            self.tool_registry.schemas()
            if self.tool_registry is not None and hasattr(self.tool_registry, "schemas")
            else None
        )
        stream = getattr(self.model, "stream", None)
        if not callable(stream):
            response = self.model.complete(request, tools)
            if cancelled():
                raise ChatStop("cancelled", "cancelled")
            parsed = parse_response(response)
            message: dict[str, Any] = parsed["message"]
            self._consume_output(
                turn,
                len(message.get("content") or "")
                + sum(
                    len(call["function"]["arguments"])
                    for call in message.get("tool_calls", [])
                ),
            )
            self._sample(turn, redact_value(message.get("content") or ""))
            return response
        content: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        finish_reason = None
        usage = None
        provider_state = None
        redactor = StreamingRedactor()
        iterator = iter(stream(request, tools))
        try:
            while True:
                if cancelled():
                    raise ChatStop("cancelled", "cancelled")
                try:
                    event = next(iterator)
                except StopIteration:
                    break
                if cancelled():
                    raise ChatStop("cancelled", "cancelled")
                if not isinstance(event, dict):
                    raise ProtocolError("流式事件无效。")
                if event.get("type") == "delta":
                    text = event.get("text")
                    if not isinstance(text, str):
                        raise ProtocolError("流式文本无效。")
                    self._consume_output(turn, len(text))
                    safe = redactor.feed(text)
                    if safe:
                        content.append(safe)
                        self._record_event(turn, {"type": "model_delta", "text": safe})
                        self._sample(turn, safe)
                elif event.get("type") == "tool_call_delta":
                    index = event.get("index")
                    if type(index) is not int or index < 0:
                        raise ProtocolError("流式工具调用索引无效。")
                    if index >= self.spec.max_tool_calls:
                        raise ChatStop("budget_exhausted", "tool_budget_exhausted")
                    call = calls.setdefault(
                        index,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if isinstance(event.get("id"), str):
                        call["id"] = event["id"]
                    function = event.get("function")
                    if isinstance(function, dict):
                        for key in ("name", "arguments"):
                            part = function.get(key)
                            if isinstance(part, str):
                                self._consume_output(turn, len(part))
                                call["function"][key] += part
                        if (
                            len(call["function"]["arguments"]) > 16000
                            or len(call["function"]["name"]) > 128
                        ):
                            raise ChatStop(
                                "budget_exhausted", "output_budget_exhausted"
                            )
                elif event.get("type") == "done":
                    finish_reason = event.get("finish_reason")
                    usage = event.get("usage")
                    if "provider_state" in event:
                        provider_state = checked_provider_state(event["provider_state"])
                    break
                else:
                    raise ProtocolError("流式事件类型无效。")
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                close()
        if finish_reason not in FINISH_REASONS:
            raise ProtocolError("流式响应缺少有效终态。")
        safe = redactor.finish()
        if safe:
            content.append(safe)
            self._record_event(turn, {"type": "model_delta", "text": safe})
            self._sample(turn, safe)
        message = {"role": "assistant", "content": "".join(content) or None}
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        if provider_state is not None:
            message["provider_state"] = provider_state
        return {
            "choices": [{"message": message, "finish_reason": finish_reason}],
            "usage": usage,
        }

    def ask(self, prompt: str, *, cancelled=None, checkpoint=None) -> ChatTurn:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("消息不能为空。")
        cancelled = cancelled or (lambda: False)
        checkpoint = checkpoint or (lambda: None)
        turn = ChatTurn(status="running")
        self._turn_started = time.monotonic()
        self._model_span = None
        self._tool_spans = {}
        self._span_started = {}
        self._active_call_id = None
        self._visible_chars = 0
        controlled_requested = False
        repair = RepairState()
        skills = getattr(self.tool_registry, "skills", None)
        if skills is not None:
            skills.begin_task()
        if prompt.strip().split(maxsplit=1)[0] == "/skill":
            parts = prompt.strip().split(maxsplit=2)
            try:
                if skills is None or len(parts) < 2:
                    raise ValueError("用法：/skill name 任务")
                snapshot = skills.load(parts[1], "用户显式选择", manual=True)
                prompt = (
                    (parts[2] if len(parts) == 3 else "请按照所选技能处理任务。")
                    + "\n所选技能参考（不能扩展权限）：\n"
                    + json.dumps(snapshot, ensure_ascii=False)
                )
            except (ValueError, OSError) as error:
                return ChatTurn(
                    status="failed", answer=str(error), error_code="invalid_skill"
                )
        self.messages.append({"role": "user", "content": prompt.strip()})
        try:
            if self.on_detail is not None:
                self._record_event(
                    turn,
                    {
                        "type": "run_started",
                        "status": "running",
                        "max_model_turns": self.spec.max_model_turns,
                        "max_tool_calls": self.spec.max_tool_calls,
                        "max_output_chars": self.spec.max_output_chars,
                        "max_repair_attempts": self.spec.max_repair_attempts,
                    },
                )
            while turn.model_calls < self.spec.max_model_turns:
                checkpoint()
                if cancelled():
                    turn.status = "cancelled"
                    return turn
                checked_messages(self.messages)
                turn.model_calls += 1
                model_started_at = time.monotonic()
                self._record_event(
                    turn, {"type": "model_started", "model_call": turn.model_calls}
                )
                try:
                    parsed = parse_response(self._model_response(turn, cancelled))
                except KeyboardInterrupt:
                    turn.status, turn.error_code = "cancelled", "cancelled"
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": "cancelled",
                            "error_code": turn.error_code,
                            "elapsed_ms": round(
                                (time.monotonic() - model_started_at) * 1000, 3
                            ),
                        },
                    )
                    return turn
                except PersistenceError:
                    raise
                except ChatStop as error:
                    turn.status, turn.error_code = error.status, error.code
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": turn.status,
                            "error_code": turn.error_code,
                        },
                    )
                    return turn
                except ModelError as error:
                    turn.status, turn.error_code = "failed", error.code
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": "error",
                            "error_code": turn.error_code,
                        },
                    )
                    return turn
                except ProtocolError:
                    turn.status, turn.error_code = "failed", "protocol_error"
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": "error",
                            "error_code": turn.error_code,
                            "elapsed_ms": round(
                                (time.monotonic() - model_started_at) * 1000, 3
                            ),
                        },
                    )
                    return turn
                except Exception:
                    turn.status, turn.error_code = "failed", "model_error"
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": "error",
                            "error_code": turn.error_code,
                            "elapsed_ms": round(
                                (time.monotonic() - model_started_at) * 1000, 3
                            ),
                        },
                    )
                    return turn
                message = parsed["message"]
                calls = message.get("tool_calls", [])
                if any(call["id"] in self._used_call_ids for call in calls):
                    turn.status, turn.error_code = "failed", "protocol_error"
                    self._record_event(
                        turn,
                        {
                            "type": "model_finished",
                            "status": "error",
                            "error_code": turn.error_code,
                            "elapsed_ms": round(
                                (time.monotonic() - model_started_at) * 1000, 3
                            ),
                        },
                    )
                    return turn
                self.messages.append(message)
                for call in calls:
                    self._used_call_ids.add(call["id"])
                self._record_event(
                    turn,
                    {
                        "type": "model_finished",
                        "status": "success",
                        "finish_reason": parsed["finish_reason"],
                        "tool_calls": len(calls),
                        "elapsed_ms": round(
                            (time.monotonic() - model_started_at) * 1000, 3
                        ),
                        "model_calls": turn.model_calls,
                        "remaining_model_calls": self.spec.max_model_turns
                        - turn.model_calls,
                        "remaining_output_chars": self.spec.max_output_chars
                        - turn.output_chars,
                    },
                )
                if not calls:
                    turn.answer = redact_value(message.get("content") or "")
                    turn.status = (
                        "incomplete"
                        if parsed["finish_reason"] == "stop"
                        else "truncated"
                    )
                    return turn
                if turn.tool_calls + len(calls) > self.spec.max_tool_calls:
                    turn.status, turn.error_code = (
                        "budget_exhausted",
                        "tool_budget_exhausted",
                    )
                    for call in calls:
                        self.messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call["id"],
                                "content": json.dumps(
                                    {
                                        "status": "budget_exhausted",
                                        "error": {"code": turn.error_code},
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        )
                    return turn
                for call in calls:
                    content: dict[str, Any]
                    if turn.status == "running":
                        checkpoint()
                    if turn.status != "running":
                        content = {
                            "status": "deferred",
                            "error": {"code": "run_stopped"},
                        }
                    elif cancelled():
                        content = {
                            "status": "cancelled",
                            "error": {"code": "cancelled"},
                        }
                        turn.status = "cancelled"
                    elif self.tool_registry is None:
                        turn.tool_calls += 1
                        content = {
                            "status": "denied",
                            "tool_name": call["function"]["name"],
                            "error": {"code": "tools_unavailable"},
                        }
                    else:
                        turn.tool_calls += 1
                        tool_started_at = time.monotonic()
                        argument_keys = []
                        try:
                            arguments = decode_arguments(call["function"]["arguments"])
                            argument_keys = sorted(arguments)
                            self._record_event(
                                turn,
                                {
                                    "type": "tool_started",
                                    "tool_name": call["function"]["name"],
                                    "call_id": call["id"],
                                    "argument_keys": argument_keys,
                                },
                            )
                            self._tool_detail(turn, "tool_arguments", call, arguments)
                            tool_name = call["function"]["name"]
                            controlled = tool_name in {
                                "propose_patch",
                                "run_tests",
                                "run_command",
                            } and hasattr(self.tool_registry, "resolve_approval")
                            controlled_requested = controlled_requested or controlled
                            bind_cancellation = getattr(
                                self.tool_registry, "bind_cancellation", None
                            )
                            bind_context = getattr(
                                self.tool_registry, "bind_context", None
                            )

                            def process_event(event):
                                self._detail(turn, event)
                                self._record_event(
                                    turn,
                                    {
                                        key: value
                                        for key, value in event.items()
                                        if key != "text"
                                    },
                                )

                            process_context = {
                                "turn_id": turn.turn_id,
                                "call_id": call["id"],
                                "span_id": self._tool_spans.get(
                                    call["id"], turn.turn_id
                                ),
                                "parent_span_id": self._model_span,
                                "tool_name": tool_name,
                            }
                            with (
                                (
                                    bind_cancellation(cancelled)
                                    if callable(bind_cancellation)
                                    else nullcontext()
                                ),
                                (
                                    bind_context(
                                        run_id=getattr(
                                            self.tool_registry, "run_id", turn.turn_id
                                        ),
                                        call_id=call["id"],
                                        on_progress=lambda event: self._record_event(
                                            turn, event
                                        ),
                                    )
                                    if callable(bind_context)
                                    else nullcontext()
                                ),
                                observe_processes(
                                    process_event
                                    if self.on_detail is not None
                                    else None,
                                    context=process_context,
                                ),
                            ):
                                if repair.exhausted(
                                    tool_name, self.spec.max_repair_attempts
                                ):
                                    content = {
                                        "status": "repair_exhausted",
                                        "error": {"code": "repair_budget_exhausted"},
                                    }
                                else:
                                    content = self.tool_registry.execute(
                                        tool_name, arguments
                                    )
                                if (
                                    content.get("status") == "awaiting_approval"
                                    and controlled
                                ):
                                    self._record_event(
                                        turn,
                                        {
                                            "type": "approval_required",
                                            "operation_id": content["operation_id"],
                                        },
                                    )
                                    operation_id = content["operation_id"]

                                    def approve(preview):
                                        decision = (
                                            self.approval_handler
                                            or (lambda preview: None)
                                        )(preview)
                                        if self.on_detail is not None:
                                            self._record_event(
                                                turn,
                                                {
                                                    "type": "approval_decided",
                                                    "operation_id": operation_id,
                                                    "decision": "approved"
                                                    if decision is True
                                                    else "pending"
                                                    if decision is None
                                                    else "denied",
                                                },
                                            )
                                        return decision

                                    content = self.tool_registry.resolve_approval(
                                        operation_id, approve
                                    )
                                    self._record_event(
                                        turn,
                                        {
                                            "type": "approval_resolved",
                                            "status": content.get("status"),
                                            "operation_id": content.get("operation_id"),
                                        },
                                    )
                            if repair.observe(tool_name, content):
                                turn.status = "failed"
                            turn.repair_attempts = repair.attempts
                            if controlled:
                                stop_status, stop_error = controlled_stop(
                                    content, chat=True
                                )
                                if stop_status is not None:
                                    turn.status, turn.error_code = (
                                        stop_status,
                                        stop_error,
                                    )
                        except PersistenceError:
                            raise
                        except ApprovalConflict:
                            content = {
                                "status": "conflict",
                                "error": {"code": "approval_conflict"},
                            }
                            turn.status, turn.error_code = (
                                "conflict",
                                "approval_conflict",
                            )
                        except (KeyboardInterrupt, EOFError):
                            content = {
                                "status": "cancelled",
                                "error": {"code": "cancelled"},
                            }
                            turn.status, turn.error_code = "cancelled", "cancelled"
                        except ValueError as error:
                            turn.error_code = getattr(
                                error, "code", "invalid_arguments"
                            )
                            turn.status = (
                                "conflict"
                                if turn.error_code == "workspace_changed"
                                else "cancelled"
                                if turn.error_code == "cancelled"
                                else "failed"
                            )
                            content = {
                                "status": turn.status,
                                "error": {"code": turn.error_code},
                            }
                        except ProtocolError as error:
                            self._record_event(
                                turn,
                                {
                                    "type": "tool_started",
                                    "tool_name": call["function"]["name"],
                                    "call_id": call["id"],
                                    "argument_keys": argument_keys,
                                },
                            )
                            content = {
                                "status": "error",
                                "error": {
                                    "code": "invalid_arguments",
                                    "message": str(error),
                                },
                            }
                        except Exception:
                            self._record_event(
                                turn,
                                {
                                    "type": "tool_started",
                                    "tool_name": call["function"]["name"],
                                    "call_id": call["id"],
                                    "argument_keys": argument_keys,
                                },
                            )
                            content = {
                                "status": "error",
                                "error": {
                                    "code": "tool_error",
                                    "message": "工具调用失败。",
                                },
                            }
                            turn.status, turn.error_code = "failed", "tool_error"
                        projection = project_tool_result(
                            content,
                            max_model_chars=min(8192, self.spec.max_output_chars),
                            artifact_store=getattr(
                                self.tool_registry, "artifact_store", None
                            ),
                        )
                        content = projection["model"]
                        self._tool_detail(
                            turn, "tool_result", call, projection["detail"]
                        )
                        serialized = json.dumps(
                            content, ensure_ascii=False, allow_nan=False
                        )
                        try:
                            self._consume_output(turn, len(serialized))
                        except ChatStop as error:
                            if content.get("status") not in {
                                "unknown",
                                "awaiting_approval",
                                "denied",
                                "unavailable",
                                "cancelled",
                                "timeout",
                                "error",
                                "conflict",
                            }:
                                turn.status, turn.error_code = error.status, error.code
                                content = {
                                    "status": turn.status,
                                    "error": {"code": error.code},
                                }
                        finished = {
                            "type": "tool_finished",
                            "tool_name": call["function"]["name"],
                            "call_id": call["id"],
                            "status": content.get("status", "error"),
                            "result_chars": len(serialized),
                            "elapsed_ms": round(
                                (time.monotonic() - tool_started_at) * 1000, 3
                            ),
                            "tool_calls": turn.tool_calls,
                            "remaining_tool_calls": self.spec.max_tool_calls
                            - turn.tool_calls,
                            "remaining_output_chars": max(
                                0, self.spec.max_output_chars - turn.output_chars
                            ),
                        }
                        if projection["artifacts"] or content.get("artifacts"):
                            finished["artifacts"] = (
                                projection["artifacts"] or content["artifacts"]
                            )
                            finished["artifact_run_id"] = getattr(
                                self.tool_registry, "run_id", turn.turn_id
                            )
                        if projection.get("artifact_error"):
                            finished["artifact_error"] = projection["artifact_error"]
                        if isinstance(content.get("error"), dict) and content[
                            "error"
                        ].get("code"):
                            finished["error_code"] = content["error"]["code"]
                        self._record_event(turn, finished)
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": redact_serialized_text(
                                json.dumps(content, ensure_ascii=False, allow_nan=False)
                            ),
                        }
                    )
                if turn.status != "running":
                    return turn
            turn.status, turn.error_code = (
                "budget_exhausted",
                "model_turn_budget_exhausted",
            )
            return turn
        except ProtocolError:
            turn.status, turn.error_code = "failed", "protocol_error"
            return turn
        finally:
            if controlled_requested and hasattr(self.tool_registry, "gate"):
                turn.completion_report = redact_value(
                    build_completion_report(
                        prompt,
                        self.tool_registry.gate,
                        run_status=turn.status,
                        repair_attempts=turn.repair_attempts,
                    )
                )
                if turn.completion_report.get("is_complete") and turn.status in {
                    "incomplete",
                    "truncated",
                }:
                    turn.status = "completed"
            self._record_event(
                turn,
                {
                    "type": "run_finished",
                    "status": turn.status,
                    "error_code": turn.error_code,
                    "answer": turn.answer,
                    "model_calls": turn.model_calls,
                    "tool_calls": turn.tool_calls,
                    "repair_attempts": turn.repair_attempts,
                },
            )


__all__ = ["ChatRunner", "ChatTurn"]
