"""Read-only projections; Pi session groups, agent-stuff search, Lazygit cells.

CodeAtlas changes and upstream licenses: assets/THIRD_PARTY_NOTICES.txt.
"""
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import PurePosixPath

from app.tui.palette import filter_commands
from app.tui.text import cell_width, fit, safe_text, wrap

GIT_SECTIONS = (("status", "Changes"), ("diff", "Diff"), ("history", "History"), ("conflicts", "Conflicts"))


def observed(data):
    if not isinstance(data, dict):
        return "No observations"
    return f"Source {data.get('source', 'Recorded')} · {data.get('observed_at', 'Time unknown')}" + (" · Truncated" if data.get("truncated") else "")


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).astimezone().strftime("%m-%d %H:%M:%S")
        return datetime.fromisoformat(value).astimezone().strftime("%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError, OverflowError):
        return "Time unknown"


def _unavailable(data):
    if data is None:
        return "Loading; latest snapshot shown while running."
    if data.get("status") not in {"ok", "ready", "unchecked", "draft"}:
        error = data.get("error", {})
        return f"[{data.get('status', 'unknown')}] {error.get('code', '')}\n{error.get('message', data.get('reason', ''))}"
    return None


def file_entries(data, query=""):
    entries = (data or {}).get("entries", []) if (data or {}).get("status") == "ok" else []
    by_path = {entry["path"]: entry for entry in entries}
    # agent-stuff showFileSelector.applyFilter, using the existing Pi fuzzy matcher.
    return [by_path[path] for _, path in filter_commands([(PurePosixPath(entry["path"]).name, entry["path"]) for entry in entries], query.strip())]


def file_panel(data, *, selected=0, preview=False, query=""):
    rows = ["File preview · Read only · ← directory · Esc back" if preview else "Workspace files · ↑↓ select · Enter open · Alt+← parent · Esc back", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    rows.append(safe_text(data.get("path", ".")) + ("" if preview else "/"))
    if preview:
        rows.extend([f"Read {data.get('bytes_read', '?')} / {data.get('size_bytes', '?')} bytes", ""])
        for line in data.get("lines", []):
            rows.append(f"{line['line']:5} │ {safe_text(line['text'])}")
        if not data.get("lines"):
            rows.append("Empty text range")
    else:
        entries = file_entries(data, query)
        for index, entry in enumerate(entries):
            end = index == len(entries)-1
            name = PurePosixPath(entry["path"]).name + ("/" if entry.get("type")=="directory" else "")
            rows.append(f"{'›' if index==selected else ' '} {'└──' if end else '├──'} {safe_text(name)}")
        if not entries:
            rows.append("  └── No matching files" if query.strip() else "  └── No entries to display")
        rows.extend(["", f"{len(entries)} / {len(data.get('entries', []))} items · Current directory · Skipped {data.get('skipped', 0)} items"])
    return "\n".join(rows)


def session_title(session):
    title = session.get("web_metadata", {}).get("title") or session.get("title") or f"Session {str(session.get('session_id', ''))[:8]}"
    return " ".join(safe_text(title).split())


def session_row(session, *, selected=False, width=116):
    # Pi SessionList.render: reserve dim metadata before fitting the title.
    metadata = f"{timestamp(session.get('updated_at'))}  [{safe_text(session.get('status', 'unknown'))}]"
    metadata = fit(metadata, max(0, width - 16), pad=False)
    left = fit(("› " if selected else "  ") + session_title(session), max(0, width - cell_width(metadata) - 2))
    style = "class:palette.selected" if selected else ""
    return [(style, left), (style + " class:hint", fit("  " + metadata, max(0, width - cell_width(left))))]


def sessions_panel(data, *, selected=0, width=116):
    rows = ["Sessions · Tab focus · ↑↓ select · Enter inspect", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    for index, session in enumerate(data.get("sessions", [])):
        rows.append("".join(text for _, text in session_row(session, selected=index == selected, width=width)))
    if not data.get("sessions"):
        rows.append("No saved sessions")
    rows.extend(["", "/session ID inspect · /resume ID verify and resume"])
    return "\n".join(rows)


def session_panel(data):
    rows = ["Session · Read only · Esc back", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    session = data.get("session", {})
    rows.extend([session.get("session_id", ""), f"Status [{session.get('status', 'unknown')}] · revision {session.get('revision', '?')}",
                 "Workspace " + session.get("workspace", "")])
    # Pi handleSessionCommand groups identity and statistics; these counts are bounded.
    events = data.get("events", [])
    rows.extend(["", "Statistics · Current range, not lifetime totals",
                 f"  Events {len(events)} · Operations {len(data.get('operations', []))}",
                 f"  Tool calls {sum(e.get('type') == 'tool_started' for e in events)} · Tools finished {sum(e.get('type') == 'tool_finished' for e in events)}",
                 f"  Checkpoints {len(data.get('checkpoints', []))} · Receipt {len(data.get('receipts', []))}"])
    if data.get("truncated"):
        rows.append("  Earlier or over-limit content not loaded; counts cover this range only.")
    latest = next((e for e in reversed(events) if e.get("type") == "run_finished"), None)
    if latest is not None:
        rows.extend(["", "Latest recorded run",
                     f"  Status [{latest.get('status', 'unknown')}] · {timestamp(latest.get('timestamp', latest.get('created_at')))}",
                     f"  Model calls {latest.get('model_calls', 'Unknown')} · Tool calls {latest.get('tool_calls', 'Unknown')}",
                     f"  Repair attempts {latest.get('repair_attempts', 'Unknown')}"])
        if latest.get("error_code"):
            rows.append("  Error " + safe_text(latest["error_code"]))
    else:
        rows.extend(["", "No run summary recorded in this range."])
    rows.extend(["", "Operations"])
    for operation in data.get("operations", []):
        rows.append(f"  [{operation.get('status', 'unknown')}] {operation.get('action', '')} {operation.get('operation_id', '')}")
    if not data.get("operations"):
        rows.append("  No operation records")
    rows.extend(["", "Events"])
    for event in events:
        rows.append(f"  {timestamp(event.get('timestamp', event.get('created_at')))} {event.get('type', '')} {event.get('status', '')}")
    rows.extend(["", "/resume ID to resume; old approvals and operations are not replayed."])
    return "\n".join(rows)


def _fields(value, indent="  ", *, depth=0):
    rows=[]
    if isinstance(value, dict):
        for key, item in list(value.items())[:40]:
            if isinstance(item, (dict, list)) and depth < 3:
                rows.append(indent+safe_text(key))
                rows.extend(_fields(item, indent+"  ", depth=depth+1))
            else:
                rows.append(indent+safe_text(key)+"  "+safe_text(item))
    elif isinstance(value, list):
        for item in value[:40]:
            rows.extend(_fields(item, indent, depth=depth+1) if isinstance(item, dict) else [indent+safe_text(item)])
    return rows


def status_panel(data, state):
    rows=["STATUS PAGE", "", f"Model  {state.views.get('model_name', '')} · {'Configured' if state.views.get('model_configured') else 'Not configured'}",
          f"Session storage  {'Enabled' if state.views.get('persistence') else 'Closed'}", "", "EXECUTION BACKEND", observed(data)]
    if data is None:
        rows.extend(["[Unverified]", "/status check runs an actual probe"])
    else:
        checked = data.get("checked") is True
        rows.append(f"[{data.get('status', 'unknown')}] · {'Observed probe results' if checked else 'Configuration / identity only'}")
        rows.extend(_fields({k:v for k,v in data.items() if k not in {"source","observed_at","truncated","checked","status"}}))
        if not checked:
            rows.append("/status check runs an actual probe")
    return "\n".join(rows)


def _box_chars(up, down, left, right):
    """Lazygit cell.go/getBoxDrawingChars, translated to Python (MIT)."""
    if up and down:
        return "│" + ("─" if right else " ")
    if up:
        return ("┴─" if left and right else "╯ " if left else "╰─" if right else "╵ ")
    if down:
        return ("┬─" if left and right else "╮ " if left else "╭─" if right else "╷ ")
    return "──" if left and right else "─ " if left else "╶─" if right else "  "


def git_graph(commits, *, width=116, head=None):
    """Track parent IDs in lanes. No branch names or ancestry are inferred."""
    lanes, rows = [], []
    for commit in commits:
        oid=commit["oid"]
        if oid not in lanes:
            lanes.append(oid)
        column=lanes.index(oid)
        parents=list(dict.fromkeys(commit.get("parents", [])))
        # Lazygit distinguishes ordinary commits and merge nodes with portable symbols.
        symbol = "◎" if len(parents) > 1 else "○"
        prefix = "".join((symbol if index == column else "│") + " " for index in range(len(lanes))).rstrip()
        subject = " ".join(safe_text(commit.get("subject", "")).split())
        rows.append((prefix, f"{oid[:10]} {'HEAD · ' if oid == head else ''}{subject}"))
        following=lanes[:column]+lanes[column+1:]
        for index, parent in enumerate(parents):
            if parent not in following:
                following.insert(min(column+index,len(following)),parent)
        connections: list[tuple[int, int]] = []
        for index, lane in enumerate(lanes):
            targets=parents if index==column else [lane]
            connections.extend((index, following.index(target)) for target in targets)
        grid = [[False] * 4 for _ in range(max(len(lanes), len(following)))]
        for start, end in connections:
            grid[start][0] = True
            grid[end][1] = True
            if start != end:
                left, right = sorted((start, end))
                grid[left][3] = grid[right][2] = True
                for position in range(left + 1, right):
                    grid[position][2] = grid[position][3] = True
        metadata = f"{timestamp(commit.get('timestamp'))}  {' '.join(safe_text(commit.get('author', '')).split())}"
        rows.append(("".join(_box_chars(*cell) for cell in grid).rstrip(), metadata))
        lanes=following
    graph_width = min(max((cell_width(graph) for graph, _ in rows), default=0), max(1, width // 3))
    result = [fit(fit(graph, graph_width) + "  " + label, width, pad=False) for graph, label in rows]
    if lanes:
        result.append(fit("Parents outside range: "+" · ".join(parent[:10] for parent in lanes), width, pad=False))
    if any(cell_width(graph) > graph_width for graph, _ in rows):
        result.append(fit("Lanes clipped; widen terminal to inspect.", width, pad=False))
    return result


def git_changes(data):
    """Explain the existing sanitized porcelain snapshot without decoding paths."""
    groups: dict[str, list[str]] = {name: [] for name in ("Conflicts", "Staged", "Unstaged", "Untracked", "Other status")}
    labels = {"M": "Modified", "A": "Added", "D": "Deleted", "R": "Renamed", "C": "Copied", "T": "Type changed", "U": "Unmerged"}
    branch = ""
    for line in data.get("porcelain", "").splitlines():
        if line.startswith("## "):
            branch = safe_text(line[3:])
            continue
        if len(line) < 4 or line[2] != " ":
            if line:
                groups["Other status"].append(safe_text(line))
            continue
        code, path = line[:2], safe_text(line[3:])
        if code in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}:
            groups["Conflicts"].append("Unmerged  " + path)
        elif code == "??":
            groups["Untracked"].append("Added  " + path)
        elif code == "!!":
            groups["Other status"].append("Ignored  " + path)
        else:
            for char, group in zip(code, ("Staged", "Unstaged")):
                if char != " ":
                    groups[group].append(labels.get(char, f"Unknown status [{char}]") + "  " + path)
    rows = ["Branch  " + branch, ""] if branch else []
    for name, items in groups.items():
        if items:
            rows.extend([f"{name} · {len(items)} items", *["  " + item for item in items], ""])
    if not any(groups.values()):
        rows.append("Read truncated; clean state unknown." if data.get("truncated") else "No recorded workspace changes")
    return rows


def _conflicts(data, width):
    rows=["MERGE CONFLICTS · Read-only three-way preview", "BASE common ancestor · OURS current branch · THEIRS merge source", ""]
    for item in data.get("files", []):
        rows.extend([safe_text(item["path"]), ""])
        panels=[]
        base = item.get("stages", {}).get("base")
        for side in ("base","ours","theirs"):
            stage=item.get("stages",{}).get(side)
            label = side.upper()
            limited = False
            if stage is None:
                content="Absent on this side"
            elif "content" in stage:
                content=stage["content"]
                # Delta paints ancestor→ours and ancestor→theirs separately.
                if side != "base" and base and "content" in base and not base.get("truncated") and not stage.get("truncated"):
                    before, after = base["content"].splitlines(), content.splitlines()
                    if len(before) <= 200 and len(after) <= 200:
                        label = "BASE → " + side.upper()
                        content = "\n".join(unified_diff(before, after, fromfile="base", tofile=side, lineterm="", n=2)) or "Same as BASE"
                    else:
                        limited = True
            else:
                content=f"[{stage.get('status','Not loaded')}] Content unavailable\n/git conflicts "+item["path"]
            all_lines = safe_text(content).splitlines()
            lines=[label, *(all_lines[:24] or ["Empty text"])]
            if len(all_lines) > 24:
                lines.append(f"... Next {len(all_lines) - 24} lines folded")
            if limited:
                lines.append("Large file: text preview only; diff not computed")
            if stage and stage.get("truncated"):
                lines.append("… Truncated")
            panels.append(lines)
        if width >= 110:
            column=max(1,(width-10)//3)
            panels=[wrap("\n".join(lines),column).splitlines() for lines in panels]
            for line in range(max(map(len,panels))):
                rows.append(" │ ".join(fit(panel[line] if line<len(panel) else "", column) for panel in panels))
        else:
            for panel in panels:
                rows.extend([*panel, ""])
        rows.extend(["", "/resolve ours|theirs|base "+item["path"], "Choosing a side prepares a patch; applying requires full approval.", ""])
    if not data.get("files"):
        rows.append("No recorded conflicts")
    return rows


def git_panel(data, section, width):
    tabs = "  ".join(f"[{label}]" if key == section else label for key, label in GIT_SECTIONS)
    rows=["Repository · Read only", tabs, "←→ switch · ↑↓ / PgUp/PgDn scroll · Ctrl+R refresh · Esc back", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    if section=="history":
        rows.extend(["History · Commits reachable from HEAD", "○ commit · ◎ merge · Newest first", "", *git_graph(data.get("commits", []), width=max(1, width - 4), head=data.get("head"))])
        if not data.get("commits"):
            rows.append("No commits")
    elif section=="diff":
        rows.extend([f"{len(data.get('files', []))} tracked file changes", "", safe_text(data.get("diff", "")) or "No tracked diff"])
        if data.get("untracked_paths"):
            rows.extend(["", "UNTRACKED", *["? "+path for path in data["untracked_paths"]]])
    elif section=="conflicts":
        rows.extend(_conflicts(data,width))
    else:
        rows.extend(git_changes(data))
    return "\n".join(rows)
