"""Prepare a new read-only candidate assessment without changing source evidence."""

from copy import deepcopy
from dataclasses import replace
import json

from app.agent.conversation import ChatConversation
from app.agent.spec import AgentSpec
from app.agent.tasks import RoleSpec, TaskSpec, validate_tasks
from app.agent.scheduler import TaskScheduler
from app.agent.chat import create_chat_gate
from app.agent.worktree import verify_worktree
from app.tools.chat import ChatToolRegistry


def prepare_handoff(bound, candidate):
    source_id = bound.conversation.session_id
    source = bound.store.conversation_state(source_id)
    records = source["task_batch"]["tasks"]
    code = records["code"]
    if code["status"] != "failed":
        raise ValueError("Handoff requires preserved failed coding evidence.")
    original = TaskSpec.restore(code["task"])
    document = deepcopy(bound.conversation.plan.versions[-1]["document"])
    document.update(goal="Assess the explicitly supplied candidate after failed coding; do not relabel the source.",
        capabilities=["run_tests"], budget={"max_model_turns": 6, "max_tool_calls": 8,
        "max_output_chars": 8000, "max_repair_attempts": 0},
        risks=["New assessment, not recovery of the failed coding task; separate execution and Docker approval required."])
    tasks = []
    for role in ("test", "review"):
        previous = TaskSpec.restore(records[role]["task"])
        task = replace(previous, depends_on=(), candidate_from=None, candidate_commit=candidate,
            role=RoleSpec(role, original.role.model, ("read_file", "run_tests") if role == "test" else ("read_file",),
                          AgentSpec(3, 4, 4000, 0)), write_paths=())
        verify_worktree(task, bound.workspace, clean=True)
        bound._check_files(task.workspace, rollback=False)
        tasks.append(task)
    new = ChatConversation(store=bound.store, workspace=bound.workspace)
    new.plan.publish(json.dumps(document), reason="explicit candidate assessment",
                     workspace=bound.workspace, spec=AgentSpec(6, 8, 8000, 0))
    entry = new.plan.versions[-1]
    tasks = [replace(task, parent_task_id=new.session_id, plan_version=entry["version"],
                     plan_digest=entry["digest"]) for task in tasks]
    gate = create_chat_gate(bound.workspace, bound.backend, actor="handoff-preparation", run_id=new.session_id)
    try:
        validate_tasks(tasks, parent_task_id=new.session_id, plan_entry=entry, workspace=bound.workspace,
                       host_budget=AgentSpec(6, 8, 8000, 0), manifests=ChatToolRegistry(gate).manifests())
    finally:
        gate.close()
    new.save_task_batch({"contract": "codeatlas-task-batch/v1", "tasks": {
        task.task_id: TaskScheduler._result(task, "pending") for task in tasks}})
    if bound.store.conversation_state(source_id) != source:
        raise ValueError("Source evidence changed during handoff.")
    return {"session_id": new.session_id, "source_session_id": source_id, "candidate_commit": candidate,
            "plan": entry, "tasks": [task.export() for task in tasks],
            "status": "awaiting_plan_approval", "recovery_claimed": False}
