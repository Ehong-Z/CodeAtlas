"""Shared monochrome tokens and display labels; never change runtime states."""

import math
import os

from prompt_toolkit.styles import Style

from app.tui.text import safe_text


TOKENS = {"text": "#d0d0d0", "strong": "#eeeeee", "title": "#ffffff",
          "muted": "#a6a6a6", "hint": "#8a8a8a", "border": "#444444",
          "selection": "#242424"}
STYLE = Style.from_dict({
    "": "bg:default " + TOKENS["text"], "header": TOKENS["muted"],
    "input": "bg:default " + TOKENS["strong"], "input-rule": TOKENS["border"],
    "hint": TOKENS["hint"], "rule": TOKENS["border"], "title": "bold " + TOKENS["title"],
    "palette": TOKENS["muted"], "palette.selected": "bold #eeeeee bg:#242424",
    "approval": "bold " + TOKENS["title"], "error": "bold " + TOKENS["strong"],
    "scrollbar.background": "#292929", "scrollbar.button": "#888888",
    "text-area.prompt": "bold " + TOKENS["strong"],
    "message.user": TOKENS["text"], "message.assistant": TOKENS["muted"],
    "message.text": TOKENS["strong"],
})

STATUS_LABELS = {
    "pending": "Queued", "queued": "Queued", "running": "Running",
    "executing": "Executing", "proposed": "Proposed", "approved": "Approved",
    "awaiting_approval": "Awaiting approval", "waiting": "Waiting", "blocked": "Blocked",
    "ok": "Done", "success": "Done", "succeeded": "Done", "completed": "Done",
    "failed": "Failed", "error": "Failed", "denied": "Denied", "cancelled": "Cancelled",
    "interrupted": "Interrupted", "unknown": "Unknown", "conflict": "Conflict",
    "incomplete": "Incomplete", "truncated": "Truncated", "partial": "Partial",
    "timeout": "Timed out", "unavailable": "Unavailable", "deferred": "Deferred",
    "budget_exhausted": "Budget exhausted", "repair_exhausted": "Repair limit reached",
}


def status_label(value):
    return STATUS_LABELS.get(value, "Unknown") if isinstance(value, str) else "Unknown"


def duration_ms(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def use_ascii():
    return os.environ.get("CODEATLAS_ASCII", "").lower() in {"1", "true", "yes"}


def chrome(text, ascii_only=False):
    """Fallback for decoration; other characters, including CJK, remain intact."""
    text = safe_text(text)
    if not ascii_only:
        return text
    return text.translate(str.maketrans({
        "❯": ">", "›": ">", "●": "*", "·": ".", "─": "-", "│": "|",
        "└": "+", "├": "+", "┌": "+", "┐": "+", "┘": "+", "┬": "+", "┴": "+",
        "↑": "^", "↓": "v", "←": "<", "→": ">", "↳": ">", "↵": "/",
        "−": "-", "…": "~", "○": "o", "◎": "O",
    }))
