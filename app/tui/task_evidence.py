"""Read-only, bounded observations; timing never proves change authorship."""

import json
import re
import time
from datetime import datetime, timezone

from app.execution.snapshot import capture_snapshot, SnapshotError
from app.policy.paths import PathPolicyError


def observe_changes(inspection):
    status = inspection.git_status()
    rows: dict[str, dict] = {}
    complete = status.get("status") == "ok" and not status.get("truncated", False)
    deadline = time.monotonic() + 2
    for line in status.get("porcelain", "").splitlines():
        if line.startswith("## "):
            continue
        if len(rows) >= 100:
            complete = False
            break
        if len(line) < 4 or line[2] != " " or " -> " in line:
            complete = False
            continue
        path = line[3:]
        try:
            path = json.loads(path) if path.startswith('"') else path
        except ValueError:
            complete = False
            continue
        digest = None
        try:
            digest = capture_snapshot(inspection.workspace, [path], read_only=True, deadline=deadline,
                                      cancelled=inspection.cancelled).fingerprint
        except (SnapshotError, PathPolicyError, OSError):
            pass
        rows[path] = {"status": line[:2], "snapshot": digest}
    return {"files": rows, "complete": complete, "observed_at": status.get("observed_at")}


def change_report(before, after, completion):
    before = before or {"files": {}, "complete": False}
    controlled = set((completion or {}).get("changed_files", []))
    stats: dict[str, list[int]] = {}
    current = None
    old_lines = new_lines = 0
    for line in (completion or {}).get("diff", "").splitlines():
        if old_lines or new_lines:
            if line.startswith("+"):
                if current is not None:
                    stats[current][0] += 1
                new_lines = max(0, new_lines - 1)
            elif line.startswith("-"):
                if current is not None:
                    stats[current][1] += 1
                old_lines = max(0, old_lines - 1)
            elif line.startswith(" "):
                old_lines, new_lines = max(0, old_lines - 1), max(0, new_lines - 1)
        elif line.startswith(("--- a/", "+++ b/")):
            current = line[6:]
            stats.setdefault(current, [0, 0])
        else:
            hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
            if hunk:
                old_lines, new_lines = (int(value) if value is not None else 1 for value in hunk.groups())
    rows = []
    for path in sorted(set(before["files"]) | set(after["files"]) | controlled):
        old, new = before["files"].get(path), after["files"].get(path)
        if old is not None:
            attribution = "existing before task"
            changed = old != new if old.get("snapshot") is not None and (new is None or new.get("snapshot") is not None) else None
        else:
            attribution = "appeared during task; author unknown" if before["complete"] and new is not None else "unknown attribution"
            changed = None
        rows.append({"path": path, "attribution": attribution, "changed_again": changed,
                     "controlled_change_recorded": path in controlled, "line_counts": stats.get(path)})
    return {"files": rows, "complete": before["complete"] and after["complete"],
            "added": sum(value[0] for value in stats.values()),
            "removed": sum(value[1] for value in stats.values()),
            "counts_scope": "recorded controlled diff only", "observed_at": after.get("observed_at")}


def test_report(workspace, completion, *, cancelled=None):
    batches = []
    for test in (completion or {}).get("tests", [])[-100:]:
        request = test.get("request", {})
        freshness = "unknown"
        try:
            snapshot = capture_snapshot(workspace, request.get("paths"), read_only=True,
                                        cancelled=cancelled, deadline=time.monotonic() + 2)
            if test.get("snapshot_sha256"):
                freshness = "current" if snapshot.fingerprint == test["snapshot_sha256"] else "stale; revalidation required"
        except (SnapshotError, PathPolicyError, OSError):
            pass
        status = test.get("status", "unknown")
        if status == "succeeded" and test.get("exit_code") == 0 and test.get("cleanup_confirmed") is True:
            outcome = "passed"
        elif status == "failed":
            outcome = "failed"
        elif status in {"denied", "awaiting_approval", "backend_unavailable"}:
            outcome = "not run"
        elif status == "skipped":
            outcome = "skipped"
        else:
            outcome = "unknown"
        batches.append({"outcome": outcome, "freshness": freshness, "request": request,
                        "tests_run": test.get("tests_run"), "skipped": test.get("skipped"),
                        "snapshot_sha256": test.get("snapshot_sha256"),
                        "error_summary": str(test.get("output", ""))[-2000:] if outcome == "failed" else ""})
    return {"batches": batches, "status": "observed" if batches else "not run / unknown retained history",
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "notice": "Snapshot scope is not test coverage or independent isolation proof. /tools for bounded output; /session for durable receipts."}


def render_changes(data):
    if data is None:
        return "Loading file observations..."
    rows = ["FILE CHANGES · /git diff for restricted diff preview", "Task timing does not establish Agent authorship."]
    if not data["files"]:
        rows.append("No file changes recorded." if data["complete"] else "No confirmed file change observations.")
    for entry in data["files"]:
        changed = {True: "changed again during task", False: "unchanged observation", None: "later change unknown"}[entry["changed_again"]]
        attribution = entry["attribution"]
        rows.append(f"{entry['path']} · {attribution} · {changed}")
        if entry["controlled_change_recorded"]:
            rows.append("  Controlled change recorded; tests: /tests")
        if entry["line_counts"] is not None:
            rows.append(f"  Recorded diff: +{entry['line_counts'][0]} / -{entry['line_counts'][1]} · /git diff")
    rows.append(f"Recorded controlled diff: +{data['added']} / -{data['removed']} · /run report")
    if not data["complete"]:
        rows.append("Baseline/current observation incomplete; omitted files and ownership unknown.")
    return "\n".join(rows)


def render_tests(data):
    if data is None:
        return "Loading test observations..."
    try:
        observed = datetime.fromisoformat(data["observed_at"]).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, TypeError):
        observed = "unknown"
    rows = ["TEST RESULTS · Observed: " + observed, "Reopen /tests to refresh; freshness applies at this observation."]
    if not data["batches"]:
        rows.append("No test receipts; not run / retained history unknown.")
    rows.append("Selected snapshots do not prove test coverage or independent isolation.")
    rows.append("/tools for output · /session for durable receipts")
    for batch in data["batches"]:
        outcome = batch["outcome"]
        freshness = batch["freshness"]
        rows.extend([f"{outcome} · {freshness}",
                     f"  Tests run: {batch['tests_run'] if batch['tests_run'] is not None else 'not provided'} · skipped: {batch['skipped'] if batch['skipped'] is not None else 'not provided'}",
                     "  Scope: " + json.dumps(batch["request"], ensure_ascii=False),
                     "  Snapshot: " + str(batch["snapshot_sha256"] or "unknown")])
        if batch["error_summary"]:
            rows.append(batch["error_summary"])
    return "\n".join(rows)
