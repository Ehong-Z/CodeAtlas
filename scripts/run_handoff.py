"""Run an approved read-only assessment using an exclusively rebound hold."""

import argparse
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import threading
from uuid import uuid4

from app.agent.plan import _digest
from app.agent.spec import AgentSpec
from app.core.config import load_cli_settings
from app.core.recovery_budget import RecoveryBudget
from app.cli.model_settings import ModelSettingsSession
from app.execution.docker import DockerBackend
from scripts.acceptance_binding import BoundAcceptance, IMAGE
from scripts.acceptance_host import AcceptanceHost
from scripts.handoff_budget import bind_unused_hold
from scripts.run_acceptance import wait_for_approval


def assessment_model_factory(authority, raw_factory, attempt, task):
    mutex = threading.Lock()

    def build():
        model = authority.wrap(raw_factory(), attempt, task)

        class SerialModel:
            def complete(self, *arguments, **keywords):
                with mutex:
                    return model.complete(*arguments, **keywords)

        return SerialModel()

    return build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()

    def read(name):
        return json.loads((directory / (name + ".json")).read_text(encoding="utf-8"))

    handoff, source = read("readonly-handoff"), read("binding")
    plan, proposal = read("readonly-plan-approval"), read("readonly-budget-binding-proposal")
    previous, decision = read("recovery-budget-proposal"), read("readonly-budget-binding-approval")
    entry = handoff["plan"]
    if (plan.get("approved") is not True or plan.get("source") != "human_chat"
            or plan["session_id"] != handoff["session_id"]
            or (plan["version"], plan["digest"]) != (entry["version"], entry["digest"])
            or _digest(entry["document"]) != entry["digest"]
            or proposal["session_id"] != handoff["session_id"]
            or proposal["plan_digest"] != entry["digest"]
            or proposal["candidate_commit"] != handoff["candidate_commit"]):
        raise ValueError("Exact approved assessment binding required.")
    settings = load_cli_settings(cwd=Path(__file__).resolve().parents[1])
    config = replace(settings.config, recovery_budget_file=previous["ledger"],
                     max_model_turns=6, max_tool_calls=8, max_output_chars=8000)
    backend = DockerBackend(IMAGE, executable=source["backend"]["executable"])
    if backend.identity() != source["backend"]:
        raise ValueError("Docker identity changed.")
    host = AcceptanceHost(source["workspace"], directory, approve=lambda preview: False)

    def approve(preview):
        identifier = preview.get("operation", {}).get("operation_id") or str(uuid4())
        host._save("readonly-pending-approval", {"operation_id": identifier, "preview": preview})
        print(json.dumps({"event": "approval_required", "operation_id": identifier}), flush=True)
        return wait_for_approval(directory / (identifier + ".decision.json"), identifier)

    settings_session = ModelSettingsSession(config, settings.config_file, sources=settings.sources)
    bound = BoundAcceptance(source["workspace"], directory, config=config, backend=backend,
        raw_factory=settings_session.build_model, approve=approve, session_id=handoff["session_id"])
    try:
        batch = bound.conversation.task_batch
        if (bound.conversation.plan.versions[-1] != entry or batch is None
                or any(record["status"] != "pending" for record in batch["tasks"].values())
                or {key: record["task"] for key, record in batch["tasks"].items()}
                != {task["task_id"]: task for task in handoff["tasks"]}):
            raise ValueError("Persisted assessment changed or already started.")
        bound.runner.spec = AgentSpec(6, 8, 8000, 0)
        host._fresh("readonly-execution")
        authority = RecoveryBudget(config, source["workspace"])
        task = deepcopy(previous["task"])
        task["assessment"] = {key: proposal[key] for key in
            ("session_id", "plan_version", "plan_digest", "candidate_commit")}
        bind_unused_hold(authority, proposal, decision, previous["attempt"], previous["task"], task)
        host._save("readonly-budget-bound", {"attempt": previous["attempt"], "task": task,
                                            "session_id": handoff["session_id"]})
        bound.commands.model_factory = assessment_model_factory(
            authority, settings_session.build_model, previous["attempt"], task)
        result = bound.commands.handle("/tasks run " + str(entry["version"]) + " " + entry["digest"])
        host._save("readonly-run-result", asdict(result))
        print(json.dumps({"event": "finished", "status": result.status, "error_code": result.error_code}), flush=True)
    finally:
        bound.close()


if __name__ == "__main__":
    main()
