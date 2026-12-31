"""Run an isolated real-model task through the CLI and explicit human approvals."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.cli import codeatlas  # noqa: E402
from app.models.model import ModelError  # noqa: E402


def save(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def usage_cost(usage):
    """Return supplier-reported token cost; unavailable usage stays unknown."""
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    details = usage.get("prompt_tokens_details") or {}
    cached = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens", 0))
    if any(type(n) is not int or n < 0 for n in (prompt, completion, cached)) or cached > prompt:
        return None
    return (Decimal(prompt - cached) + Decimal(cached) * Decimal("0.02")
            + Decimal(completion) * 4) / 1_000_000


class MeteredModel:
    """Wrap the existing adapter without replacing ChatRunner or tool execution."""

    def __init__(self, model, ledger_path, run_id):
        self.model, self.path, self.run_id = model, ledger_path, run_id

    def complete(self, messages, tools=None, *, max_tokens=None):
        ledger = json.loads(self.path.read_text(encoding="utf-8"))
        if ledger.get("halted"):
            raise ModelError("evaluation_cost_accounting_halted")
        # Reserve all prompt bytes as uncached tokens plus framing allowance.
        # shortcut: supplier-internal tokens are unobservable; halt on reserve overrun.
        prompt_bound = len(json.dumps([messages, tools], ensure_ascii=False).encode("utf-8")) + 4096
        output_limit = min(max_tokens or 2048, 2048)
        reserve = (Decimal(prompt_bound) + Decimal(output_limit) * 4) / 1_000_000
        calls = ledger["calls"]
        total = sum(Decimal(item["charged_usd"]) for item in calls)
        run_total = sum(Decimal(item["charged_usd"]) for item in calls if item["run_id"] == self.run_id)
        if total + reserve > Decimal("6") or run_total + reserve > Decimal("1"):
            raise ModelError("evaluation_usd_budget_exhausted")
        item = {"run_id": self.run_id, "reserve_usd": str(reserve), "charged_usd": str(reserve),
                "usage": None, "status": "reserved", "started_at": datetime.now(timezone.utc).isoformat()}
        calls.append(item)
        save(self.path, ledger)
        try:
            response = self.model.complete(messages, tools, max_tokens=output_limit)
        except BaseException:
            item["status"] = "request_failed_cost_unknown"
            save(self.path, ledger)
            raise
        item["usage"] = response.get("usage")
        cost = usage_cost(item["usage"])
        item["status"] = "usage_reported" if cost is not None else "usage_unavailable"
        item["actual_usd"] = str(cost) if cost is not None else None
        if cost is not None:
            item["charged_usd"] = str(cost)
        if cost is None or cost > reserve:
            ledger["halted"] = True
        save(self.path, ledger)
        return response


def wait_for_approval(path, operation_id, timeout=600):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            decision = json.loads(path.read_text(encoding="utf-8"))
            if (decision.get("operation_id") != operation_id
                    or decision.get("source") != "human_chat"
                    or decision.get("decision") not in {"approve", "deny"}):
                raise ValueError("Invalid human approval record.")
            return decision["decision"] == "approve"
        time.sleep(0.2)
    return None


def can_resume(metadata):
    return metadata.get("status") == "interrupted" or (
        metadata.get("status") == "finished"
        and metadata.get("variant") == "interrupt"
        and (metadata.get("resumed_session") or metadata.get("latest_trace"))
        and (metadata.get("result") or {}).get("error", {}).get("code") in {
            "network_error", "timeout", "approval_conflict"}
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--variant", choices=("direct", "interrupt", "resume", "restart", "continue"), default="direct")
    parser.add_argument("--interrupt-at", choices=("apply_patch", "run_tests"), default="apply_patch")
    parser.add_argument("--docker", required=True)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    directory = args.directory.resolve()
    if directory.is_relative_to(ROOT) or not args.run_id.replace("-", "").isalnum():
        parser.error("Use an external directory and an alphanumeric/hyphen run ID.")
    definitions = json.loads((ROOT / "docs/evaluation-tasks-20261210.json").read_text(encoding="utf-8"))
    task = next((task for task in definitions["tasks"] if task["id"] == args.task), None)
    if task is None:
        parser.error("Unknown task.")
    directory.mkdir(parents=True, exist_ok=True)
    ledger_path = directory / "cost-ledger.json"
    if not ledger_path.exists():
        save(ledger_path, {"currency": "USD", "rate_source": "user supplied 2026-12-10",
                           "rates_per_million": {"input": "1", "output": "4", "cached_input": "0.02"},
                           "single_run_limit": "1", "batch_limit": "6", "calls": []})
    run_dir = directory / args.run_id
    workspace = run_dir / "workspace"
    metadata_path = run_dir / "run.json"
    if args.variant in {"resume", "continue"}:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        eligible = can_resume(metadata) if args.variant == "resume" else metadata.get("status") == "finished"
        if metadata["task"] != task["id"] or not eligible:
            parser.error("Continuation requires the same interrupted or finished task.")
        if args.variant == "resume" and metadata.get("result"):
            metadata.setdefault("resume_attempts", []).append({
                "trace": metadata["latest_trace"], "result": metadata["result"]})
        if args.variant == "continue":
            metadata.setdefault("manual_corrections", []).append({
                "reason": "Supply fixed test arguments after invalid model tool arguments.",
                "previous_result": metadata.get("result")})
    else:
        run_dir.mkdir()
        source = ROOT / task["fixture"]
        shutil.copytree(source, workspace, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        initial = {p.relative_to(workspace).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in workspace.rglob("*") if p.is_file()}
        metadata = {"task": task["id"], "variant": args.variant, "status": "prepared",
                    "interrupt_at": args.interrupt_at,
                    "initial_files": initial, "approvals": [], "started_at": datetime.now(timezone.utc).isoformat()}
    metadata["pid"] = os.getpid()
    save(metadata_path, metadata)
    original_build = codeatlas.build_chat_model

    def build_model(config, **kwargs):
        metadata["model"] = config.model_name
        metadata["protocol"] = config.model_protocol
        save(metadata_path, metadata)
        return MeteredModel(original_build(config, **kwargs), ledger_path, args.run_id)

    def approve(preview, **kwargs):
        operation = preview["operation"]
        operation_id = operation["operation_id"]
        request_path = run_dir / f"approval-{operation_id}.json"
        save(request_path, preview)
        metadata["pending_approval"] = str(request_path)
        metadata["status"] = "awaiting_human_approval"
        save(metadata_path, metadata)
        if (metadata["variant"] == "interrupt" and not metadata.get("interruption_injected")
                and operation["action"] == metadata.get("interrupt_at", "apply_patch")):
            metadata["status"] = "interrupted"
            metadata["interruption_injected"] = True
            save(metadata_path, metadata)
            os._exit(75)
        decision = wait_for_approval(request_path.with_suffix(".decision.json"), operation_id)
        metadata["approvals"].append({"operation_id": operation_id, "approved": decision,
                                      "source": "human_chat", "at": datetime.now(timezone.utc).isoformat()})
        metadata.pop("pending_approval", None)
        save(metadata_path, metadata)
        return decision

    codeatlas.build_chat_model = build_model
    codeatlas.local_approval = approve
    command = ["--workspace", str(workspace), "--state-dir", str(run_dir / "state"),
               "--execution-mode", "docker", "--docker-executable", args.docker,
               "--sandbox-image-id", args.image, "--max-model-turns", "8", "--max-tool-calls", "16",
               "--max-output-chars", "12000", "--model-timeout-seconds", "60"]
    if args.variant in {"resume", "continue"}:
        previous_trace = metadata.get("latest_trace", "interrupt.jsonl" if args.variant == "resume" else f"{metadata['variant']}.jsonl")
        events = [json.loads(line) for line in (run_dir / previous_trace).read_text(encoding="utf-8").splitlines()]
        session = metadata.get("resumed_session") or next(
            event["session_id"] for event in reversed(events) if event.get("session_id"))
        metadata["resumed_session"] = session
        prompt = task["resume_prompt"] if args.variant == "resume" else (
            '继续验证已批准补丁；不再修改文件。提议 run_tests，精确参数为 '
            '{"paths":["app","tests"],"start_directory":"tests","pattern":"test*.py"}。'
            '等待新的独立人工审批，依据真实回执报告结果。')
        command.extend(["--resume", session, "--prompt", prompt])
    else:
        command.extend(["--chat", "--prompt", task["prompt"]])
    trace_path = run_dir / f"{args.variant}.jsonl"
    if trace_path.exists():
        trace_path = run_dir / f"{args.variant}-{time.time_ns()}.jsonl"
    metadata["latest_trace"] = trace_path.name
    save(metadata_path, metadata)
    with trace_path.open("w", encoding="utf-8") as stream, redirect_stdout(stream):
        exit_code = codeatlas.main(command)
    events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    metadata.update(status="finished", exit_code=exit_code, result=events[-1] if events else None)
    metadata["final_files"] = {p.relative_to(workspace).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                               for p in workspace.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    changed = sorted(p for p in metadata["initial_files"].keys() | metadata["final_files"].keys()
                     if metadata["initial_files"].get(p) != metadata["final_files"].get(p))
    metadata["changed_files"] = changed
    metadata["allowed_paths_verified"] = set(changed).issubset(task["allowed_paths"])
    save(metadata_path, metadata)
    print(json.dumps({"run": args.run_id, "exit_code": exit_code, "report": str(metadata_path)}))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
