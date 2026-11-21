import json
from contextlib import nullcontext
from typing import TypedDict
from uuid import uuid4

from app.core.observability import EventRecorder
from app.harness.checkpoint import build_checkpoint
from app.harness.persistence import PersistenceError
from app.runtime.messages import ProtocolError, checked_messages, decode_arguments, parse_response
from app.harness.spec import AgentSpec
from app.harness.state import RunResult


class ToolResult(TypedDict, total=False):
    status: str
    error: dict[str, str]
    operation_id: str
    exit_code: int
    cleanup_confirmed: bool
    tests_run: int


def _tool_denied(call):
    return json.dumps({"status": "denied", "tool_name": call["function"]["name"], "error": {"code": "tools_unavailable"}}, ensure_ascii=False, allow_nan=False)


def _used_call_ids(messages):
    return {call["id"] for message in messages for call in message.get("tool_calls", []) if isinstance(message, dict)}


def run_task(task: str, *, model, spec: AgentSpec | None = None, cancelled=None, tool_registry=None, approval_handler=None, store=None, workspace=None, policy_version="phase3-v1") -> RunResult:
    if approval_handler is not None and not callable(approval_handler):
        raise TypeError("approval_handler必须是可信宿主回调。")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("任务不能为空。")
    if tool_registry is not None and hasattr(tool_registry, "begin_run"):
        tool_registry.begin_run()
    spec = spec or AgentSpec()
    gate = getattr(tool_registry, "gate", None)
    gate_store = getattr(gate, "store", None)
    if gate_store is not None and store is not None and gate_store is not store:
        raise ValueError("同一次运行只能使用一个持久化源。")
    store = gate_store if gate_store is not None else store
    if gate is not None and store is not None and gate_store is None:
        raise ValueError("执行入口必须与运行共享持久化源。")
    run_id = getattr(tool_registry, "run_id", None)
    if run_id is None:
        run_id = str(uuid4())
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("运行编号必须是非空字符串。")
    session_id = gate.approvals.session_id if gate is not None and gate_store is not None else str(uuid4()) if store is not None else None
    if gate is not None:
        workspace = gate.policy.context.workspace
        policy_version = gate.policy.context.policy_version
    elif workspace is None:
        workspace = getattr(tool_registry, "workspace_root", None)
    if store is not None and workspace is None:
        raise ValueError("持久化运行必须指定工作区。")
    recorder = EventRecorder(run_id, store=store, session_id=session_id)
    result = RunResult(run_id=run_id, session_id=session_id, status="running", is_complete=False, events=recorder.events)
    cancelled = cancelled or (lambda: False)
    binding = tool_registry.bind_cancellation(cancelled) if tool_registry is not None and hasattr(tool_registry, "bind_cancellation") else nullcontext()
    try:
        if store is not None and gate_store is None:
            store.create_session(session_id=session_id, run_id=run_id, workspace=str(workspace), policy_version=policy_version, task=task)
        with binding:
            _run_task(task, model=model, spec=spec, cancelled=cancelled, tool_registry=tool_registry, approval_handler=approval_handler, recorder=recorder, result=result)
        checkpoint = None
        if store is not None:
            budgets = {name: getattr(result, name) for name in ("model_calls", "tool_calls", "repair_attempts")}
            budgets.update({name: getattr(spec, name) for name in ("max_model_turns", "max_tool_calls", "max_output_chars", "max_repair_attempts")})
            try:
                checkpoint = gate.checkpoint(budgets=budgets) if gate is not None else build_checkpoint(workspace, policy_version, budgets=budgets)
            except (OSError, ValueError) as error:
                raise PersistenceError("运行检查点未能持久化。") from error
        recorder.finish(status=result.status, is_complete=result.is_complete, error_code=result.error_code, checkpoint=checkpoint)
    except PersistenceError:
        if gate is not None:
            gate.freeze()
        result.status, result.error_code, result.is_complete = "failed", "persistence_error", False
        result.completion_report = None
        result.answer = None
    return result


def _run_task(task: str, *, model, spec: AgentSpec, cancelled=None, tool_registry=None, approval_handler=None, recorder, result) -> RunResult:
    spec = spec or AgentSpec()
    if not isinstance(task, str) or not task.strip():
        raise ValueError("任务不能为空。")
    cancelled = cancelled or (lambda: False)
    tool_state = "仅允许当前工具注册表内的能力；执行提议必须等待可信宿主预览与审批。" if tool_registry is not None else "阶段0没有可执行工具。"
    messages = [{"role": "system", "content": f"你是受控的本地编码 Agent。{tool_state}"}, {"role": "user", "content": task.strip()}]
    result.messages = messages
    if tool_registry is not None and hasattr(tool_registry, "attach_recorder"):
        tool_registry.attach_recorder(recorder)
    recorder.emit("run_started", task=task.strip())
    remaining_output_chars = spec.max_output_chars
    repair_pending = False
    while result.model_calls < spec.max_model_turns:
        if cancelled():
            result.status = "cancelled"
            break
        try:
            checked_messages(messages)
        except ProtocolError:
            result.status, result.error_code = "failed", "protocol_error"
            break
        result.model_calls += 1
        recorder.emit("model_started", model_call=result.model_calls)
        try:
            raw = model.complete(messages)
            parsed = parse_response(raw)
        except ProtocolError:
            result.status, result.error_code = "failed", "protocol_error"
            recorder.emit("model_finished", status="error", error_code=result.error_code)
            break
        except Exception:
            result.status, result.error_code = "failed", "model_error"
            recorder.emit("model_finished", status="error", error_code=result.error_code)
            break
        message = parsed["message"]
        if cancelled():
            result.status = "cancelled"
            recorder.emit("model_finished", status="cancelled")
            break
        if any(call["id"] in _used_call_ids(messages) for call in message.get("tool_calls", [])):
            result.status, result.error_code = "failed", "protocol_error"
            recorder.emit("model_finished", status="error", error_code=result.error_code)
            break
        messages.append(message)
        calls = message.get("tool_calls", [])
        recorder.emit("model_finished", status="success", finish_reason=parsed["finish_reason"], tool_calls=len(calls))
        if not calls:
            result.answer = message["content"][:remaining_output_chars]
            result.status = "incomplete" if parsed["finish_reason"] == "stop" and len(message["content"]) <= remaining_output_chars else "truncated"
            break
        if result.tool_calls + len(calls) > spec.max_tool_calls:
            result.status = "budget_exhausted"
            for call in calls:
                content = json.dumps({"status": "budget_exhausted", "error": {"code": "tool_budget_exhausted"}}, ensure_ascii=False, allow_nan=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
            break
        cancelled_during_tools = False
        output_exhausted = False
        awaiting_approval = False
        halt_status: str | None = None
        halt_error: str | None = None
        for call in calls:
            if halt_status:
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"status": "deferred", "error": {"code": "run_stopped"}})})
                recorder.emit("tool_skipped", call_id=call["id"], reason="run_stopped")
                continue
            if cancelled_during_tools or cancelled():
                tool_content = json.dumps({"status": "cancelled", "error": {"code": "cancelled", "message": "操作已取消。"}}, ensure_ascii=False, allow_nan=False)
                cancelled_during_tools = True
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_content})
                recorder.emit("tool_skipped", call_id=call["id"], reason="cancelled")
                continue
            if output_exhausted:
                tool_content = json.dumps({"status": "budget_exhausted", "error": {"code": "output_budget_exhausted"}}, ensure_ascii=False, allow_nan=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_content})
                recorder.emit("tool_skipped", call_id=call["id"], reason="output_budget_exhausted")
                continue
            if awaiting_approval:
                tool_content = json.dumps({"status": "deferred", "error": {"code": "approval_pending"}}, ensure_ascii=False, allow_nan=False)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_content})
                recorder.emit("tool_skipped", call_id=call["id"], reason="approval_pending")
                continue
            result.tool_calls += 1
            if tool_registry is None:
                recorder.emit("tool_started", call_id=call["id"], tool_name=call["function"]["name"])
                tool_content = _tool_denied(call)
                tool_status = "denied"
                recorder.emit("tool_finished", call_id=call["id"], status=tool_status)
            else:
                try:
                    arguments = decode_arguments(call["function"]["arguments"])
                    tool_name = call["function"]["name"]
                    if tool_name == "propose_patch" and repair_pending and result.repair_attempts >= spec.max_repair_attempts:
                        tool_result: ToolResult = {"status": "repair_exhausted", "error": {"code": "repair_budget_exhausted"}}
                    else:
                        tool_result = tool_registry.execute(tool_name, arguments)
                    if tool_result.get("status") == "awaiting_approval" and approval_handler is not None and hasattr(tool_registry, "resolve_approval"):
                        recorder.emit("approval_required", operation_id=tool_result["operation_id"])
                        tool_result = tool_registry.resolve_approval(tool_result["operation_id"], approval_handler)
                        recorder.emit("approval_resolved", status=tool_result.get("status"))
                    if tool_name == "propose_patch" and tool_result.get("status") == "succeeded" and repair_pending:
                        result.repair_attempts += 1
                    if tool_name == "run_tests" and tool_result.get("status") == "succeeded" and type(tool_result.get("exit_code")) is int and tool_result["exit_code"] == 0 and tool_result.get("cleanup_confirmed") is True and type(tool_result.get("tests_run")) is int and tool_result["tests_run"] > 0 and "error" not in tool_result:
                        repair_pending = False
                    if tool_name == "run_tests" and tool_result.get("status") == "failed":
                        if type(tool_result.get("exit_code")) is int and tool_result["exit_code"] != 0 and tool_result.get("cleanup_confirmed") is True and not tool_result.get("error"):
                            repair_pending = True
                        else:
                            halt_status = "failed"
                    if approval_handler is not None and tool_name in {"propose_patch", "run_tests"} and tool_result.get("status") in {"denied", "unknown", "unavailable", "repair_exhausted", "error", "timeout"}:
                        halt_status = tool_result["status"]
                        halt_error = tool_result.get("error", {}).get("code")
                except PersistenceError:
                    raise
                except ProtocolError as error:
                    tool_result = {"status": "error", "error": {"code": "invalid_arguments", "message": str(error)}}
                except Exception:
                    tool_result = {"status": "error", "error": {"code": "tool_error", "message": "工具调用失败。"}}
                    if approval_handler is not None:
                        halt_status, halt_error = "failed", "trusted_approval_or_tool_failed"
                tool_content = json.dumps(tool_result, ensure_ascii=False, allow_nan=False)
                tool_status = tool_result.get("status", "error") if isinstance(tool_result, dict) else "error"
            if len(tool_content) > remaining_output_chars or tool_status == "budget_exhausted":
                tool_content = json.dumps({"status": "budget_exhausted", "error": {"code": "output_budget_exhausted"}}, ensure_ascii=False, allow_nan=False)
                output_exhausted = True
            else:
                remaining_output_chars -= len(tool_content)
            if tool_status == "cancelled":
                cancelled_during_tools = True
            if tool_status == "awaiting_approval":
                awaiting_approval = True
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_content})
        if cancelled_during_tools or cancelled():
            result.status = "cancelled"
            break
        if output_exhausted:
            result.status, result.error_code = "budget_exhausted", "output_budget_exhausted"
            break
        if awaiting_approval:
            result.status = "awaiting_approval"
            break
        if halt_status:
            result.status, result.error_code = halt_status, halt_error
            break
        if result.model_calls >= spec.max_model_turns:
            result.status = "budget_exhausted"
            break
    else:
        result.status = "budget_exhausted"
    if result.status == "running":
        result.status = "budget_exhausted"
    if tool_registry is not None and hasattr(tool_registry, "gate"):
        from app.harness.completion import build_completion_report
        result.completion_report = build_completion_report(task, tool_registry.gate, run_status=result.status, repair_attempts=result.repair_attempts)
        result.is_complete = result.completion_report["is_complete"]
        if result.is_complete:
            result.status = "completed"
    result.messages = messages
    return result
