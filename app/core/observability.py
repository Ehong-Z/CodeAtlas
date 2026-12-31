from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from typing import Protocol
from uuid import uuid4


class EventStore(Protocol):
    def append_event(self, session_id, event_type, *, payload): ...

    def update_session(self, session_id, *, status, payload, checkpoint, event_type): ...


@dataclass
class EventRecorder:
    run_id: str
    events: list[dict] = field(default_factory=list)
    store: EventStore | None = None
    session_id: str | None = None

    def _event(self, event_type, payload):
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("Event types must not be empty.")
        event = {
            "event_id": str(uuid4()),
            "sequence": len(self.events),
            "run_id": self.run_id,
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **payload,
        }
        json.dumps(event, ensure_ascii=False, allow_nan=False)
        return event

    def emit(self, event_type: str, **payload):
        event = self._event(event_type, payload)
        if self.store is not None:
            self.store.append_event(self.session_id, event_type, payload=payload)
        self.events.append(event)
        return event

    def finish(self, *, status, is_complete, checkpoint=None, error_code=None):
        payload = {"status": status, "is_complete": is_complete, "error_code": error_code}
        event = self._event("run_finished", payload)
        if self.store is not None:
            self.store.update_session(self.session_id, status=status, payload=payload, checkpoint=checkpoint, event_type="run_finished")
        self.events.append(event)
        return event


def safe_summary(events):
    return [
        {key: event[key] for key in ("event_id", "sequence", "run_id", "type", "timestamp") if key in event}
        for event in events
        if isinstance(event, dict)
    ]
