"""Prepare one fixed, read-only test assessment; never authorize execution."""

import argparse
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from app.agent.chat import create_chat_gate
from app.agent.conversation import ChatConversation
from app.agent.plan import _digest
from app.agent.scheduler import TaskScheduler
from app.agent.spec import AgentSpec
from app.agent.tasks import TaskSpec, validate_tasks
from app.agent.worktree import verify_worktree
from app.core.config import load_cli_settings
from app.core.recovery_budget import RecoveryBudget
from app.execution.docker import DockerBackend
from app.tools.chat import ChatToolRegistry
from scripts.acceptance_binding import BoundAcceptance, IMAGE
from scripts.run_assessment_retry import assessment_config


LIMITS = AgentSpec(3, 3, 4000, 0)


def check_compact_task(task, entry):
    if (task.task_id != "test" or task.role.name != "test"
            or set(task.role.tools) != {"read_file", "run_tests"}
            or task.role.budget != LIMITS or entry["document"]["budget"] != asdict(LIMITS)
            or task.write_paths or task.depends_on or task.candidate_from is not None
            or task.candidate_commit is None
            or task.read_paths != ("app/calculator.py", "tests")
            or entry["document"]["paths"] != ["app/calculator.py", "tests"]
            or entry["document"]["capabilities"] != ["run_tests"]
            or (task.plan_version, task.plan_digest) != (entry["version"], entry["digest"])
            or _digest(entry["document"]) != entry["digest"]):
        raise ValueError("Compact test scope or plan changed.")


def prepare_compact(bound, draft):
    bound.host._fresh("compact-test-preparation")
    before = bound.store.conversation_state(bound.conversation.session_id)
    document = deepcopy(draft["plan"]["document"])
    task = TaskSpec.restore(draft["task_draft"])
    check_compact_task(task, draft["plan"])
    if task.candidate_commit != draft["candidate_commit"]:
        raise ValueError("Candidate binding changed.")
    verify_worktree(task, bound.workspace, clean=True)
    snapshot = bound._check_files(task.workspace, rollback=False)
    observed = {item["path"]: item["sha256"] for item in snapshot["files"]}
    if observed != draft["candidate_blob_sha256"]:
        raise ValueError("Candidate content changed.")
    new = ChatConversation(store=bound.store, workspace=bound.workspace)
    new.plan.publish(json.dumps(document), reason="compact test-only assessment",
                     workspace=bound.workspace, spec=LIMITS)
    entry = new.plan.versions[-1]
    task = replace(task, parent_task_id=new.session_id, plan_version=entry["version"], plan_digest=entry["digest"])
    gate = create_chat_gate(bound.workspace, bound.backend, actor="compact-preparation", run_id=new.session_id)
    try:
        validate_tasks([task], parent_task_id=new.session_id, plan_entry=entry, workspace=bound.workspace,
                       host_budget=LIMITS, manifests=ChatToolRegistry(gate).manifests())
    finally:
        gate.close()
    new.save_task_batch({"contract": "codeatlas-task-batch/v1",
                         "tasks": {"test": TaskScheduler._result(task, "pending")}})
    if bound.store.conversation_state(bound.conversation.session_id) != before:
        raise ValueError("Source evidence changed.")
    result = {"session_id": new.session_id, "source_session_id": bound.conversation.session_id,
              "candidate_commit": task.candidate_commit, "plan": entry, "tasks": [task.export()],
              "status": "awaiting_plan_approval", "recovery_claimed": False}
    bound.host._save("compact-test", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()
    source = json.loads((directory / "binding.json").read_text(encoding="utf-8"))
    draft = json.loads((directory / "compact-test-plan-draft.json").read_text(encoding="utf-8"))
    previous = json.loads((directory / "readonly-retry-02-proposal.json").read_text(encoding="utf-8"))
    settings = load_cli_settings(cwd=Path(__file__).resolve().parents[1])
    config = assessment_config(settings.config, previous["budget_preview"]["ledger"], LIMITS)
    authority = RecoveryBudget(config, source["workspace"])
    ledger_before = authority.path.read_bytes()
    if hashlib.sha256(ledger_before).hexdigest() != draft["ledger_sha256"]:
        raise ValueError("Ledger changed since offline draft.")
    backend = DockerBackend(IMAGE, executable=source["backend"]["executable"])
    if backend.identity() != source["backend"]:
        raise ValueError("Docker identity changed.")
    bound = BoundAcceptance(source["workspace"], directory, config=config, backend=backend,
        raw_factory=lambda: (_ for _ in ()).throw(AssertionError("No model during preparation")),
        approve=lambda preview: False, session_id=source["session_id"])
    try:
        prepared = prepare_compact(bound, draft)
        attempt = {"attempt_id": str(uuid4()), "source_session_id": source["session_id"]}
        task = {"workspace": source["workspace"], "role": {"model": config.model_name,
                "budget": {"max_model_turns": 3}},
                "assessment": {"session_id": prepared["session_id"], "plan_version": prepared["plan"]["version"],
                    "plan_digest": prepared["plan"]["digest"], "candidate_commit": prepared["candidate_commit"],
                    "model_timeout_seconds": 120.0}}
        if prepared["tasks"][0]["role"]["model"] != config.model_name:
            raise ValueError("Task model changed.")
        preview = authority.preview(attempt, task)
        if preview["reserve_usd"] != draft["proposed_hold_usd"] or authority.path.read_bytes() != ledger_before:
            raise ValueError("Budget preview changed.")
        proposal = {"status": "awaiting_human_approval", "session_id": prepared["session_id"],
                    "plan": prepared["plan"], "candidate_commit": prepared["candidate_commit"],
                    "attempt": attempt, "task": task, "budget_preview": preview,
                    "ledger_sha256": hashlib.sha256(ledger_before).hexdigest(),
                    "model_calls": 0, "docker_calls": 0}
        bound.host._save("compact-test-proposal", proposal)
        from app.core.recovery_budget import _digest as proposal_digest

        print(json.dumps({"session_id": prepared["session_id"], "plan_digest": prepared["plan"]["digest"],
                          "proposal_sha256": proposal_digest(proposal), "reserve_usd": preview["reserve_usd"]}))
    finally:
        bound.close()


if __name__ == "__main__":
    main()
