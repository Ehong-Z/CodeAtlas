from contextlib import nullcontext
from uuid import uuid4

from app.core.observability import EventRecorder
from app.agent.checkpoint import build_checkpoint
from app.agent.persistence import PersistenceError
from app.agent.spec import AgentSpec
from app.agent.state import RunResult


def run_task(task: str, *, model, spec: AgentSpec | None = None, cancelled=None, tool_registry=None, approval_handler=None, store=None, workspace=None, policy_version="phase3-v1") -> RunResult:
    if approval_handler is not None and not callable(approval_handler):
        raise TypeError("approval_handler must be a trusted host callback.")
    if not isinstance(task, str) or not task.strip():
        raise ValueError("The task must not be empty.")
    if tool_registry is not None and hasattr(tool_registry, "begin_run"):
        tool_registry.begin_run()
    spec = spec or AgentSpec()
    gate = getattr(tool_registry, "gate", None)
    gate_store = getattr(gate, "store", None)
    if gate_store is not None and store is not None and gate_store is not store:
        raise ValueError("A run may use only one persistence source.")
    store = gate_store if gate_store is not None else store
    if gate is not None and store is not None and gate_store is None:
        raise ValueError("The execution gate and run must share the persistence source.")
    run_id = getattr(tool_registry, "run_id", None)
    if run_id is None:
        run_id = str(uuid4())
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("The run ID must be a nonempty string.")
    session_id = gate.approvals.session_id if gate is not None and gate_store is not None else str(uuid4()) if store is not None else None
    if gate is not None:
        workspace = gate.policy.context.workspace
        policy_version = gate.policy.context.policy_version
    elif workspace is None:
        workspace = getattr(tool_registry, "workspace_root", None)
    if store is not None and workspace is None:
        raise ValueError("Persisted runs must specify a workspace.")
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
                raise PersistenceError("The run checkpoint could not be persisted.") from error
        recorder.finish(status=result.status, is_complete=result.is_complete, error_code=result.error_code, checkpoint=checkpoint)
    except PersistenceError:
        if gate is not None:
            gate.freeze()
        result.status, result.error_code, result.is_complete = "failed", "persistence_error", False
        result.completion_report = None
        result.answer = None
    return result


def _run_task(task: str, *, model, spec: AgentSpec, cancelled=None, tool_registry=None, approval_handler=None, recorder, result) -> RunResult:
    """One-shot host adapter; ChatRunner owns the only model/tool loop."""
    # ExecutionGate imports agent checkpoints before its own class is defined.
    from app.agent.chat import ChatRunner

    if tool_registry is not None and hasattr(tool_registry, "attach_recorder"):
        tool_registry.attach_recorder(recorder)
    recorder.emit("run_started", task=task.strip())

    def on_event(event):
        if event["type"] not in {"run_started", "run_finished", "model_delta"}:
            recorder.emit(event["type"], **{key: value for key, value in event.items() if key != "type"})

    runner = ChatRunner(model=model, workspace=getattr(tool_registry, "workspace_root", None),
                        spec=spec, tool_registry=tool_registry, on_event=on_event,
                        approval_handler=approval_handler)
    turn = runner.ask(task, cancelled=cancelled)
    for name in ("status", "answer", "error_code", "model_calls", "tool_calls", "repair_attempts", "completion_report"):
        setattr(result, name, getattr(turn, name))
    result.messages = runner.messages
    if result.status == "backend_unavailable":
        result.status = "unavailable"
    if result.completion_report is None and tool_registry is not None and hasattr(tool_registry, "gate"):
        from app.agent.completion import build_completion_report
        result.completion_report = build_completion_report(task, tool_registry.gate, run_status=result.status, repair_attempts=result.repair_attempts)
    if result.completion_report is not None:
        result.is_complete = result.completion_report["is_complete"]
        if result.is_complete:
            result.status = "completed"
    return result
