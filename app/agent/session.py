from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import re
from typing import Any, TypedDict, cast
from uuid import uuid4

from app.tools.rules import RuleLoadError, resolve_authorized_path
from app.agent.checkpoint import build_checkpoint
from app.agent.persistence import PersistenceError


class SessionError(ValueError):
    pass


class SessionBudgetError(SessionError):
    pass


_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|(?:access[_-]?)?token|auth(?:orization)?|password|passwd|secret|private[_-]?key)\s*[:=]\s*([^\s,;]+)"
)
_BODY_KEYS = frozenset({"task", "content", "output", "text", "arguments", "raw", "stdout", "stderr", "body"})
_SECRET_KEYS = re.compile(r"(?i)(?:key|token|password|passwd|credential|secret|authorization)")
_DEFAULT_LIMITS = {"events": 256, "messages": 128, "output_chars": 12000}


class SessionBudget(TypedDict):
    limits: dict[str, int]
    used: dict[str, int]


def _safe_text(value: Any, limit: int = 512) -> tuple[str, bool]:
    text = value if isinstance(value, str) else str(value)
    text = _SECRET_RE.sub(lambda match: f"{match.group(1)}=<redacted>", text)
    truncated = len(text) > limit
    return text[:limit], truncated


def _text_summary(value: Any) -> dict:
    text = value if isinstance(value, str) else str(value)
    return {"chars": len(text), "sha256": hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()}


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 3:
        return "<omitted>"
    if isinstance(value, str):
        return _safe_text(value)[0]
    if isinstance(value, float) and not math.isfinite(value):
        return "<non-finite>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        sanitized: dict[str, object] = {}
        for key, item in list(value.items())[:32]:
            key_text = str(key)
            if _SECRET_KEYS.search(key_text):
                sanitized[key_text] = "<redacted>"
            elif key_text.casefold() in _BODY_KEYS:
                sanitized[key_text] = _text_summary(item)
            else:
                sanitized[key_text] = _safe_value(item, depth=depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth=depth + 1) for item in list(value)[:32]]
    return _safe_text(value)[0]


@dataclass
class SessionRecord:
    workspace: str
    task: str
    budget: dict[str, int] | SessionBudget | None = None
    run_id: str | None = None
    session_id: str = field(default_factory=lambda: str(uuid4()))
    store: Any = field(default=None, repr=False, compare=False)
    policy_version: str = "phase3-v1"
    messages: list[dict] = field(default_factory=list, init=False)
    events: list[dict] = field(default_factory=list, init=False)
    status: str = field(default="created", init=False)
    _persistence_broken: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        try:
            root, _ = resolve_authorized_path(self.workspace, ".")
        except RuleLoadError as error:
            raise SessionError(str(error)) from error
        if not isinstance(self.task, str) or not self.task.strip():
            raise SessionError("task must not be empty.")
        limits = dict(_DEFAULT_LIMITS)
        if self.budget is not None:
            for name, value in self.budget.items():
                if name not in limits or type(value) is not int or value <= 0:
                    raise SessionError("budget must contain valid positive integer limits.")
                limits[name] = value
        self.workspace = str(root)
        original_task = self.task
        self.task = _safe_text(self.task)[0]
        self.budget = {"limits": limits, "used": {name: 0 for name in limits}}
        if self.run_id is not None and not isinstance(self.run_id, str):
            raise SessionError("run_id must be a string.")
        if self.store is not None:
            self.run_id = self.run_id or str(uuid4())
            self.store.create_session(session_id=self.session_id, run_id=self.run_id, workspace=self.workspace, policy_version=self.policy_version, task=original_task)

    def _persist_event(self, event_type, payload):
        if self._persistence_broken:
            raise PersistenceError("Session persistence has failed.")
        if self.store is not None:
            try:
                self.store.append_event(self.session_id, event_type, payload=payload)
            except Exception as error:
                self._persistence_broken = True
                raise PersistenceError("Session events could not be persisted.") from error

    def finish(self, status, payload=None, *, event_type="session_updated"):
        if self._persistence_broken:
            raise PersistenceError("Session persistence has failed.")
        if self.store is not None:
            try:
                checkpoint = build_checkpoint(self.workspace, self.policy_version)
                self.store.update_session(self.session_id, status=status, payload=payload, checkpoint=checkpoint, event_type=event_type)
            except Exception as error:
                self._persistence_broken = True
                raise PersistenceError("Session state could not be persisted.") from error
        self.status = status

    def check_budget(self, name: str, amount: int = 1) -> bool:
        budget = cast(SessionBudget, self.budget)
        if name not in budget["limits"]:
            raise SessionError(f"Unknown budget: {name}")
        if type(amount) is not int or amount < 0:
            raise SessionError("Budget increments must be nonnegative integers.")
        return budget["used"][name] + amount <= budget["limits"][name]

    def consume_budget(self, name: str, amount: int = 1) -> bool:
        if not self.check_budget(name, amount):
            self.status = "budget_exhausted"
            return False
        budget = cast(SessionBudget, self.budget)
        budget["used"][name] += amount
        return True

    def append_message(self, role: str, content: Any, **metadata: Any) -> dict:
        if not isinstance(role, str) or not role.strip():
            raise SessionError("Message roles must not be empty.")
        summary = _text_summary(content)
        charged_chars = min(summary["chars"], 512)
        if not self.check_budget("messages") or not self.check_budget("output_chars", charged_chars):
            self.status = "budget_exhausted"
            raise SessionBudgetError("Session message budget exhausted.")
        message = {"role": role, "summary": summary}
        if metadata:
            message["metadata"] = _safe_value(metadata)
        self._persist_event("message_recorded", {"role": role, "summary": summary})
        self.consume_budget("messages")
        self.consume_budget("output_chars", charged_chars)
        self.messages.append(message)
        return deepcopy(message)

    def append_event(self, event_type: str, **payload: Any) -> dict:
        if not isinstance(event_type, str) or not event_type.strip():
            raise SessionError("Event types must not be empty.")
        if not self.check_budget("events"):
            self.status = "budget_exhausted"
            raise SessionBudgetError("Session event budget exhausted.")
        event = {
            "event_id": str(uuid4()),
            "sequence": len(self.events),
            "session_id": self.session_id,
            "run_id": self.run_id,
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": _safe_value(payload),
        }
        json.dumps(event, ensure_ascii=False, allow_nan=False)
        self._persist_event(event_type, payload)
        self.consume_budget("events")
        self.events.append(event)
        return deepcopy(event)

    def cancel(self, reason: str = "cancelled") -> dict:
        if self.status == "cancelled":
            for event in reversed(self.events):
                if event.get("type") == "session_cancelled":
                    return deepcopy(event)
        exhausted = not self.check_budget("events")
        payload: dict[str, object] = {"reason": _safe_text(reason)[0]}
        if exhausted:
            payload["event_budget_exhausted"] = True
        event = {
            "event_id": str(uuid4()),
            "sequence": len(self.events),
            "session_id": self.session_id,
            "run_id": self.run_id,
            "type": "session_cancelled",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        self.finish("cancelled", payload={"reason": reason, "event_budget_exhausted": exhausted}, event_type="session_cancelled")
        if not exhausted:
            self.consume_budget("events")
        self.events.append(event)
        return deepcopy(event)

    def snapshot(self) -> dict:
        snapshot = {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "task": self.task,
            "messages": deepcopy(self.messages),
            "events": deepcopy(self.events),
            "budget": deepcopy(self.budget),
            "status": self.status,
            "run_id": self.run_id,
        }
        json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        return snapshot


Session = SessionRecord

