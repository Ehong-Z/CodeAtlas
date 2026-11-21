"""Character-grid projections for bounded, read-only inspection results."""
from datetime import datetime, timezone
from pathlib import PurePosixPath

from app.tui.text import fit, safe_text, wrap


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


def file_panel(data, *, selected=0, preview=False):
    rows = ["FILE PREVIEW" if preview else "FILE TREE  ·  Tab 聚焦 · ↑↓ 选择 · Enter 打开", observed(data), ""]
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
        entries = data.get("entries", [])
        for index, entry in enumerate(entries):
            end = index == len(entries)-1
            name = PurePosixPath(entry["path"]).name + ("/" if entry.get("type")=="directory" else "")
            rows.append(f"{'›' if index==selected else ' '} {'└──' if end else '├──'} {safe_text(name)}")
        if not entries:
            rows.append("  └── 无可显示条目")
        rows.extend(["", f"{len(entries)} 项 · 已跳过 {data.get('skipped', 0)} 项", "/files path 打开目录 · /file path 预览文本"])
    return "\n".join(rows)


def sessions_panel(data, *, selected=0):
    rows = ["SESSION INBOX  ·  Tab 聚焦 · ↑↓ 选择 · Enter 只读浏览", observed(data), "", "/session ID 浏览 · /resume ID 核对并恢复", ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    for index, session in enumerate(data.get("sessions", [])):
        rows.extend([f"{'›' if index==selected else ' '} [{session.get('status', 'unknown')}]  {timestamp(session.get('updated_at'))}",
                     "  " + session.get("session_id", ""), ""])
    if not data.get("sessions"):
        rows.append("暂无已保存会话")
    return "\n".join(rows)


def session_panel(data):
    rows = ["SESSION EVIDENCE  ·  只读浏览", observed(data), ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    session = data.get("session", {})
    rows.extend([session.get("session_id", ""), f"状态 [{session.get('status', 'unknown')}] · revision {session.get('revision', '?')}",
                 "工作区 " + session.get("workspace", ""), "", "OPERATIONS"])
    for operation in data.get("operations", []):
        rows.append(f"  [{operation.get('status', 'unknown')}] {operation.get('action', '')} {operation.get('operation_id', '')}")
    if not data.get("operations"):
        rows.append("  无操作记录")
    rows.extend(["", "EVENTS"])
    for event in data.get("events", []):
        rows.append(f"  {timestamp(event.get('timestamp', event.get('created_at')))} {event.get('type', '')} {event.get('status', '')}")
    rows.extend(["", f"检查点 {len(data.get('checkpoints', []))} · 回执 {len(data.get('receipts', []))}",
                 "恢复使用 /resume ID；旧审批与操作不会重放。"])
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


def git_graph(commits):
    """Track parent IDs in lanes. No branch names or ancestry are inferred."""
    lanes, rows = [], []
    for commit in commits:
        oid=commit["oid"]
        if oid not in lanes:
            lanes.append(oid)
        column=lanes.index(oid)
        prefix=" ".join("*" if index==column else "|" for index in range(len(lanes)))
        rows.append(f"{prefix}  {oid[:10]} {safe_text(commit.get('subject', ''))}")
        rows.append(" ".join("|" for _ in lanes)+f"  {timestamp(commit.get('timestamp'))} {safe_text(commit.get('author', ''))}")
        parents=list(dict.fromkeys(commit.get("parents", [])))
        following=lanes[:column]+lanes[column+1:]
        for index, parent in enumerate(parents):
            if parent not in following:
                following.insert(min(column+index,len(following)),parent)
        connections: list[tuple[int, int]] = []
        for index, lane in enumerate(lanes):
            targets=parents if index==column else [lane]
            connections.extend((index, following.index(target)) for target in targets)
        if connections:
            grid=[" "]*(2*max(len(lanes),len(following))-1)
            for start,end in connections:
                a,b=2*start,2*end
                for position in range(min(a,b),max(a,b)+1):
                    char="|" if a==b else "\\" if b>a else "/"
                    if min(a,b)<position<max(a,b):
                        char="-" if abs(a-b)>2 else char
                    grid[position]=char if grid[position] in {" ",char} else "+"
            rows.append("".join(grid).rstrip())
        lanes=following
    if lanes:
        rows.append("界限外父提交："+" · ".join(parent[:10] for parent in lanes))
    return rows


def _conflicts(data, width):
    rows=["MERGE CONFLICT RESOLVER · 只读三方预览", ""]
    for item in data.get("files", []):
        rows.extend([safe_text(item["path"]), ""])
        panels=[]
        for side in ("base","ours","theirs"):
            stage=item.get("stages",{}).get(side)
            if stage is None:
                content="此侧不存在"
            elif "content" in stage:
                content=stage["content"]
            else:
                content=f"[{stage.get('status','未读取')}] 内容尚不可用\n/git conflicts "+item["path"]
            lines=[side.upper(), *(safe_text(content).splitlines()[:24] or ["空文本"])]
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
    rows=["GIT / "+section.upper(), observed(data), "", "/git status · /git diff · /git history · /git conflicts [path]", ""]
    if reason := _unavailable(data):
        return "\n".join([*rows, reason])
    if section=="history":
        rows.extend(["GIT LOG GRAPH · 当前 HEAD 有限历史", "", *git_graph(data.get("commits", []))])
        if not data.get("commits"):
            rows.append("暂无提交")
    elif section=="diff":
        rows.extend([f"{len(data.get('files', []))} 个已追踪文件变更", "", safe_text(data.get("diff", "")) or "无已追踪差异"])
        if data.get("untracked_paths"):
            rows.extend(["", "UNTRACKED", *["? "+path for path in data["untracked_paths"]]])
    elif section=="conflicts":
        rows.extend(_conflicts(data,width))
    else:
        rows.append(safe_text(data.get("porcelain", "")) or "工作区无已记录变更")
    return "\n".join(rows)
