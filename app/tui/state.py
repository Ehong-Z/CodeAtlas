from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import time

from app.tui.text import safe_text
from app.tui.architecture import ArchitectureBrowser


_CONFIG_VIEWS = frozenset({"model_name", "model_configured", "persistence", "budgets"})
_MAX_ENTRIES = 600
_MAX_ENTRY_CHARS = 1024 * 1024


class ViewCache(OrderedDict):
    """Keep recently used inspection snapshots beside persistent UI config."""
    last_evicted = False

    def __getitem__(self, key):
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        self.last_evicted = False
        while sum(item not in _CONFIG_VIEWS for item in self) > 32:
            oldest = next(item for item in self if item not in _CONFIG_VIEWS)
            del self[oldest]
            self.last_evicted = True


def _run_summary(event):
    keys = ("turn_id", "status", "timestamp", "created_at", "error_code", "model_calls", "tool_calls", "repair_attempts", "visible_chars", "output_chars", "turn_duration_ms")
    return {key: event[key] for key in keys if key in event}


def _event_timestamp(event):
    if isinstance(event.get("timestamp"), str):
        return event["timestamp"]
    created = event.get("created_at")
    if type(created) in (int, float) and math.isfinite(created):
        try:
            return datetime.fromtimestamp(created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            pass
    return "Unknown"


@dataclass
class Entry:
    role: str
    text: str
    key: str = ""
    status: str = ""
    duration_ms: float | None = None


@dataclass
class TerminalState:
    entries: list[Entry] = field(default_factory=list)
    events: deque = field(default_factory=lambda: deque(maxlen=4000))
    details: OrderedDict = field(default_factory=OrderedDict)
    views: ViewCache = field(default_factory=ViewCache)
    transcript_truncated: bool = False
    busy: bool = False
    busy_started_at: float | None = None
    welcome: bool = True
    turns: int = 0
    session_id: str | None = None
    model_status: str | None = None
    session_status: str = "initializing"
    backend_status: dict | None = None
    operation_session_id: str | None = None
    status: str = "incomplete"
    error: str = ""
    notice: str = ""
    view: str = "chat"
    argument: str = ""
    approval: dict | None = None
    completion_report: dict | None = None
    task_batch: dict | None = None
    last_run: dict | None = None
    task_id: str | None = None
    usage_records: OrderedDict = field(default_factory=OrderedDict)
    animate: bool = True
    closing: bool = False
    follow: bool = True
    expanded: set = field(default_factory=set)
    metrics_expanded: bool = False
    pending_messages: list[dict[str, str]] = field(default_factory=list)
    queue_paused: str = ""
    _assistant: Entry | None = None
    architecture: ArchitectureBrowser = field(default_factory=ArchitectureBrowser)

    def __post_init__(self):
        if not isinstance(self.views, ViewCache):
            self.views = ViewCache(self.views)

    def _trim_entries(self):
        total = sum(len(entry.text) for entry in self.entries)
        removed = 0
        while len(self.entries) - removed > _MAX_ENTRIES or total > _MAX_ENTRY_CHARS and len(self.entries) - removed > 1:
            total -= len(self.entries[removed].text)
            removed += 1
        shortened = False
        if removed:
            del self.entries[:removed]
            shortened = True
        if self.entries and total > _MAX_ENTRY_CHARS:
            self.entries[0].text = self.entries[0].text[-_MAX_ENTRY_CHARS:]
            shortened = True
        if shortened:
            self.transcript_truncated = True
            self.notice = "Conversation truncated; recent content retained"
            self.expanded.intersection_update(entry.key for entry in self.entries if entry.key)
            if self._assistant is not None and not any(entry is self._assistant for entry in self.entries):
                self._assistant = None

    def apply(self, event):
        event = {**event, "timestamp": _event_timestamp(event)}
        kind = event.get("type", "")
        if "usage_observation" in event:
            from app.agent.usage import checked_observation
            try:
                observation = checked_observation(event["usage_observation"])
                identifier = observation["request_id"]
                previous = self.usage_records.get(identifier)
                if previous is None or previous["status"] == "running":
                    self.usage_records[identifier] = observation
                while len(self.usage_records) > 1000:
                    self.usage_records.popitem(last=False)
                self.task_id = observation["task_id"]
            except ValueError:
                pass
        if kind == "queue_updated":
            self.pending_messages = event["messages"]
            self.queue_paused = event.get("paused", "")
            return
        if kind == "turn_started":
            self.task_id = event.get("task_id")
            for key in list(self.views):
                if key.partition(":")[0] in {"usage", "changes", "tests"}:
                    self.views.pop(key, None)
            self.busy, self.welcome, self.error = True, False, ""
            self.busy_started_at, self.notice = time.monotonic(), ""
            self.entries.append(Entry("user", safe_text(event["prompt"])))
            self._assistant = None
        elif kind == "model_started":
            self.model_status = "running"
            self._assistant = None
        elif kind == "model_finished":
            self.model_status = event.get("status")
        elif kind == "model_delta":
            if self._assistant is None:
                self._assistant = Entry("assistant", "")
                self.entries.append(self._assistant)
            self._assistant.text += safe_text(event.get("text", ""))
        elif kind == "tool_started":
            key = event.get("call_id", "")
            if not any(entry.key == key and entry.role == "tool" for entry in self.entries):
                self.entries.append(Entry("tool", safe_text(event.get("tool_name", "tool")), key, "running"))
        elif kind == "tool_finished":
            for entry in reversed(self.entries):
                if entry.role == "tool" and entry.key == event.get("call_id"):
                    entry.status = event.get("status", "unknown")
                    entry.duration_ms = event.get("duration_ms", event.get("elapsed_ms"))
                    break
        elif kind in {"tool_arguments", "tool_result", "model_request", "process_started", "process_output", "process_finished"}:
            key = event.get("call_id") or event.get("span_id") or kind
            detail = self.details.setdefault(key, {})
            if kind == "process_output":
                output = detail.get("process_output", "") + safe_text(event.get("text", ""))
                detail["process_output"] = output[-24000:]
                if len(output) > 24000:
                    detail["process_output_truncated"] = True
            else:
                detail[kind] = dict(event)
            self.details.move_to_end(key)
            while len(self.details) > 200:
                self.details.popitem(last=False)
        elif kind == "approval":
            self.approval = event["preview"]
            self.notice = "Awaiting approval: inspect the full proposal, then type approve and the full operation ID"
        elif kind == "approval_closed":
            self.approval = None
            if self.notice == "Awaiting approval: inspect the full proposal, then type approve and the full operation ID":
                self.notice = ""
        elif kind == "approval_response":
            rejected = event.get("decision") == "denied"
            self.notice = "Operation denied" if rejected else "Approval submitted; waiting for execution result"
            reason = safe_text(event.get("reason", ""))
            if rejected:
                self.entries.append(Entry("assistant", "Operation denied" + (": " + reason if reason else ".")))
        elif kind == "run_finished":
            self.last_run = _run_summary(event)
            self.views.pop("activity", None)
        elif kind == "turn_completed":
            self.busy = False
            self.busy_started_at = None
            self.turns = event.get("turns", self.turns + 1)
            self.status = event.get("status", "unknown")
            self.session_id = event.get("session_id", self.session_id)
            self.operation_session_id = event.get("operation_session_id", self.operation_session_id)
            self.error = safe_text(event.get("error_code", ""))
            self.completion_report = event.get("completion_report")
            answer = safe_text(event.get("answer", ""))
            if answer and not any(entry.role == "assistant" and entry.text == answer for entry in self.entries[-8:]):
                self.entries.append(Entry("assistant", answer))
            self.notice = self.status
            self.approval = None
        elif kind == "operation_completed":
            self.busy, self.busy_started_at = False, None
            self.status = event.get("status", "unknown")
            self.operation_session_id = event.get("operation_session_id", self.operation_session_id)
            self.error = safe_text(event.get("error_code", "") or "")
            self.notice = self.status
            self.approval = None
        elif kind == "task_batch_changed":
            self.task_batch = event.get("batch")
        elif kind == "view_loaded":
            self.views[event["key"]] = event["data"]
            if event["key"] in {"status", "status:check"}:
                self.backend_status = event["data"]
            self.notice = "Inspection complete; actual observation time shown" + ("; older cached inspections evicted; reopen to refresh" if self.views.last_evicted else "")
            if event["key"] in {"usage", "changes", "tests"}:
                self.notice = "Inspection complete; reopen to refresh" + ("; older cached inspections evicted" if self.views.last_evicted else "")
        elif kind == "conversation":
            self.usage_records.clear()
            self.task_id = None
            self.busy, self.busy_started_at = False, None
            self.task_batch = None
            self.session_status = event.get("session_status", "unknown")
            self.backend_status = event.get("backend_status", self.backend_status)
            self.entries.clear()
            self.events.clear()
            self.details.clear()
            self.expanded.clear()
            self.metrics_expanded = False
            self.views = ViewCache((key, value) for key, value in self.views.items() if key in _CONFIG_VIEWS)
            if isinstance(event.get("git_status"), dict):
                self.views["git:status"] = event["git_status"]
            self.transcript_truncated = False
            self.completion_report = event.get("completion_report")
            self.last_run = _run_summary(event["last_run"]) if isinstance(event.get("last_run"), dict) else None
            self.approval = None
            self.notice = ""
            for message in event.get("messages", []):
                if message.get("role") in {"user", "assistant"} and message.get("content"):
                    self.entries.append(Entry(message["role"], safe_text(message["content"])))
            self.session_id, self.turns = event.get("session_id"), event.get("turns", 0)
            self.operation_session_id = event.get("operation_session_id")
            self.welcome = not self.entries
            self.status, self.error, self._assistant = event.get("status", "incomplete"), safe_text(event.get("error_code", "") or ""), None
        elif kind == "worker_error":
            if self.model_status == "running":
                self.model_status = "unknown"
            if event.get("error_code") == "initialization_failed":
                self.session_status = "error"
            elif event.get("error_code") == "persistence_error":
                self.session_status = "save_failed"
            self.busy = False
            self.busy_started_at = None
            if self.status not in {"unknown", "conflict"}:
                self.status = event.get("status", "error")
            self.operation_session_id = event.get("operation_session_id") or self.operation_session_id
            self.error = safe_text(event.get("error_code", "runtime_error"))
            self.notice = safe_text(event.get("message", self.error))
        elif kind == "notice":
            self.notice = safe_text(event.get("message", ""))
        if kind in {"turn_started", "model_delta", "tool_started", "turn_completed", "conversation", "approval_response"}:
            self._trim_entries()
        if kind not in {"model_delta", "tool_arguments", "tool_result", "process_output", "view_loaded", "conversation"}:
            self.events.append(dict(event))

    def final_payload(self):
        result = {"status": self.status, "turns": self.turns}
        if self.session_id:
            result["session_id"] = self.session_id
        if self.operation_session_id:
            result["operation_session_id"] = self.operation_session_id
        if self.error:
            result["error"] = {"code": self.error}
        if self.completion_report is not None:
            result["completion_report"] = self.completion_report
        if self.last_run is not None:
            result["last_run"] = self.last_run
        return result
