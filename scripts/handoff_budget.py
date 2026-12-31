"""Atomically transfer one unused hold to an explicitly approved assessment."""

from copy import deepcopy
import hashlib

from app.core.recovery_budget import _digest


def bind_unused_hold(authority, proposal, decision, old_attempt, old_task, new_task):
    digest = _digest(proposal)
    if (decision.get("source") != "human_chat" or decision.get("approved") is not True
            or decision.get("proposal_sha256") != digest):
        raise PermissionError("Exact human reservation binding approval required.")
    expected = deepcopy(old_task)
    expected["assessment"] = {key: proposal[key] for key in
        ("session_id", "plan_version", "plan_digest", "candidate_commit")}
    if new_task != expected or old_attempt["attempt_id"] != proposal["reservation_attempt_id"]:
        raise ValueError("Assessment binding differs from approved proposal.")
    with authority._transaction(write=True) as ledger:
        if hashlib.sha256(authority.path.read_bytes()).hexdigest() != proposal["ledger_sha256"]:
            raise ValueError("Ledger changed; review a new binding preview.")
        entry = authority._entry(ledger, old_attempt, old_task)
        if (entry["requests"] or entry.get("assessment_binding") is not None
                or entry["reserve_usd"] != proposal["reserve_usd"]
                or entry["run_id"] != proposal["run_id"] or entry["max_requests"] != proposal["max_requests"]):
            raise ValueError("Reservation is used or differs from approved preview.")
        entry["assessment_binding"] = {"proposal_sha256": digest,
            "previous_task_sha256": entry["task_sha256"], **deepcopy(new_task["assessment"])}
        entry["task_sha256"] = _digest(new_task)
    return new_task
