"""Prepare or execute one separately approved, metered transport probe."""

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from app.agent.chat import ChatRunner
from app.agent.plan import _digest as plan_digest, validate_document
from app.agent.spec import AgentSpec
from app.cli.model_settings import ModelSettingsSession
from app.core.config import load_cli_settings
from app.core.recovery_budget import RecoveryBudget, _digest
from scripts.acceptance_host import AcceptanceHost
from scripts.run_assessment_retry import assessment_config, reserve_approved_retry


PROMPT = "Connection diagnostic only. Reply exactly OK. Do not request tools or describe project status."
LIMITS = AgentSpec(1, 1, 512, 0)


def probe_plan():
    return validate_document({"goal": "One real request to inspect transport success or sanitized failure; not project acceptance.",
        "steps": [{"id": "probe", "role": "main", "description": "Send one fixed diagnostic prompt, without tools or retries.", "depends_on": []}],
        "paths": ["app/calculator.py"], "capabilities": [],
        "acceptance": ["Persist the actual response status or safe transport diagnostic, together with usage uncertainty."],
        "risks": ["One request cannot establish network stability or complete testing/review.",
                  "Unknown fees retain the full hold; no automatic retry; no tool registry attached."],
        "budget": asdict(LIMITS)})


def verify_approval(proposal, plan_approval, fee_approval):
    entry = proposal["plan"]
    if (entry["document"] != probe_plan() or entry["digest"] != plan_digest(entry["document"])
            or entry["version"] != 1 or proposal["prompt"] != PROMPT
            or proposal["task"]["role"]["budget"]["max_model_turns"] != 1
            or proposal["task"]["assessment"] != {
                "diagnostic_id": proposal["diagnostic_id"], "plan_digest": entry["digest"],
                "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(), "model_timeout_seconds": 120.0}
            or proposal["budget_preview"]["reserve_usd"] != "0.03"):
        raise ValueError("Probe scope changed.")
    if (plan_approval.get("source") != "human_chat" or plan_approval.get("approved") is not True
            or plan_approval.get("diagnostic_id") != proposal["diagnostic_id"]
            or plan_approval.get("plan_digest") != entry["digest"]):
        raise PermissionError("Exact diagnostic plan approval required.")
    if (fee_approval.get("source") != "human_chat" or fee_approval.get("approved") is not True
            or fee_approval.get("proposal_sha256") != _digest(proposal)):
        raise PermissionError("Exact USD 0.03 reservation and request approval required.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()

    def read(name):
        return json.loads((directory / (name + ".json")).read_text(encoding="utf-8"))

    source, previous = read("binding"), read("retest-review-proposal")
    settings = load_cli_settings(cwd=Path(__file__).resolve().parents[1])
    config = assessment_config(settings.config, previous["budget_preview"]["ledger"], LIMITS)
    authority = RecoveryBudget(config, source["workspace"])
    host = AcceptanceHost(source["workspace"], directory, approve=lambda preview: False)
    if args.action == "prepare":
        host._fresh("transport-probe-preparation")
        before = authority.path.read_bytes()
        identifier = str(uuid4())
        document = probe_plan()
        task = {"workspace": source["workspace"], "role": {"model": config.model_name,
            "budget": {"max_model_turns": 1}}, "assessment": {"diagnostic_id": identifier,
            "plan_digest": plan_digest(document), "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "model_timeout_seconds": 120.0}}
        attempt = {"attempt_id": str(uuid4()), "source_session_id": source["session_id"]}
        preview = authority.preview(attempt, task)
        assert preview["reserve_usd"] == "0.03" and authority.path.read_bytes() == before
        proposal = {"diagnostic_id": identifier, "status": "awaiting_plan_and_fee_approval",
            "plan": {"version": 1, "digest": plan_digest(document), "document": document},
            "prompt": PROMPT, "attempt": attempt, "task": task, "budget_preview": preview,
            "ledger_sha256": hashlib.sha256(before).hexdigest(),
            "is_recovery": False, "is_full_chain_acceptance": False}
        host._save("transport-probe-proposal", proposal)
        print(json.dumps({"diagnostic_id": identifier, "plan_digest": plan_digest(document),
                          "proposal_sha256": _digest(proposal), "reserve_usd": preview["reserve_usd"]}))
        return
    proposal = read("transport-probe-proposal")
    decision = read("transport-probe-approval")
    verify_approval(proposal, read("transport-probe-plan-approval"), decision)
    if (proposal["task"]["workspace"] != source["workspace"]
            or proposal["attempt"]["source_session_id"] != source["session_id"]
            or proposal["task"]["role"]["model"] != config.model_name):
        raise ValueError("Diagnostic binding changed.")
    host._fresh("transport-probe-execution")
    reserve_approved_retry(authority, proposal, decision)
    host._save("transport-probe-budget", {"status": "reserved", "attempt": proposal["attempt"],
                                         "reserve_usd": "0.03"})
    session = ModelSettingsSession(config, settings.config_file, sources=settings.sources)
    model = authority.wrap(session.build_model(), proposal["attempt"], proposal["task"])
    runner = ChatRunner(model=model, workspace=source["workspace"], spec=LIMITS,
                        on_event=lambda event: host._save("transport-probe-latest-event", event))
    turn = runner.ask(PROMPT)
    result = asdict(turn)
    result["diagnostic_id"] = proposal["diagnostic_id"]
    result["expected_answer_received"] = turn.answer is not None and turn.answer.strip() == "OK"
    result["full_chain_accepted"] = False
    host._save("transport-probe-result", result)
    print(json.dumps({"status": turn.status, "error_code": turn.error_code,
                      "expected_answer_received": result["expected_answer_received"]}))


if __name__ == "__main__":
    main()
