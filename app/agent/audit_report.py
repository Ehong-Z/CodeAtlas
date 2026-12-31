"""Build bounded execution audit summaries from persisted redacted events."""

from collections import Counter


AUDIT_CATEGORIES = {
    "permission": {"approval_required", "approval_decided", "approval_resolved"},
    "sandbox": {"process_started", "process_finished", "operation_proposed", "operation_finished"},
    "command": {"tool_started", "tool_finished", "process_output"},
    "verification": {"checkpoint_created", "operation_finished"},
}


def build_execution_report(events, *, platform_matrix=None):
    if not isinstance(events, list):
        raise ValueError("events must be a list.")
    counts: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    for event in events:
        if not isinstance(event, dict):
            continue
        event_type = event.get("type", "unknown")
        counts[event_type] += 1
        data = event.get("data")
        if isinstance(data, dict) and isinstance(data.get("status"), str):
            statuses[data["status"]] += 1
    categories = {
        category: sum(counts[event_type] for event_type in event_types)
        for category, event_types in AUDIT_CATEGORIES.items()
    }
    return {
        "schema": "codeatlas-execution-audit/v1",
        "events": len(events),
        "event_counts": dict(counts),
        "status_counts": dict(statuses),
        "categories": categories,
        "platforms": platform_matrix or {},
        "audit_events_preserved": categories["permission"] + categories["sandbox"] > 0,
        "notice": "This report summarizes persisted events only; it does not re-execute operations or infer missing evidence.",
    }
