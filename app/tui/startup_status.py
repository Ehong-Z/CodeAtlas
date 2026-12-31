"""Plain startup labels shared by the terminal and read-only design snapshots."""

from app.tui.text import safe_text, fit, cell_width
from app.tui.theme import duration_ms


def _model_fit(model, width):
    text = safe_text(model)
    name, separator, health = text.rpartition(" · ")
    if separator and cell_width(text) > width:
        model_name, effort_separator, effort = name.rpartition(" · ")
        if effort_separator and effort in {"default", "none", "minimal", "low", "medium", "high", "xhigh"}:
            suffix = effort + separator + health
            if cell_width(suffix) <= width:
                available = width - cell_width(suffix) - 3
                return (fit(model_name, available, pad=False) + separator if available > 0 else "") + suffix
        if cell_width(health) >= width:
            return fit(health, width, pad=False)
        return fit(name, max(0, width - cell_width(health) - 3), pad=False) + separator + health
    return fit(text, width, pad=False)


def footer_line(workspace, model, width, *, branch=None, status=None, elapsed=None, usage=None):
    if status is not None:
        outcome = safe_text(status)
        if duration_ms(elapsed) is not None:
            outcome += f" {elapsed:.1f}s"
        if width < 72:
            outcome = fit(outcome, width // 2, pad=False)
            remaining = max(0, width - cell_width(outcome) - 3)
            return fit(outcome + " | " + safe_text(model), width, pad=False) if remaining else outcome
        outcome = fit(outcome, width // 3, pad=False)
        context = safe_text(usage) if usage and width >= 100 else "Ctx Unknown"
        remaining = max(0, width - cell_width(outcome) - cell_width(context) - 12)
        path_width, branch_width = remaining // 3, remaining // 4
        model_width = remaining - path_width - branch_width
        fields = [fit(workspace, path_width, pad=False), fit(branch or "Unknown", branch_width, pad=False),
                  _model_fit(model, model_width), context, outcome]
        return fit(" | ".join(fields), width, pad=False)
    width = max(0, width - 2)
    model = safe_text(model).split("\n", 1)[0]
    model_width = max(1, width // 2)
    if cell_width(model) > model_width:
        name, separator, status = model.rpartition(" · ")
        suffix = separator + status if separator and cell_width(separator + status) < model_width else ""
        model = fit(name if suffix else model, model_width - cell_width(suffix) - 1, pad=False) + "…" + suffix
    path_width = max(0, width - cell_width(model) - 2)
    path = safe_text(workspace).split("\n", 1)[0]
    if cell_width(path) > path_width:
        path = fit(path, path_width - 1, pad=False) + "…" if path_width else ""
    line = path + " " * max(0, width - cell_width(path) - cell_width(model)) + model
    return fit(" " + line, width + 2)


def startup_labels(*, model_name=None, model_configured=False, model_status=None,
                   session_status=None, backend=None):
    """Describe observations without promoting configuration into a health check."""
    model_states = {"running": "Requesting", "success": "Responded", "error": "Request failed", "failed": "Request failed",
                    "cancelled": "Request cancelled", "unknown": "Unknown"}
    if model_status in model_states:
        model = model_states[model_status]
        if model_name:
            model = safe_text(model_name) + " · " + model
    elif model_configured:
        model = (safe_text(model_name) + " · " if model_name else "") + "Unverified"
    else:
        model = "Not configured"
    session = {"not_started": "Not started", "initializing": "Initializing", "memory": "Memory only",
               "saved": "Saved", "error": "Initialization failed", "save_failed": "Save failed"}.get(session_status, "Unverified")
    backend = backend if isinstance(backend, dict) else {}
    identity = backend.get("identity") or backend.get("backend") or {}
    identity = identity if isinstance(identity, dict) else {}
    name = identity.get("name")
    if name == "unavailable":
        execution = "Unavailable · Not configured"
    elif backend.get("checked") is not True:
        execution = "Unverified"
    else:
        status = backend.get("status")
        if status == "ready" and backend.get("execution_enabled") is True:
            execution = "Available"
        else:
            execution = {"unavailable": "Unavailable", "failed": "Unavailable", "cancelled": "Probe cancelled",
                         "unknown": "Outcome unknown"}.get(status, "Unknown")
        error = backend.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        reason = {"docker_not_installed": "Not installed", "isolation_unavailable": "Not configured",
                  "powershell7_not_installed": "PowerShell 7 not installed", "shell_probe_failed": "Shell probe failed", "shell_unavailable": "Shell unavailable",
                  "backend_unavailable": "Not configured", "backend_check_failed": "Probe failed"}.get(code or "")
        if reason:
            execution += " · " + reason
        if name == "local":
            label = "Local " + safe_text(identity.get("shell") or "Shell")
            if identity.get("version"):
                label += " " + safe_text(identity["version"])
            execution = label + " · " + execution
            if status == "ready":
                execution += " · Per-operation approval"
        elif name:
            execution = ("Docker" if name == "docker-linux-v1" else safe_text(name)) + " · " + execution
    return {"model": model, "session": session, "execution": execution}
