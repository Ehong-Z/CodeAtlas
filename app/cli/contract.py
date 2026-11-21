from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import sys
from typing import cast
from uuid import uuid4


SCHEMA_VERSION = "1"
CONTRACT_NAME = "codeatlas-cli/v1"
APPROVAL_EXIT_CODE = 3
COMMANDS = ("check", "demo", "chat", "sessions", "list_files", "read_file", "search_text", "git_status", "git_diff", "rules", "backend_check", "run_tests", "patch", "inspect", "resume", "reconcile")
EXIT_CODES = {"0": "command_completed", "1": "incomplete_or_runtime_stop", "2": "arguments_configuration_or_persistence_error", "3": "awaiting_approval"}
_output: ContextVar[CliOutput | None] = ContextVar("cli_output", default=None)


def canonical_outcome(payload, command):
    status = payload.get("status")
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if status == "conflict":
        return "conflict"
    if status == "unknown" or payload.get("requires_reconciliation"):
        return "unknown"
    if status == "invalid_configuration":
        return "invalid_configuration"
    if code in {"invalid_arguments", "invalid_patch", "invalid_paths", "state_dir_required", "patch_rejected", "execution_rejected"}:
        return "invalid_arguments"
    if status in {"budget_exhausted", "repair_exhausted"} or code in {"timeout", "output_limit", "operation_budget_exhausted", "output_budget_exhausted", "tool_budget_exhausted", "repair_budget_exhausted", "patch_budget_exhausted", "diff_budget_exhausted", "file_limit", "byte_limit", "scan_limit", "depth_limit", "manifest_limit"}:
        return "budget_exhausted"
    if status in {"ok", "ready", "succeeded", "completed", "reconciled"}:
        return "completed"
    if status in {"preview", "awaiting_approval"}:
        return "awaiting_approval"
    if status in {"incomplete", "truncated"}:
        return "incomplete"
    if status in {"denied", "cancelled"}:
        return status
    if status == "backend_unavailable":
        return "backend_unavailable"
    if status == "unavailable":
        return "backend_unavailable" if command in {"backend_check", "run_tests"} or payload.get("execution_enabled") is False or payload.get("error", {}).get("code") in {"isolation_unavailable", "docker_unavailable"} else "incomplete"
    return "failed"


def result_exit_code(payload, command, *, outcome=None):
    error = payload.get("error")
    if isinstance(error, dict) and error.get("code") == "persistence_error":
        return 2
    state = outcome or canonical_outcome(payload, command)
    if state == "completed":
        return 0
    if state == "awaiting_approval":
        return APPROVAL_EXIT_CODE
    if state in {"invalid_arguments", "invalid_configuration"}:
        return 2
    return 1


def build_event(payload, *, command, invocation_id, sequence, event_type="event", session_id=None, outcome=None, cli_exit_code=None, event_id=None, timestamp=None):
    result = dict(payload)
    if session_id is not None:
        result["session_id"] = session_id
    return {
        **result,
        "schema_version": SCHEMA_VERSION,
        "contract": CONTRACT_NAME,
        "command": command,
        "outcome": outcome or canonical_outcome(result, command),
        "event_type": event_type,
        "event": event_type,
        "event_id": event_id or str(uuid4()),
        "invocation_id": invocation_id,
        "sequence": sequence,
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "terminal": event_type == "result",
        "cli_exit_code": cli_exit_code,
    }


class CliOutput:
    def __init__(self, renderer=None):
        self.invocation_id = str(uuid4())
        self.sequence = 0
        self.command = "invalid"
        self.pending: tuple[dict[str, object], str, int | None] | None = None
        self.renderer = renderer
        self.human_context = {}

    def set_human_context(self, **context):
        self.human_context = {key: value for key, value in context.items() if value not in (None, "")}

    def emit(self, payload, *, cli_exit_code=None, event_type="result", session_id=None, outcome=None):
        result = dict(payload)
        if session_id is not None:
            result["session_id"] = session_id
        state = outcome or canonical_outcome(result, self.command)
        if event_type == "result":
            self.pending = (result, state, cli_exit_code)
            return result
        return self.write(result, state, event_type, None)

    def write(self, payload, outcome, event_type, cli_exit_code):
        result = build_event(payload, command=self.command, invocation_id=self.invocation_id, sequence=self.sequence, outcome=outcome, event_type=event_type, cli_exit_code=cli_exit_code)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False), file=sys.stdout, flush=True)
        if self.renderer is not None:
            try:
                self.renderer.render({**self.human_context, **result})
            except (OSError, ValueError):
                self.renderer.is_tty = False
        self.sequence += 1
        return result

    def finish(self, cli_exit_code):
        payload, outcome, _ = cast(tuple[dict[str, object], str, int | None], self.pending)
        return self.write(payload, outcome, "result", cli_exit_code)


@contextmanager
def invocation(renderer=None):
    output = CliOutput(renderer=renderer)
    token = _output.set(output)
    try:
        yield output
    finally:
        _output.reset(token)


def emit(payload, *, command, cli_exit_code=None, event_type="result", session_id=None, outcome=None):
    output = _output.get()
    if output is None:
        raise RuntimeError("CLI 输出必须绑定当前调用。")
    return output.emit(payload, cli_exit_code=cli_exit_code, event_type=event_type, session_id=session_id, outcome=outcome)
