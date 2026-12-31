"""Execute the separately approved second candidate assessment once."""

import argparse
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from app.agent.plan import _digest as plan_digest
from app.agent.spec import AgentSpec
from app.agent.tasks import TaskSpec
from app.agent.worktree import verify_worktree
from app.cli.model_settings import ModelSettingsSession
from app.core.config import load_cli_settings
from app.core.recovery_budget import RecoveryBudget, _digest
from app.execution.docker import DockerBackend
from scripts.acceptance_binding import BoundAcceptance, IMAGE
from scripts.acceptance_host import AcceptanceHost
from scripts.run_acceptance import wait_for_approval
from scripts.run_handoff import assessment_model_factory


def reserve_approved_retry(authority, proposal, decision):
    if (decision.get("source") != "human_chat" or decision.get("approved") is not True
            or decision.get("proposal_sha256") != _digest(proposal)):
        raise PermissionError("Exact human retry approval required.")
    with authority._transaction(write=True) as ledger:
        if hashlib.sha256(authority.path.read_bytes()).hexdigest() != proposal["ledger_sha256"]:
            raise ValueError("Ledger changed since retry preview.")
        entry = authority._reservation(ledger, proposal["attempt"], proposal["task"])
        preview = {"ledger": str(authority.path), "run_id": entry["run_id"],
            "reserve_usd": entry["reserve_usd"],
            "request_limit_usd": ledger["recovery_policy"]["request_limit_usd"],
            "max_requests": entry["max_requests"],
            "max_output_tokens": ledger["recovery_policy"]["max_output_tokens"],
            "currency": "USD", "unknown_reservations_retained": True}
        if preview != proposal["budget_preview"]:
            raise ValueError("Retry budget preview changed.")
        ledger["calls"].append(entry)


def assessment_names(assessment):
    if assessment == "retest-review":
        return "retest-review", "retest-review", AgentSpec(6, 6, 8000, 0)
    if assessment == "compact-test":
        return "compact-test", "compact-test", AgentSpec(3, 3, 4000, 0)
    if assessment == "retry-02":
        return "readonly-retry-02", "retry-02", AgentSpec(6, 8, 8000, 0)
    raise ValueError("Unknown assessment.")


def assessment_config(config, ledger, limits):
    return replace(config, recovery_budget_file=str(ledger), model_timeout_seconds=120.0,
                   max_model_turns=limits.max_model_turns, max_tool_calls=limits.max_tool_calls,
                   max_output_chars=limits.max_output_chars)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--assessment", choices=("retry-02", "compact-test", "retest-review"), default="retry-02")
    args = parser.parse_args()
    directory = args.directory.resolve()
    prepared_name, stage, limits = assessment_names(args.assessment)

    def read(name):
        return json.loads((directory / (name + ".json")).read_text(encoding="utf-8"))

    source, handoff = read("binding"), read(prepared_name)
    proposal, decision = read(prepared_name + "-proposal"), read(prepared_name + "-approval")
    entry = handoff["plan"]
    expected = {"session_id": handoff["session_id"], "plan_version": entry["version"],
        "plan_digest": entry["digest"], "candidate_commit": handoff["candidate_commit"],
        "model_timeout_seconds": 120.0}
    if (proposal["session_id"] != handoff["session_id"] or proposal["plan"] != entry
            or plan_digest(entry["document"]) != entry["digest"]
            or proposal["task"]["assessment"] != expected
            or entry["document"]["budget"] != asdict(limits)
            or proposal["task"]["role"]["budget"]["max_model_turns"] != limits.max_model_turns
            or decision.get("source") != "human_chat" or decision.get("approved") is not True
            or decision.get("proposal_sha256") != _digest(proposal)):
        raise ValueError("Approved retry does not match prepared assessment.")
    if args.assessment != "retry-02":
        plan_approval = read(prepared_name + "-plan-approval")
        if (plan_approval.get("source") != "human_chat" or plan_approval.get("approved") is not True
                or plan_approval.get("session_id") != handoff["session_id"]
                or (plan_approval.get("version"), plan_approval.get("digest")) != (entry["version"], entry["digest"])):
            raise PermissionError("Exact compact plan approval required separately from reservation approval.")
    settings = load_cli_settings(cwd=Path(__file__).resolve().parents[1])
    config = assessment_config(settings.config, proposal["budget_preview"]["ledger"], limits)
    backend = DockerBackend(IMAGE, executable=source["backend"]["executable"])
    if backend.identity() != source["backend"]:
        raise ValueError("Docker identity changed.")
    host = AcceptanceHost(source["workspace"], directory, approve=lambda preview: False)

    def approve(preview):
        identifier = preview.get("operation", {}).get("operation_id") or str(uuid4())
        host._save(stage + "-pending-approval", {"operation_id": identifier, "preview": preview})
        print(json.dumps({"event": "approval_required", "operation_id": identifier}), flush=True)
        return wait_for_approval(directory / (identifier + ".decision.json"), identifier)

    model_settings = ModelSettingsSession(config, settings.config_file, sources=settings.sources)
    bound = BoundAcceptance(source["workspace"], directory, config=config, backend=backend,
        raw_factory=model_settings.build_model, approve=approve, session_id=handoff["session_id"])
    try:
        batch = bound.conversation.task_batch
        if (bound.conversation.plan.versions[-1] != entry or batch is None
                or any(record["status"] != "pending" for record in batch["tasks"].values())
                or {key: record["task"] for key, record in batch["tasks"].items()}
                != {task["task_id"]: task for task in handoff["tasks"]}):
            raise ValueError("Retry assessment changed or already started.")
        for record in batch["tasks"].values():
            task = TaskSpec.restore(record["task"])
            if task.write_paths or task.candidate_commit != handoff["candidate_commit"]:
                raise ValueError("Retry task exceeds approved scope.")
            verify_worktree(task, bound.workspace, clean=True)
            bound._check_files(task.workspace, rollback=False)
        if args.assessment == "compact-test":
            from scripts.prepare_compact_test import check_compact_task

            if set(batch["tasks"]) != {"test"}:
                raise ValueError("Compact assessment requires only the test task.")
            check_compact_task(TaskSpec.restore(batch["tasks"]["test"]["task"]), entry)
        bound.runner.spec = limits
        host._fresh(stage + "-execution")
        authority = RecoveryBudget(config, source["workspace"])
        reserve_approved_retry(authority, proposal, decision)
        host._save(stage + "-budget", {"status": "reserved", "attempt": proposal["attempt"],
                                     "task": proposal["task"], "model_timeout_seconds": 120.0})
        bound.commands.model_factory = assessment_model_factory(
            authority, model_settings.build_model, proposal["attempt"], proposal["task"])
        result = bound.commands.handle("/tasks run " + str(entry["version"]) + " " + entry["digest"])
        host._save(stage + "-result", asdict(result))
        print(json.dumps({"event": "finished", "status": result.status, "error_code": result.error_code}), flush=True)
    finally:
        bound.close()


if __name__ == "__main__":
    main()
