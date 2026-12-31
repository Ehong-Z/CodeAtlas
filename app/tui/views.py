"""Observed views; Pi result/log folding adapted per assets/THIRD_PARTY_NOTICES.txt."""
import json
import math
import re

from app.tui.charts import heatmap, histogram, line_chart, sparkline
from app.tui.diagrams import sequence_diagram
from app.tui.panels import file_panel, git_panel, observed, session_panel, sessions_panel, status_panel
from app.tui.text import cell_width, fit, safe_text, wrap
from app.tui.theme import duration_ms, status_label
from app.agent.usage import render_usage
from app.tui.task_evidence import render_changes, render_tests

COMMANDS = [
    ("/settings", "Edit model connection and credentials"),
    ("/model", "Find and switch model"),
    ("/reasoning", "Reasoning effort"),
    ("/new", "New session"),
    ("/plan", "Read-only plan · show / execute version digest / cancel"),
    ("/tasks", "Tasks · create JSON / show / run version digest / resume version digest / cancel"),
    ("/queue", "Message queue · Edit, remove or continue"),
    ("/memory", "Inspect memory · /memory query"),
    ("/remember", "Save project memory · /remember text"),
    ("/forget", "Remove project memory · /forget #id or full text"),
    ("/skills", "Filter skills by name; choose then enter task"),
    ("/skill", "Select a skill: name task"),
    ("/remember-global", "Save global preferences explicitly"),
    ("/forget-global", "Remove global memory · #id or full text"),
    ("/sessions", "Saved sessions"),
    ("/resume", "Resume saved session"),
    ("/cleanup-container", "Inspect leftover containers; confirmation binds exact container"),
    ("/files", "Browse workspace files"),
    ("/git", "Browse repository changes"),
    ("/run", "Plan, logs, tests, diagnostics and processes"),
    ("/status", "Configuration and observed checks · /status check"),
    ("/help", "Keyboard help and data conventions"),
    ("/exit", "Clean up execution and exit"),
    ("/file", "Preview workspace text · /file path"),
    ("/session", "Inspect session evidence · /session ID"),
    ("/tools", "Tool details · Enter expand"),
    ("/requests", "Inspect model and tool requests"),
    ("/metrics", "Usage and budgets · Enter expand trends"),
    ("/usage", "Confirmed tokens, completeness and costs"),
    ("/changes", "Task baseline and observed file changes"),
    ("/tests", "Test outcomes, selected scope and snapshot freshness"),
    ("/explain", "Explain · Enter choose diagram"),
    ("/resolve", "Conflict patch draft · ours/theirs/base path"),
    ("/approve", "Open approval input"),
    ("/deny", "Deny pending operation"),
    ("/motion", "Toggle activity animation"),
]

EXPLAIN_SECTIONS = [
    ("timeline", "Timeline · Recorded events"),
    ("sequence", "Sequence · Model, tool and approval calls"),
    ("architecture", "Architecture · Modules and file dependencies"),
    ("state", "Operation states · Transition rules"),
    ("flow", "Execution flow · Task and approval rules"),
    ("trace", "Trace · Recorded durations and missing observations"),
]




def pretty(value):
    return safe_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _source(data):
    return observed(data)


def _data(state, name, argument=""):
    return state.views.get(name + (":" + argument if argument else ""))


def _tool_summary(entry, state):
    detail = state.details.get(entry.key, {})
    arguments = _detail_value(detail.get("tool_arguments", {}), "arguments")
    value = ""
    if isinstance(arguments, dict):
        for name in ("path", "target", "query", "command", "paths"):
            item = arguments.get(name)
            if isinstance(item, str):
                value = " ".join(safe_text(item).split())
                break
            if isinstance(item, list) and all(isinstance(path, str) for path in item):
                value = ", ".join(safe_text(path) for path in item)
                break
    return safe_text(entry.text) + (" " + value if value else "")


def transcript(state, width=120):
    rows = ["[Earlier conversation truncated; recent content shown]"] if state.transcript_truncated else []
    for entry in state.entries:
        if entry.role == "tool":
            duration = duration_ms(entry.duration_ms)
            elapsed = f" · {duration:.0f}ms" if duration is not None else ""
            label = _tool_status(entry, state)
            marker = "+" if entry.status in {"ok", "success", "succeeded"} else "·" if entry.status == "running" and state.busy else "!"
            if width < 40:
                label = label.split(" · ", 1)[0]
                elapsed = ""
            suffix = f"  {label}{elapsed}"
            summary = fit(_tool_summary(entry, state), max(1, width - 6 - cell_width(suffix)), pad=False)
            rows.append(f"  {marker} {summary}{suffix}")
            if entry.key in state.expanded:
                rows.extend(_tool_detail(entry, state, max(1, width - 4)))
        else:
            user = entry.role == "user"
            rows.append("")
            for index, line in enumerate(wrap(entry.text, max(1, width - 6)).splitlines()):
                prefix = ("❯ " if user else "● ") if index == 0 else "  "
                rows.append(prefix + line)
    return "\n".join(rows)


def approval_summary(preview):
    operation = preview.get("operation", {})
    action = operation.get("action", "operation")
    impact = "Impact unknown"
    if action == "apply_patch" and isinstance(preview.get("diff"), str):
        files, added, removed = set(), 0, 0
        old, new = 0, 0
        for line in preview["diff"].splitlines():
            if old or new:
                if line.startswith("+"):
                    added, new = added + 1, new - 1
                elif line.startswith("-"):
                    removed, old = removed + 1, old - 1
                elif line.startswith(" "):
                    old, new = old - 1, new - 1
            elif line.startswith("+++ b/"):
                files.add(line[6:])
            else:
                hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
                if hunk:
                    old, new = (int(count) if count is not None else 1 for count in hunk.groups())
        impact = f"{len(files)} files · +{added} −{removed}"
    elif action == "run_command":
        request = operation.get("arguments", {}).get("request", {})
        impact = f"Local command · {request.get('timeout_seconds', 'Unknown')} s · Current user permissions"
    elif action == "run_tests" and isinstance(preview.get("manifest"), dict):
        files = preview["manifest"].get("files")
        if isinstance(files, list):
            impact = f"{len(files)} snapshot files"
    effects = preview.get("effects", {})
    scope = []
    if effects.get("workspace_modified") is True:
        scope.append("Modifies workspace")
    elif effects.get("workspace_modified") is False:
        scope.append("Workspace unchanged")
    if effects.get("execution") == "untrusted_python_tests_in_container":
        scope.append("Tests in container")
    if effects.get("network") == "none":
        scope.append("No network")
    return f"Awaiting approval · {action} · {impact}" + ("\n" + " · ".join(scope) if scope else "")


def approval_view(preview, width):
    # OpenCode EditBody: lead with the operation and diff, keep metadata separate.
    operation = preview.get("operation", {})
    rows = [approval_summary(preview), "Workspace  " + safe_text(operation.get("workspace", "Unknown")), ""]
    if operation.get("action") == "run_command":
        arguments = operation.get("arguments", {})
        request = arguments.get("request", {})
        backend = arguments.get("backend", {})
        rows.extend(["Command", safe_text(request.get("command", "")), "Directory  " + safe_text(request.get("cwd", ".")), "Shell  " + safe_text(backend.get("shell", "")) + " " + safe_text(backend.get("version", "")), "Path  " + safe_text(backend.get("executable", "")), "Local user permissions; network and files outside workspace accessible.", ""])
    diff = preview.get("diff")
    if isinstance(diff, str) and diff:
        files = list(dict.fromkeys(line[6:] for line in diff.splitlines() if line.startswith("+++ b/")))
        if files:
            rows.extend(["Files", *(safe_text(path) for path in files), ""])
        rows.extend(["Unified diff · + added / - removed", safe_text(diff)])
    else:
        rows.append("Diff not provided")
    rows.extend(["", "Policy decision", _detail_text(preview.get("policy_decision", "Unknown")),
                 "Risk  " + safe_text(preview.get("risk", "Unknown"))])
    for key, label in (("manifest", "Execution manifest"), ("effects", "Effects")):
        if key in preview:
            rows.extend(["", label, _detail_text(preview[key])])
    other = {key: value for key, value in preview.items() if key not in {"operation", "diff", "manifest", "effects"}}
    rows.extend(["", "Operation details", _detail_text(operation)])
    if other:
        rows.extend(["", "Additional preview", json.dumps(json.loads(pretty(other)), ensure_ascii=False, indent=2)])
    return wrap("\n".join(rows), width)


def _metrics(state, width):
    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    events = list(state.events)
    rows = ["Run statistics", "Scope: retained session events, not lifetime totals", ""]
    values = []
    for label, kind in (("Model", "model"), ("Tool", "tool")):
        count = sum(e.get("type") == kind + "_started" for e in events)
        durations = [e.get("duration_ms", e.get("elapsed_ms")) for e in events if e.get("type") == kind + "_finished"]
        durations = [value for value in durations if number(value)]
        values.extend(durations)
        duration = f"{len(durations)} duration samples · Mean {sum(durations) / len(durations) / 1000:.2f}s" if durations else "Duration unknown"
        rows.append(f"{label}calls  {count if count else 'Unknown'} · {duration}")
    if not values:
        rows.append("No run records" if not events else "No duration samples")

    # Budgets belong to one task; never carry counters across its start boundary.
    boundary = next((i for i in range(len(events) - 1, -1, -1) if events[i].get("type") in {"turn_started", "run_started"}), None)
    current = events[boundary:] if boundary is not None else events
    if boundary is None:
        turn_id = next((e["turn_id"] for e in reversed(current) if e.get("turn_id")), None)
        current = [e for e in current if e.get("turn_id") == turn_id] if turn_id else []
        if state.last_run and (not turn_id or state.last_run.get("turn_id") == turn_id):
            current = [*current, state.last_run]
    limits: dict = next((e for e in current if e.get("type") == "run_started"), {})
    configured = state.views.get("budgets", {})
    rows.extend(["", "Latest task budget · Recorded usage / limit"])
    for label, used_key, remaining_key, limit_key in (("Model calls", "model_calls", "remaining_model_calls", "max_model_turns"), ("Tool calls", "tool_calls", "remaining_tool_calls", "max_tool_calls"), ("Output chars", "output_chars", "remaining_output_chars", "max_output_chars")):
        maximum = limits.get(limit_key, configured.get(limit_key))
        used = None
        for event in reversed(current):
            value = event.get(used_key)
            if number(value) and not (used_key == "tool_calls" and event.get("type") == "model_finished"):
                used = value
                break
            remaining = event.get(remaining_key)
            if limit_key in limits and number(remaining) and number(maximum) and maximum >= remaining:
                used = maximum - remaining
                break
        usage = f"{used:g}" if used is not None else "Unknown"
        limit = f"{maximum:g}" if number(maximum) else "Unknown"
        percent = f" · {used / maximum:.0%}" if used is not None and number(maximum) and maximum > 0 else ""
        source = " · Configured limit" if limit_key not in limits and number(maximum) else ""
        warning = ""
        if used is not None and number(maximum) and maximum > 0:
            # ccusage limit_status, including its strict 80% warning threshold.
            warning = " · Over budget" if used > maximum else " · Budget warning" if used > maximum * .8 else ""
        rows.append(f"{label}  {usage} / {limit}{percent}{source}{warning}")
        points = [(event.get("turn_duration_ms"), event.get(used_key)) for event in current
                  if not (used_key == "tool_calls" and event.get("type") == "model_finished")]
        points = [(elapsed, count) for elapsed, count in points if number(elapsed) and number(count)]
        if len(points) >= 2 and used is not None:
            elapsed = points[-1][0] - points[0][0]
            consumed = points[-1][1] - points[0][1]
            if elapsed > 0 and consumed > 0 and all(b[0] >= a[0] and b[1] >= a[1] for a, b in zip(points, points[1:])):
                rate = consumed / elapsed * 60000
                if not math.isfinite(rate) or rate <= 0:
                    continue
                rows.append(f"  Observed rate {rate:.1f}/min")
                if state.busy and number(maximum) and maximum > used and limit_key in limits:
                    seconds = (maximum - used) / rate * 60
                    rows.append(f"  Estimated at this rate: {seconds:.0f} s remaining; future calls may vary")
    rows.extend(["", "Enter collapse trends · Esc back" if state.metrics_expanded else "Enter expand trends · Esc back"])
    if not state.metrics_expanded:
        return "\n".join(rows)

    samples = [e for e in events if e.get("type") == "model_sample"]
    rates: list[float | None] = []
    previous: dict[tuple[str | None, str | None], float] = {}
    for sample in samples:
        elapsed = sample.get("duration_ms")
        if number(elapsed):
            key=(sample.get("turn_id"),sample.get("span_id"))
            if key not in previous and rates:
                rates.append(None)
            delta = elapsed - previous.get(key, 0)
            chars=sample.get("delta_chars")
            rate = chars / delta * 1000 if number(chars) and delta > 0 else None
            rates.append(rate if number(rate) else None)
            previous[key] = elapsed
    rows.extend(["", f"Call duration · {len(values)} recorded samples", sparkline(values, max(1, min(60, width - 6))), "", "Visible text rate (chars/s, not tokens/s)", line_chart(rates, max(1, min(55, width - 10))), "", "Duration distribution", histogram(values, max(1, min(35, width - 18))), "", "Workspace activity · Last persisted snapshot"])
    activity = _data(state, "activity") or {}
    if activity.get("status") == "ok":
        rows.append(heatmap(activity.get("events", [])))
    else:
        rows.append("Activity unavailable; expand again to retry.")
    if activity.get("truncated"):
        rows.append("History scan truncated")
    return "\n".join(rows)


def reconciliation_operations(data):
    return [operation for operation in (data or {}).get("operations", [])
            if operation.get("status") in {"unknown", "executing"} and operation.get("operation_id")]


def _reconciliation(state, selected):
    data = _data(state, "reconciliation", state.argument)
    result = _data(state, "reconciliation-result", state.argument)
    rows = ["Reconcile operations · ↑↓ select · Enter inspect · Esc back", "Operations are not replayed; matching snapshots do not prove success.", ""]
    if data is None:
        rows.append("Operation records not loaded." if result else "Loading linked operation sessions...")
    elif data.get("status") != "ok":
        rows.extend(["Operation records unavailable", _source(data), pretty(data.get("error", {}))])
    else:
        rows.append(_source(data))
        operations = reconciliation_operations(data)
        for index, operation in enumerate(operations):
            rows.append(f"{'›' if index == selected else ' '} [{operation['status']}] {safe_text(operation.get('action', 'Operation'))} · {safe_text(operation['operation_id'])}")
        if not operations:
            rows.append("No pending operation in snapshot; other outcomes may still be unknown.")
        if data.get("truncated"):
            rows.append("Operation snapshot truncated; /reconcile session_id operation_id for details")
        if operations:
            operation = operations[min(selected, len(operations) - 1)]
            identifier = operation["operation_id"]
            receipt = next((item for item in reversed(data.get("receipts", [])) if item.get("operation_id") == identifier), None)
            event_ids = {item.get("event_id") for item in data.get("events", []) if item.get("operation_id") == identifier and item.get("event_id")}
            checkpoint = next((item for item in reversed(data.get("checkpoints", [])) if item.get("event_id") in event_ids), None)
            rows.extend(["", "Execution evidence · Current snapshot", "Receipt  " + (pretty(receipt) if receipt else "Absent from current snapshot"),
                         "Operation snapshot  " + (pretty(checkpoint) if checkpoint else "Absent from current snapshot")])
    if result:
        rows.extend(["", "Reconciliation result", f"Operation  {safe_text(result.get('operation_id', 'Unknown'))}",
                     f"Status  {safe_text(result.get('status', 'unknown'))}",
                     f"Workspace check  {safe_text(result.get('workspace_check', 'Unknown'))}",
                     f"Current snapshot hash  {safe_text(result.get('current_snapshot_sha256') or 'Unknown')}",
                     "Operation replay  " + ("Not replayed" if result.get("replayed") is False else "Unknown"),
                     "Outcome remains unknown; protections retained." if result.get("requires_reconciliation") else "Cleanup registered; original outcome unknown. /new starts a session." if result.get("status") == "abandoned" else "Inspection returned; resume still requires safety checks."])
        if result.get("requires_reconciliation") and result.get("operation_id"):
            rows.append("Preview leftover containers: /cleanup-container " + safe_text(state.argument) + " " + safe_text(result["operation_id"]))
    return "\n".join(rows)


def _container_cleanup(state):
    result = _data(state, "container-cleanup", state.argument)
    rows = ["Leftover containers · Exact confirmation before deletion", "Original outcome remains unknown; no replay.", ""]
    if result is None:
        return "\n".join([*rows, "Inspecting registered containers..."])
    rows.append("Status  " + safe_text(result.get("status", "unknown")))
    rows.append("Container status  " + safe_text(result.get("resource_status", "Unverified")))
    resource = result.get("resource")
    if isinstance(resource, dict):
        for field, label in (("container_id", "Full container ID"), ("name", "Container name"), ("image", "Pinned image")):
            rows.append(label + "  " + safe_text(resource.get(field) or "Unknown"))
    if result.get("requires_confirmation") is True and result.get("confirmation"):
        rows.extend(["", "Confirmation command", "/cleanup-container " + safe_text(result.get("session_id", "")) + " " + safe_text(result.get("operation_id", "")) + " " + safe_text(result["confirmation"])])
    if result.get("status") == "abandoned" and result.get("cleanup_confirmed") is True and result.get("requires_reconciliation") is False:
        rows.extend(["", "Cleanup confirmed; original outcome unknown. /new starts a session; new operations need approval."])
    if result.get("next_action") == "reconcile":
        rows.extend(["", "Register cleanup: /reconcile " + safe_text(result.get("session_id", "")) + " " + safe_text(result.get("operation_id", ""))])
    if result.get("error"):
        rows.append(pretty(result["error"]))
    return "\n".join(rows)


def _preview(text, width, *, expanded=False, limit=10, tail=False, hint="Enter expand"):
    # Pi createResultFallback / BashExecutionComponent, counted in terminal cells.
    lines = wrap(text, max(1, width - 4)).split("\n")
    visible = lines if expanded else lines[-limit:] if tail else lines[:limit]
    rows = ["    " + line for line in visible]
    hidden = len(lines) - len(visible)
    if hidden:
        note = f"    … {'previous' if tail else 'next'} {hidden} lines folded · {hint}"
        rows.insert(0, note) if tail else rows.append(note)
    return rows


def _detail_value(event, field):
    value = event.get(field, event.get("text", ""))
    text = safe_text(value) if isinstance(value, str) else pretty(value)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _detail_text(value):
    if isinstance(value, dict):
        return "\n".join(f"{key}  {item if isinstance(item, str) else pretty(item)}" for key, item in value.items()) or "No fields"
    return value if isinstance(value, str) else pretty(value)


def _tool_status(entry, state):
    if entry.status == "running" and not state.busy:
        return "Unknown · No final result recorded"
    return status_label(entry.status)


def _tool_detail(entry, state, width):
    detail = state.details.get(entry.key, {})
    expanded = entry.key in state.expanded
    rows = [f"    Call ID  {entry.key}"] if expanded else []
    for kind, field, label, limit in (("tool_arguments", "arguments", "Arguments", 2), ("tool_result", "result", "Result", 10)):
        if kind not in detail:
            continue
        event = detail[kind]
        value = _detail_value(event, field)
        rows.append("  " + label)
        if kind == "tool_result" and isinstance(value, dict):
            if value.get("exit_code") is not None:
                rows.append(f"    Exit code  {value['exit_code']}")
            error = value.get("error")
            if isinstance(error, dict):
                rows.append(f"    Error  {error.get('code', 'unknown')} · {safe_text(error.get('message', ''))}")
            diagnosis = value.get("diagnosis")
            if isinstance(diagnosis, dict):
                rows.append("    Sandbox diagnosis  " + safe_text(diagnosis.get("category", "unknown")))
                if diagnosis.get("oom_killed") is True:
                    rows.append("    Out of memory  Docker confirmed OOMKilled")
            metrics = value.get("metrics")
            if isinstance(metrics, dict):
                parts = [f"{label} {safe_text(metrics[field])}{unit}" for field, label, unit in (("duration_ms", "Total duration", "ms"), ("containers_created", "Containers", ""), ("docker_commands", "Docker calls", ""), ("snapshot_bytes", "Snapshot", "B")) if field in metrics]
                if parts:
                    rows.append("    " + " · ".join(parts))
        rows.extend(_preview(_detail_text(value), width, expanded=expanded, limit=limit))
        if event.get("truncated") or isinstance(value, dict) and value.get("truncated"):
            rows.append(f"    {label} truncated; expand shows retained content only.")
    if "process_output" in detail:
        rows.append("  Execution logs")
        rows.extend(_preview(detail["process_output"], width, expanded=expanded, limit=20, tail=True))
        if detail.get("process_output_truncated"):
            rows.append("    Earlier logs truncated; last 24000 chars retained.")
        if detail.get("process_finished", {}).get("truncated"):
            rows.append("    Backend logs truncated; expand shows received content only.")
    if "tool_result" not in detail:
        rows.append("    Waiting for tool result." if entry.status == "running" and state.busy else "    Result details unavailable or evicted.")
    return rows


def _tools(state, selected=0, width=116):
    entries = [e for e in state.entries if e.role == "tool"]
    if not entries:
        return "TOOLS\n\nNo tool calls; recorded details appear here."
    rows = ["Tool calls · ↑↓ select · Enter expand/collapse · Esc back", ""]
    if state.transcript_truncated:
        rows.append("Earlier calls truncated; retained records shown.")
    for index, entry in enumerate(entries):
        duration = entry.duration_ms
        elapsed = f" · {duration / 1000:.1f}s" if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0 else ""
        rows.append(f"{'›' if index == selected else ' '} {index + 1:02} {entry.text} · {_tool_status(entry, state)}{elapsed}")
        rows.extend(_tool_detail(entry, state, width))
        rows.append("")
    return "\n".join(rows)


def _run(state, width=116):
    rows = ["Execution history · PgUp/PgDn scroll · Esc back", "",
            "Current  " + ("Awaiting approval" if state.approval else "Running" if state.busy else f"[{state.status}] · No task running")]
    if state.error:
        rows.append("Error  " + state.error)
    rows.extend(["", "Execution logs · /tools for retained details"])
    logs = []
    for key, detail in state.details.items():
        if "process_output" not in detail:
            continue
        name = next((entry.text for entry in state.entries if entry.role == "tool" and entry.key == key), "Managed processes")
        rows.append("  " + name)
        rows.extend(_preview(detail["process_output"], width, expanded=key in state.expanded, limit=20, tail=True, hint="/tools expand"))
        if detail.get("process_output_truncated"):
            rows.append("    Earlier logs truncated; last 24000 chars retained.")
        if detail.get("process_finished", {}).get("truncated"):
            rows.append("    Backend logs truncated; expand shows received content only.")
        logs.append(detail["process_output"])
    if not logs:
        rows.append("  No execution logs")
    rows.extend(["", "Managed processes · Observed records only"])
    starts = [e for e in state.events if e.get("type") == "process_started"]
    for event in starts:
        ended = next((e for e in reversed(state.events) if e.get("type") == "process_finished" and e.get("span_id") and e.get("span_id") == event.get("span_id")), None)
        status = ended.get("status", "unknown") if ended else "No final result recorded"
        exit_code = f" · Exit code {ended['exit_code']}" if ended and ended.get("exit_code") is not None else ""
        rows.append(f"  PID {event.get('pid', 'Unknown')} · {status}{exit_code}")
    if not starts:
        rows.append("  No managed process records")
    rows.extend(["", "Test batches · One per actual call"])
    tests = [e for e in state.entries if e.role == "tool" and e.text == "run_tests"]
    rows.extend(f"  {index + 1:02} run_tests · {_tool_status(entry, state)}" for index, entry in enumerate(tests))
    if not tests:
        rows.append("  No test batches")
    rows.extend(["", "Operation records"])
    operation_events = [e for e in state.events if e.get("operation_id") or e.get("type", "").startswith("approval")]
    for event in operation_events:
        rows.append(f"{event.get('type')}  {event.get('operation_id', '')}  {event.get('status', event.get('decision', ''))}")
    if not operation_events:
        rows.append("No controlled operations")
    diagnostics = [line for log in logs for line in log.splitlines() if re.search(r"(?:^|[ :])(?:warning|error|SyntaxWarning|DeprecationWarning)(?:[ :]|$)", line, re.I)]
    rows.extend(["", "Diagnostics · Extracted from retained logs", "\n".join(diagnostics[-100:]) or "No recognized diagnostics"])
    if len(diagnostics) > 100:
        rows.append("Last 100 diagnostic lines shown.")
    if state.completion_report:
        rows.extend(["", "COMPLETION REPORT · Historical at task completion; /tests refreshes current scope", pretty(state.completion_report)])
    elif state.last_run:
        rows.extend(["", "LAST RUN · Persisted summary; full completion report unavailable", pretty(state.last_run)])
    if "conflict-draft" in state.views:
        rows.extend(["", "CONFLICT DRAFT / RESULT", pretty(state.views["conflict-draft"])])
    return "\n".join(rows)


def _explain(state, section, width, height=40):
    events = list(state.events)
    if section == "architecture":
        return state.architecture.render(_data(state, "architecture"), max(1, width - 4), height)
    if section == "state":
        from app.agent.persistence import _TRANSITIONS
        labels = {"proposed": "Proposed", "approved": "Approved", "executing": "Executing", "succeeded": "Succeeded",
            "failed": "Failed", "cancelled": "Cancelled", "unknown": "Unknown"}
        order = {name: index for index, name in enumerate(labels)}

        def ordering(status):
            return order.get(status, len(order)), status

        rows = ["Operation states · Transition rules", "Allowed transitions are shown below.", ""]
        terminals: set[str] = set()
        for source in sorted(_TRANSITIONS, key=ordering):
            targets = _TRANSITIONS[source]
            if not targets:
                continue
            destinations = " / ".join(labels.get(target, target) for target in sorted(targets, key=ordering))
            if width < 60:
                rows.extend([labels.get(source, source),
                    "  → " + wrap(destinations, max(1, width - 8)).replace("\n", "\n    ")])
            else:
                rows.append(labels.get(source, source) + "  → " + destinations)
            terminals.update(target for target in targets if not _TRANSITIONS.get(target))
        rows.extend(["", "Terminal states: " + " / ".join(labels.get(target, target) for target in sorted(terminals, key=ordering)) + ".",
            "Unknown outcomes need reconciliation; cancellation does not undo side effects.", "", "Recorded evidence: /tools or /session ID"])
        return "\n".join(rows)
    if section == "flow":
        return "EXECUTION FLOW\n\nTask -> Model -> Read-only tools -> Answer\nControlled proposal -> Preview -> Deny or exact approval\nApproval -> Snapshot check -> Execute -> Receipt\nUnknown outcome -> Reconcile\n\nResume does not replay operations or restore old approvals."

    if section == "trace":
        spans = [e for e in events if e.get("span_id") and e.get("type", "").endswith("finished")]
        rows = ["TRACE SPANS · Recorded spans; no end does not imply completion", ""]
        started = {e.get("span_id"): e for e in events if e.get("type", "").endswith("started")}
        known = [e for e in spans if isinstance(e.get("duration_ms"), (int, float))]
        columns=max(1,min(45,width-8))
        maximum = max([e.get("turn_duration_ms",e["duration_ms"]) for e in known] or [1]) or 1
        previous_turn=None
        for event in known:
            start = started.get(event["span_id"], {})
            if event.get("turn_id") != previous_turn:
                rows.append("turn "+str(event.get("turn_id", "Unknown")))
                previous_turn=event.get("turn_id")
            offset = start.get("turn_duration_ms")
            if not isinstance(offset,(int,float)):
                end=event.get("turn_duration_ms")
                offset=max(0,end-event["duration_ms"]) if isinstance(end,(int,float)) else None
            rows.append(f"{event.get('tool_name', event.get('type', 'span'))} {event['duration_ms']:.0f}ms")
            if offset is None:
                rows.append("  Start unknown; position not inferred")
            else:
                left=min(columns-1,round(offset/maximum*columns))
                length=min(columns-left,max(1,round(event["duration_ms"]/maximum*columns)))
                rows.append("  |" + " "*left + "#"*length + f"  +{offset:.0f}ms")
            rows.append(f"  span {event['span_id']} · parent {event.get('parent_span_id', 'root')}")
        finished = {e.get("span_id") for e in spans}
        for span_id, start in started.items():
            if span_id not in finished:
                rows.append(f"{start.get('tool_name', start.get('type'))} · End missing / Unknown outcome · {span_id}")
        if not started:
            rows.append("No recorded spans")
        return "\n".join(rows)
    if section == "sequence":
        rows = ["SEQUENCE · Observed calls", ""]
        mapping = {"turn_started": ("YOU", "RUNNER"), "model_started": ("RUNNER", "MODEL"), "model_finished": ("MODEL", "RUNNER"),
                   "tool_started": ("RUNNER", "TOOL"), "tool_finished": ("TOOL", "RUNNER"),
                   "approval_required": ("GATE", "YOU"), "approval_decided": ("YOU", "GATE")}
        observed_events = [event for event in events if event.get("type") in mapping]
        if len(observed_events) > 120:
            rows.append("Last 120 recorded calls shown.")
        messages = [(*mapping[event["type"]], event["type"] + " " + safe_text(event.get("tool_name", event.get("decision", event.get("status", "")))))
                    for event in observed_events[-120:]]
        rows.append(sequence_diagram(messages, max(1, width - 4)))
        return "\n".join(rows)
    rows = ["TIMELINE · Recorded events", ""]
    for event in events:
        if event.get("type") == "model_sample":
            continue
        rows.append(f"{event.get('timestamp', 'Time unknown')}  {event.get('type')}  {event.get('status', '')} {event.get('tool_name', '')}")
    return "\n".join(rows) if events else "TIMELINE\n\nNo recorded events"


def render_view(name, state, width=120, height=40, *, selected=0, file_query=""):
    if name == "chat":
        text = transcript(state, max(1, width - 4))
    elif name == "help":
        text = "CODEATLAS · Enter a task\n\n" + "\n".join(f"{command:16} {description}" for command, description in COMMANDS)
        text += "\n\nEnter send / queue · Alt+Enter newline · Ctrl+P commands · Tab focus\nCtrl+O expand/collapse tool output · Arrow keys select\nQueue (/queue): Enter edit · Delete remove · Ctrl+R continue\nPgUp/PgDn scroll · End follow · Esc back / interrupt in task input\nCtrl+C cancel or clear draft · Ctrl+C again exits safely"

    elif name == "tasks":
        batch = state.task_batch or {}
        rows = ["Tasks · Latest session state", ""]
        for identifier, record in batch.get("tasks", {}).items():
            task = record["task"]
            metrics = record.get("metrics", {})
            known = "" if metrics.get("complete") else " · Reported usage only; total unknown"
            rows.extend([f"{identifier} · {task['role']['name']} · {status_label(record['status'])}",
                         "Goal  " + task["goal"],
                         "Dependencies  " + (", ".join(task["depends_on"]) or "None"),
                         "Workspace  " + task["workspace"],
                         "Candidate  " + (record.get("candidate_commit") or task.get("candidate_commit") or "Not created"),
                         f"Tokens  Input {metrics.get('input_tokens', 0)} / Output {metrics.get('output_tokens', 0)} / Cached {metrics.get('cached_input_tokens', 0)}" + known,
                         f"Duration  Model {metrics.get('model_ms', 0):g} ms / Tool approval {metrics.get('approval_wait_ms', 0):g} ms",
                         "Usage  " + pretty(record["usage"]) + ("" if record["usage_known"] else " · Unknown; budget reservation retained"), ""])
        if not batch.get("tasks"):
            rows.append("No tasks. /tasks create <TaskSpec JSON array>.")
        rows.extend(["/tasks cancel stops batch; /tasks resume <version> <digest> after restoring session.",
                     "Resume runs pending tasks only; started tasks are not replayed."])
        text = "\n".join(rows)
    elif name == "queue":
        rows = [f"Queued {len(state.pending_messages)} · Unsent content stays in this process only", ""]
        if state.queue_paused:
            rows.extend(["Paused · " + state.queue_paused, ""])
        for index, item in enumerate(state.pending_messages):
            rows.append(("› " if index == selected else "  ") + "Unsent · " + item["text"].replace("\n", " ↵ "))
        if not state.pending_messages:
            rows.append("No queued messages.")
        rows.extend(["", "↑↓ select · Enter edit · Delete remove · Ctrl+R continue · Esc back"])
        text = "\n".join(rows)
    elif name == "tools":
        text = _tools(state, selected, max(1, width - 4))
    elif name == "run":
        text = _run(state, max(1, width - 4))
    elif name == "metrics":
        text = _metrics(state, width)
    elif name == "usage":
        data = _data(state, name, state.argument) or {}
        text = render_usage([*data.get("records", []), *state.usage_records.values()], task_id=state.task_id or data.get("task_id"),
                            pricing=data.get("pricing"), truncated=data.get("truncated", True))
    elif name == "changes":
        text = render_changes(_data(state, name))
    elif name == "tests":
        text = render_tests(_data(state, name))
    elif name == "reconciliation":
        text = _reconciliation(state, selected)
    elif name == "container-cleanup":
        text = _container_cleanup(state)
    elif name == "requests":
        rows = ["API REQUESTS · Redacted metadata; body not retained", ""]
        for key, detail in state.details.items():
            if "model_request" in detail:
                rows.extend([key, pretty(detail["model_request"]), ""])
            if "tool_arguments" in detail:
                rows.extend([key, safe_text(detail["tool_arguments"].get("text", "")), ""])
        text = "\n".join(rows) if len(rows) > 2 else "API REQUEST INSPECTOR\n\nNo requests; endpoint configuration does not prove connectivity."
    elif name == "explain":
        text = _explain(state, state.argument or "timeline", width, height)
    elif name == "git":
        text=git_panel(_data(state,name,state.argument or "status"), (state.argument or "status").partition(" ")[0], width)
    elif name in {"files","file"}:
        text=file_panel(_data(state,name,state.argument),selected=selected,preview=name=="file",query=file_query)
    elif name == "sessions":
        text=sessions_panel(_data(state,name,state.argument),selected=selected,width=max(1,width-4))
    elif name == "session":
        text=session_panel(_data(state,name,state.argument))
    elif name == "status":
        text=status_panel(_data(state,name,state.argument),state)
    else:
        key = name + (":" + state.argument if state.argument else "")
        data = state.views.get(key)
        rows = [name.upper(), ""]
        rows.append(_source(data))
        rows.append(pretty(data) if data is not None else "Loading; recorded snapshots only while running.")
        text = "\n".join(rows)
    return wrap(text, max(1, width - 4))
