"""Run the approved acceptance binding with a shared prepaid reservation."""

import argparse
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import math
import os
from pathlib import Path
import time
from uuid import uuid4

from app.agent.plan import _digest
from app.cli.model_settings import ModelSettingsSession
from app.core.config import load_cli_settings
from app.core.recovery_budget import RecoveryBudget
from app.execution.docker import DockerBackend
from scripts.acceptance_binding import BoundAcceptance, IMAGE
from scripts.acceptance_host import AcceptanceHost, OriginalRunBudget


def wait_for_approval(path, operation_id, timeout=280):
    path = Path(path)
    if (not isinstance(operation_id, str) or not operation_id.strip()
            or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 300):
        raise ValueError("Invalid approval identity or timeout.")
    if path.exists() or path.is_symlink():
        raise ValueError("Pre-existing approval decision; refuse replay.")
    request_path = path.with_suffix(".request.json")
    challenge = str(uuid4())
    deadline = time.monotonic() + timeout
    request = {"operation_id": operation_id, "challenge": challenge,
               "status": "awaiting_human_reply", "timeout_seconds": timeout}
    with request_path.open("x", encoding="utf-8") as output:
        json.dump(request, output, ensure_ascii=True, indent=2)
        output.flush()
        os.fsync(output.fileno())
    while time.monotonic() < deadline:
        if path.is_symlink():
            raise ValueError("Approval decision cannot be a symbolic link.")
        if path.exists():
            try:
                decision = json.loads(path.read_text(encoding="utf-8"))
            except PermissionError as error:
                if getattr(error, "winerror", None) not in {32, 33}:
                    raise
                time.sleep(0.2)
                continue
            if (not isinstance(decision, dict)
                    or decision.get("operation_id") != operation_id
                    or decision.get("challenge") != challenge
                    or decision.get("source") != "human_chat"
                    or decision.get("decision") not in {"approve", "deny"}
                    or not isinstance(decision.get("user_reply"), str)
                    or not decision["user_reply"].strip()):
                raise ValueError("Invalid human approval record.")
            if time.monotonic() >= deadline:
                return False
            return decision["decision"] == "approve"
        time.sleep(0.2)
    return False


def reserve(config, proposal, decision):
    if (decision.get("source") != "human_chat" or decision.get("approved") is not True
            or decision.get("proposal_sha256") != hashlib.sha256(
                json.dumps(proposal, sort_keys=True, ensure_ascii=True).encode()).hexdigest()):
        raise PermissionError("Exact human budget approval required.")

    class Installation(OriginalRunBudget):
        def _validate(self, ledger):
            if hashlib.sha256(self.path.read_bytes()).hexdigest() != proposal["ledger_sha256"]:
                raise ValueError("Ledger changed since approval preview.")
            if "recovery_policy" in ledger:
                raise ValueError("Existing policy requires a new reviewed proposal.")
            ledger["recovery_policy"] = deepcopy(proposal["policy"])
            return super()._validate(ledger)

    authority = Installation(config, proposal["task"]["workspace"])
    if authority.path.resolve() != Path(proposal["ledger"]).resolve():
        raise ValueError("Budget ledger path mismatch.")
    with authority._transaction(write=True) as ledger:
        entry = authority._reservation(ledger, proposal["attempt"], proposal["task"])
        if entry != proposal["reservation"]:
            raise ValueError("Approved reservation changed.")
        ledger["calls"].append(entry)
    return RecoveryBudget(config, proposal["task"]["workspace"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()
    binding = json.loads((directory / "binding.json").read_text(encoding="utf-8"))
    proposal = json.loads((directory / "original-budget-proposal.json").read_text(encoding="utf-8"))
    plan = json.loads((directory / "plan-approval.json").read_text(encoding="utf-8"))
    json.loads((directory / "budget-approval.json").read_text(encoding="utf-8"))
    if (plan.get("source") != "human_chat" or plan.get("approved") is not True
            or any(plan.get(key) != binding[key] for key in ("session_id", "version", "digest"))
            or _digest(binding["plan"]["document"]) != binding["digest"]
            or proposal["attempt"]["source_session_id"] != binding["session_id"]
            or proposal["reservation"]["run_id"] != binding["run_id"]
            or Path(proposal["task"]["workspace"]).resolve() != Path(binding["workspace"]).resolve()):
        raise ValueError("Exact approved plan and budget binding required.")
    settings = load_cli_settings(cwd=Path(__file__).resolve().parents[1])
    config = replace(settings.config, recovery_budget_file=proposal["ledger"],
                     max_model_turns=24, max_tool_calls=32, max_output_chars=32000)
    backend = DockerBackend(IMAGE, executable=binding["backend"]["executable"])
    if backend.identity() != binding["backend"]:
        raise ValueError("Backend identity changed.")
    model_settings = ModelSettingsSession(config, settings.config_file, sources=settings.sources)
    host = AcceptanceHost(binding["workspace"], directory, approve=lambda preview: False)

    def approve(preview):
        operation = preview.get("operation", {})
        identifier = operation.get("operation_id") or str(uuid4())
        host._save("pending-approval", {"operation_id": identifier, "preview": preview})
        print(json.dumps({"event": "approval_required", "operation_id": identifier}, ensure_ascii=True), flush=True)
        return wait_for_approval(directory / (identifier + ".decision.json"), identifier, timeout=280) is True

    bound = BoundAcceptance(binding["workspace"], directory, config=config, backend=backend,
        raw_factory=model_settings.build_model, approve=approve, session_id=binding["session_id"])
    try:
        if bound.conversation.plan.versions[-1] != binding["plan"]:
            raise ValueError("Persistent plan changed.")
        if bound.conversation.task_batch is None or any(
                record["status"] != "pending" for record in bound.conversation.task_batch["tasks"].values()):
            raise ValueError("Original run already started.")
        host._fresh("original-budget")
        authority = RecoveryBudget(config, binding["workspace"])
        with authority._transaction() as ledger:
            entry = authority._entry(ledger, proposal["attempt"], proposal["task"])
            if entry != proposal["reservation"] or entry["requests"]:
                raise ValueError("Exact unused prepaid reservation required.")
        host._save("original-budget", {"status": "reserved", "attempt": proposal["attempt"],
            "task": proposal["task"], "reservation": proposal["reservation"]})
        bound.commands.model_factory = lambda: authority.wrap(
            model_settings.build_model(), proposal["attempt"], proposal["task"])
        result = bound.commands.handle("/tasks run " + str(binding["version"]) + " " + binding["digest"])
        host._save("run-result", asdict(result))
        print(json.dumps({"event": "finished", "status": result.status, "error_code": result.error_code}), flush=True)
    finally:
        bound.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
