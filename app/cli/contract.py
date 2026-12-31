from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import sys
from typing import cast
from uuid import uuid4


from app.core.contract import (
    SCHEMA_VERSION as SCHEMA_VERSION, CONTRACT_NAME as CONTRACT_NAME,
    APPROVAL_EXIT_CODE as APPROVAL_EXIT_CODE, COMMANDS as COMMANDS, EXIT_CODES as EXIT_CODES,
    build_event as build_event, canonical_outcome as canonical_outcome, result_exit_code as result_exit_code,
)


_output: ContextVar[CliOutput | None] = ContextVar("cli_output", default=None)


class CliOutput:
    def __init__(self, renderer=None):
        self.invocation_id = str(uuid4())
        self.sequence = 0
        self.command = "invalid"
        self.pending: tuple[dict[str, object], str, int | None] | None = None
        self.renderer = renderer
        self.human_context = {}
        self.tui = False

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
        if self.tui:
            from app.cli.progress import _safe_text
            from app.models.redaction import redact_value

            error = payload.get("error") or {}
            if not isinstance(error, dict):
                error = {}
            if outcome in {"unknown", "conflict"} or (cli_exit_code and outcome != "cancelled") or error.get("code") not in {None, "cancelled"}:
                message = error.get("message") or "Exit encountered a problem; inspect session records."
                details = " ".join(f"{key}={payload[key]}" for key in ("session_id", "operation_session_id", "operation_id") if payload.get(key))
                print(_safe_text(redact_value(f"{message} [{error.get('code') or outcome}] {details}")), file=sys.stderr, flush=True)
            return None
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
        raise RuntimeError("CLI output must be bound to the current invocation.")
    return output.emit(payload, cli_exit_code=cli_exit_code, event_type=event_type, session_id=session_id, outcome=outcome)
