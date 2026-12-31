"""Human-readable progress rendering for the interactive CLI.

The renderer is deliberately separate from the JSONL contract.  It consumes
the same event dictionaries that are written to stdout and, when attached to
a TTY, writes a compact one-line summary to stderr.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import TextIO


_EVENT_NAMES = {"approval_preview", "operation_result", "result", "chat_event", "chat_turn"}
_MAX_EVENT_CHARS = 6000
_MAX_TOTAL_CHARS = 24000
_MAX_LINE_CHARS = 400
_MAX_DIFF_LINES = 40
_TRUNCATED = "[truncated]"
_PATH_KEYS = (
    ("workspace", "workspace"),
    ("workspace_path", "workspace"),
    ("configuration_file", "config"),
    ("config", "config"),
    ("state_database", "state"),
    ("state_dir", "state"),
    ("state", "state"),
)


def _value(event: Mapping[str, object], *keys: str) -> object:
    for key in keys:
        value = event.get(key)
        if value not in (None, ""):
            return value
    return None


def _safe_text(value: object) -> str:
    escaped = []
    for character in str(value):
        codepoint = ord(character)
        if character == "\r":
            escaped.append("\\r")
        elif character == "\n":
            escaped.append("\\n")
        elif character == "\t":
            escaped.append("\\t")
        elif codepoint < 32 or 127 <= codepoint <= 159:
            escaped.append(f"\\x{codepoint:02x}")
        elif character in {"\u2028", "\u2029", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"}:
            escaped.append(f"\\u{codepoint:04x}")
        else:
            escaped.append(character)
    return "".join(escaped)


def _bounded(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit - len(_TRUNCATED)] + _TRUNCATED


def _operation_id(event: Mapping[str, object]) -> object:
    operation = event.get("operation")
    if isinstance(operation, Mapping):
        value = _value(operation, "operation_id", "id")
        if value is not None:
            return value
    return _value(event, "operation_id")


def _flatten_mapping(value: Mapping[str, object]) -> str:
    parts = []
    for key, item in value.items():
        if item in (None, ""):
            continue
        if isinstance(item, Mapping):
            item = _flatten_mapping(item)
        elif isinstance(item, (list, tuple, set)):
            item = ",".join(str(part) for part in item)
        parts.append(f"{_safe_text(key)}={_safe_text(item)}")
    return " ".join(parts)


def _diff_summary(event: Mapping[str, object]) -> list[str]:
    value = _value(event, "diff_summary", "diff")
    if value is None:
        operation = event.get("operation")
        if isinstance(operation, Mapping):
            value = _value(operation, "diff_summary", "diff")
    if value is None:
        return []
    if isinstance(value, Mapping):
        summary = _flatten_mapping(value)
        return [f"diff={summary}"] if summary else []
    lines = str(value).split("\n")
    if lines[-1] == "":
        lines.pop()
    files = set()
    added = 0
    removed = 0
    for line in lines:
        if line.startswith("+++ ") or line.startswith("--- "):
            path = line[4:].split("\t", 1)[0]
            if path not in {"/dev/null", ""}:
                files.add(path.removeprefix("a/").removeprefix("b/"))
        elif line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    rendered = [f"diff files={len(files)} added={added} removed={removed}"]
    rendered.extend(_bounded(_safe_text(line), _MAX_LINE_CHARS) for line in lines[:_MAX_DIFF_LINES])
    if len(lines) > _MAX_DIFF_LINES:
        rendered.append(_TRUNCATED)
    return rendered


def _paths(event: Mapping[str, object]) -> list[str]:
    operation = event.get("operation")
    nested = operation if isinstance(operation, Mapping) else {}
    paths: list[str] = []
    seen: set[str] = set()
    for source, label in _PATH_KEYS:
        value = event.get(source)
        if value in (None, ""):
            value = nested.get(source)
        if value in (None, ""):
            continue
        path = _safe_text(value)
        item = f"{label}={path}"
        if item not in seen:
            paths.append(item)
            seen.add(item)
    return paths


def _terminal_summary(event: Mapping[str, object]) -> list[str]:
    parts: list[str] = []
    exit_code = _value(event, "cli_exit_code")
    if exit_code is not None:
        parts.append(f"exit={_safe_text(exit_code)}")
    session_id = _value(event, "session_id")
    if session_id is not None:
        parts.append(f"session={_safe_text(session_id)}")
    complete = event.get("is_complete")
    if isinstance(complete, bool):
        parts.append(f"complete={'true' if complete else 'false'}")
    changed_files = event.get("changed_files")
    if isinstance(changed_files, (list, tuple)):
        parts.append(f"changed_files={len(changed_files)}")
    unverified = event.get("unverified")
    if isinstance(unverified, (list, tuple)) and unverified:
        values = ",".join(_safe_text(item) for item in unverified[:8])
        if len(unverified) > 8:
            values += ",..."
        parts.append(f"unverified={values}")
    if event.get("requires_confirmation"):
        parts.append("next=confirm-cleanup")
    elif event.get("requires_reconciliation"):
        parts.append("next=reconcile")
    elif str(event.get("outcome") or "") == "awaiting_approval":
        parts.append("next=approve")
    elif str(event.get("outcome") or "") == "backend_unavailable":
        parts.append("next=backend-check")
    for key in ("exit_code", "tests_run", "cleanup_confirmed"):
        value = event.get(key)
        if value is not None:
            parts.append(f"{key}={_safe_text(value)}")
    diagnosis = event.get("diagnosis")
    if isinstance(diagnosis, Mapping):
        parts.append("diagnosis=" + _safe_text(diagnosis.get("category", "unknown")))
        if diagnosis.get("oom_killed") is True:
            parts.append("oom_killed=true")
    metrics = event.get("metrics")
    if isinstance(metrics, Mapping):
        for key in ("duration_ms", "containers_created", "docker_commands", "snapshot_bytes"):
            if metrics.get(key) is not None:
                parts.append(f"{key}={_safe_text(metrics[key])}")
    return parts


def format_event(event: Mapping[str, object]) -> str:
    """Return a compact human-readable representation of one CLI event."""

    event_type = str(event.get("event_type") or event.get("event") or "")
    if event_type not in _EVENT_NAMES:
        return ""
    status = _value(event, "outcome", "status")
    parts = [event_type]
    if status is not None:
        parts.append(f"status={_safe_text(status)}")
    operation_id = _operation_id(event)
    if operation_id is not None:
        parts.append(f"operation={_safe_text(operation_id)}")
    operation = event.get("operation")
    if isinstance(operation, Mapping):
        kind = _value(operation, "kind", "action", "operation_type", "type")
        if kind is not None:
            parts.append(f"kind={_safe_text(kind)}")
    error = event.get("error")
    if isinstance(error, Mapping):
        code = _value(error, "code")
        message = _value(error, "message")
        if code is not None:
            parts.append(f"error={_safe_text(code)}")
        if message is not None:
            parts.append(f"message={_safe_text(message)}")
    answer = _value(event, "answer")
    if answer is not None:
        parts.append(f"answer={_bounded(_safe_text(answer), 1000)}")
    text_value = _value(event, "text")
    if text_value is not None:
        parts.append(f"text={_bounded(_safe_text(text_value), 1000)}")
    if event_type == "chat_event":
        event_name = _value(event, "type")
        if event_name is not None:
            parts.append(f"event={_safe_text(event_name)}")
        tool_name = _value(event, "tool_name")
        if tool_name is not None:
            parts.append(f"tool={_safe_text(tool_name)}")
        call_id = _value(event, "call_id")
        if call_id is not None:
            parts.append(f"call={_safe_text(call_id)}")
        argument_keys = event.get("argument_keys")
        if isinstance(argument_keys, (list, tuple)):
            parts.append(f"args={_safe_text(','.join(str(item) for item in argument_keys))}")
        error_code = _value(event, "error_code")
        if error_code is not None:
            parts.append(f"error={_safe_text(error_code)}")
        elapsed = _value(event, "elapsed_ms")
        if elapsed is not None:
            parts.append(f"elapsed_ms={_safe_text(elapsed)}")
        result_chars = _value(event, "result_chars")
        if result_chars is not None:
            parts.append(f"result_chars={_safe_text(result_chars)}")
        for budget in ("remaining_model_calls", "remaining_tool_calls", "remaining_output_chars"):
            if event.get(budget) is not None:
                parts.append(f"{budget}={_safe_text(event[budget])}")
    parts.extend(_paths(event))
    parts.extend(_terminal_summary(event))
    lines = [_bounded(" ".join(parts), _MAX_EVENT_CHARS)]
    resource = event.get("resource")
    if isinstance(resource, Mapping):
        for key in ("container_id", "name", "image"):
            if resource.get(key):
                lines.append(f"{key}={_safe_text(resource[key])}")
    if event.get("requires_confirmation") and event.get("confirmation"):
        lines.append("Confirm in the same workspace and state directory: --cleanup-container " + _safe_text(event.get("session_id", "")) + " " + _safe_text(event.get("operation_id", "")) + " --confirm-cleanup " + _safe_text(event["confirmation"]))
    if event.get("status") == "abandoned" and event.get("cleanup_confirmed") is True and event.get("requires_reconciliation") is False:
        lines.append("Container cleanup confirmed; original outcome remains unknown. New requests require fresh approval.")
    if event.get("next_action") == "reconcile":
        lines.append("Record completed cleanup: --reconcile " + _safe_text(event.get("session_id", "")) + " " + _safe_text(event.get("operation_id", "")))
    cleanup_arguments = event.get("cleanup_preview_arguments")
    if isinstance(cleanup_arguments, (list, tuple)):
        lines.append("Preview leftover containers: " + " ".join(_safe_text(argument) for argument in cleanup_arguments))
    lines.extend(_diff_summary(event))
    return _bounded("\n".join(lines), _MAX_EVENT_CHARS)


class ProgressRenderer:
    """Render CLI events to stderr only when the stream is interactive."""

    def __init__(self, stream: TextIO | None = None, *, is_tty: bool | None = None):
        self.stream = stream if stream is not None else sys.stderr
        try:
            self.is_tty = bool(self.stream.isatty()) if is_tty is None else bool(is_tty)
        except (OSError, ValueError):
            self.is_tty = False
        self.total_chars = 0

    def render(self, event: Mapping[str, object]) -> str:
        """Render *event* and return the rendered text; remain silent off TTY."""

        if not self.is_tty:
            return ""
        rendered = format_event(event)
        if rendered:
            remaining = _MAX_TOTAL_CHARS - self.total_chars
            if remaining <= len(_TRUNCATED) + 1:
                self.is_tty = False
                return ""
            rendered = _bounded(rendered, remaining - 1)
            try:
                print(rendered, file=self.stream, flush=True)
            except (OSError, ValueError):
                self.is_tty = False
                return ""
            self.total_chars += len(rendered) + 1
        return rendered


__all__ = ["ProgressRenderer", "format_event"]
