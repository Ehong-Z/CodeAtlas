"""Read-only projections; Pi session groups, agent-stuff search, Lazygit cells.

CodeAtlas changes and upstream licenses: assets/THIRD_PARTY_NOTICES.txt.
"""
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import PurePosixPath

from app.tui.palette import filter_commands
from app.tui.text import cell_width, fit, safe_text, wrap

GIT_SECTIONS = (("status", "变更"), ("diff", "差异"), ("history", "提交树"), ("conflicts", "冲突"))


def observed(data):
    if not isinstance(data, dict):
        return "尚未采集"
    return f"来源 {data.get('source', '实际记录')} · {data.get('observed_at', '未记录时间')}" + (" · 已截断" if data.get("truncated") else "")


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).astimezone().strftime("%m-%d %H:%M:%S")
        return datetime.fromisoformat(value).astimezone().strftime("%m-%d %H:%M:%S")
    except (ValueError, TypeError, OSError, OverflowError):
        return "时间未知"


def _unavailable(data):
    if data is None:
        return "正在读取；运行期间显示最近快照。"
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
    rows = ["文件预览 · 只读 · ← 返回目录 · Esc 返回任务" if preview else "工作区文件 · ↑↓ 选择 · Enter 打开 · Alt+← 上级 · Esc 返回任务", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    rows.append(safe_text(data.get("path", ".")) + ("" if preview else "/"))
    if preview:
        rows.extend([f"读取 {data.get('bytes_read', '?')} / {data.get('size_bytes', '?')} bytes", ""])
        for line in data.get("lines", []):
            rows.append(f"{line['line']:5} │ {safe_text(line['text'])}")
        if not data.get("lines"):
            rows.append("空文本范围")
    else:
        entries = file_entries(data, query)
        for index, entry in enumerate(entries):
            end = index == len(entries)-1
            name = PurePosixPath(entry["path"]).name + ("/" if entry.get("type")=="directory" else "")
            rows.append(f"{'›' if index==selected else ' '} {'└──' if end else '├──'} {safe_text(name)}")
        if not entries:
            rows.append("  └── 没有匹配文件" if query.strip() else "  └── 无可显示条目")
        rows.extend(["", f"{len(entries)} / {len(data.get('entries', []))} 项 · 当前目录 · 已跳过 {data.get('skipped', 0)} 项"])
    return "\n".join(rows)


def session_title(session):
    title = session.get("web_metadata", {}).get("title") or session.get("title") or f"聊天会话 {str(session.get('session_id', ''))[:8]}"
    return " ".join(safe_text(title).split())


def session_row(session, *, selected=False, width=116):
    # Pi SessionList.render: reserve dim metadata before fitting the title.
    metadata = f"{timestamp(session.get('updated_at'))}  [{safe_text(session.get('status', 'unknown'))}]"
    metadata = fit(metadata, max(0, width - 16), pad=False)
    left = fit(("› " if selected else "  ") + session_title(session), max(0, width - cell_width(metadata) - 2))
    style = "class:palette.selected" if selected else ""
    return [(style, left), (style + " class:hint", fit("  " + metadata, max(0, width - cell_width(left))))]


def sessions_panel(data, *, selected=0, width=116):
    rows = ["历史会话 · Tab 聚焦 · ↑↓ 选择 · Enter 浏览", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    for index, session in enumerate(data.get("sessions", [])):
        rows.append("".join(text for _, text in session_row(session, selected=index == selected, width=width)))
    if not data.get("sessions"):
        rows.append("暂无已保存会话")
    rows.extend(["", "/session ID 浏览 · /resume ID 核对并恢复"])
    return "\n".join(rows)


def session_panel(data):
    rows = ["会话信息 · 只读浏览 · Esc 返回任务", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    session = data.get("session", {})
    rows.extend([session.get("session_id", ""), f"状态 [{session.get('status', 'unknown')}] · revision {session.get('revision', '?')}",
                 "工作区 " + session.get("workspace", "")])
    # Pi handleSessionCommand groups identity and statistics; these counts are bounded.
    events = data.get("events", [])
    rows.extend(["", "统计 · 当前读取范围，非整个会话累计",
                 f"  事件 {len(events)} · 操作 {len(data.get('operations', []))}",
                 f"  工具调用 {sum(e.get('type') == 'tool_started' for e in events)} · 工具完成 {sum(e.get('type') == 'tool_finished' for e in events)}",
                 f"  检查点 {len(data.get('checkpoints', []))} · 回执 {len(data.get('receipts', []))}"])
    if data.get("truncated"):
        rows.append("  较早记录或超限内容未读取；计数仅代表以上范围。")
    latest = next((e for e in reversed(events) if e.get("type") == "run_finished"), None)
    if latest is not None:
        rows.extend(["", "最近已记录运行",
                     f"  状态 [{latest.get('status', 'unknown')}] · {timestamp(latest.get('timestamp', latest.get('created_at')))}",
                     f"  模型调用 {latest.get('model_calls', '未记录')} · 工具调用 {latest.get('tool_calls', '未记录')}",
                     f"  修复尝试 {latest.get('repair_attempts', '未记录')}"])
        if latest.get("error_code"):
            rows.append("  错误 " + safe_text(latest["error_code"]))
    else:
        rows.extend(["", "当前读取范围未记录运行完成摘要。"])
    rows.extend(["", "操作"])
    for operation in data.get("operations", []):
        rows.append(f"  [{operation.get('status', 'unknown')}] {operation.get('action', '')} {operation.get('operation_id', '')}")
    if not data.get("operations"):
        rows.append("  无操作记录")
    rows.extend(["", "事件"])
    for event in events:
        rows.append(f"  {timestamp(event.get('timestamp', event.get('created_at')))} {event.get('type', '')} {event.get('status', '')}")
    rows.extend(["", "恢复使用 /resume ID；旧审批与操作不会重放。"])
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
    rows=["STATUS PAGE", "", f"模型  {state.views.get('model_name', '')} · {'已配置' if state.views.get('model_configured') else '未配置'}",
          f"会话保存  {'已启用' if state.views.get('persistence') else '关闭'}", "", "EXECUTION BACKEND", observed(data)]
    if data is None:
        rows.extend(["[未检测]", "/status check 运行实际检查"])
    else:
        checked = data.get("checked") is True
        rows.append(f"[{data.get('status', 'unknown')}] · {'实际检测结果' if checked else '仅配置／身份信息'}")
        rows.extend(_fields({k:v for k,v in data.items() if k not in {"source","observed_at","truncated","checked","status"}}))
        if not checked:
            rows.append("/status check 运行实际检查")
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
        result.append(fit("界限外父提交："+" · ".join(parent[:10] for parent in lanes), width, pad=False))
    if any(cell_width(graph) > graph_width for graph, _ in rows):
        result.append(fit("轨道已裁剪；加宽终端可查看。", width, pad=False))
    return result


def git_changes(data):
    """Explain the existing sanitized porcelain snapshot without decoding paths."""
    groups: dict[str, list[str]] = {name: [] for name in ("冲突", "已暂存", "未暂存", "未跟踪", "其他状态")}
    labels = {"M": "修改", "A": "新增", "D": "删除", "R": "重命名", "C": "复制", "T": "类型变更", "U": "未合并"}
    branch = ""
    for line in data.get("porcelain", "").splitlines():
        if line.startswith("## "):
            branch = safe_text(line[3:])
            continue
        if len(line) < 4 or line[2] != " ":
            if line:
                groups["其他状态"].append(safe_text(line))
            continue
        code, path = line[:2], safe_text(line[3:])
        if code in {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}:
            groups["冲突"].append("未合并  " + path)
        elif code == "??":
            groups["未跟踪"].append("新增  " + path)
        elif code == "!!":
            groups["其他状态"].append("已忽略  " + path)
        else:
            for char, group in zip(code, ("已暂存", "未暂存")):
                if char != " ":
                    groups[group].append(labels.get(char, f"未知状态 [{char}]") + "  " + path)
    rows = ["分支  " + branch, ""] if branch else []
    for name, items in groups.items():
        if items:
            rows.extend([f"{name} · {len(items)} 项", *["  " + item for item in items], ""])
    if not any(groups.values()):
        rows.append("读取已截断，无法判断是否干净。" if data.get("truncated") else "工作区无已记录变更")
    return rows


def _conflicts(data, width):
    rows=["MERGE CONFLICT RESOLVER · 只读三方预览", "BASE 共同祖先 · OURS 当前分支 · THEIRS 合并来源", ""]
    for item in data.get("files", []):
        rows.extend([safe_text(item["path"]), ""])
        panels=[]
        base = item.get("stages", {}).get("base")
        for side in ("base","ours","theirs"):
            stage=item.get("stages",{}).get(side)
            label = side.upper()
            limited = False
            if stage is None:
                content="此侧不存在"
            elif "content" in stage:
                content=stage["content"]
                # Delta paints ancestor→ours and ancestor→theirs separately.
                if side != "base" and base and "content" in base and not base.get("truncated") and not stage.get("truncated"):
                    before, after = base["content"].splitlines(), content.splitlines()
                    if len(before) <= 200 and len(after) <= 200:
                        label = "BASE → " + side.upper()
                        content = "\n".join(unified_diff(before, after, fromfile="base", tofile=side, lineterm="", n=2)) or "与 BASE 一致"
                    else:
                        limited = True
            else:
                content=f"[{stage.get('status','未读取')}] 内容尚不可用\n/git conflicts "+item["path"]
            all_lines = safe_text(content).splitlines()
            lines=[label, *(all_lines[:24] or ["空文本"])]
            if len(all_lines) > 24:
                lines.append(f"… 后 {len(all_lines) - 24} 行已折叠")
            if limited:
                lines.append("较大文件仅预览文本；未计算差异")
            if stage and stage.get("truncated"):
                lines.append("… 已截断")
            panels.append(lines)
        if width >= 110:
            column=max(1,(width-10)//3)
            panels=[wrap("\n".join(lines),column).splitlines() for lines in panels]
            for line in range(max(map(len,panels))):
                rows.append(" │ ".join(fit(panel[line] if line<len(panel) else "", column) for panel in panels))
        else:
            for panel in panels:
                rows.extend([*panel, ""])
        rows.extend(["", "/resolve ours|theirs|base "+item["path"], "选择一侧只生成受控补丁，应用须完整审批。", ""])
    if not data.get("files"):
        rows.append("未发现已记录的冲突")
    return rows


def git_panel(data, section, width):
    tabs = "  ".join(f"[{label}]" if key == section else label for key, label in GIT_SECTIONS)
    rows=["仓库 · 只读", tabs, "←→ 切换 · ↑↓ / PgUp/PgDn 浏览 · Ctrl+R 刷新 · Esc 返回任务", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    if section=="history":
        rows.extend(["提交树 · 当前 HEAD 可达历史", "○ 提交 · ◎ 合并 · 从新到旧", "", *git_graph(data.get("commits", []), width=max(1, width - 4), head=data.get("head"))])
        if not data.get("commits"):
            rows.append("暂无提交")
    elif section=="diff":
        rows.extend([f"{len(data.get('files', []))} 个已追踪文件变更", "", safe_text(data.get("diff", "")) or "无已追踪差异"])
        if data.get("untracked_paths"):
            rows.extend(["", "UNTRACKED", *["? "+path for path in data["untracked_paths"]]])
    elif section=="conflicts":
        rows.extend(_conflicts(data,width))
    else:
        rows.extend(git_changes(data))
    return "\n".join(rows)
