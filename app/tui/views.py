"""Original character UI with on-demand views backed by actual observations."""
import json
import re

from app.tui.charts import donut, heatmap, histogram, line_chart, sparkline
from app.tui.panels import file_panel, git_panel, observed, session_panel, sessions_panel, status_panel
from app.tui.text import safe_text, wrap

COMMANDS = [
    ("/view", "全部视图与效果"), ("/tools", "工具详情 · Enter 展开"),
    ("/run", "执行计划、日志、测试、诊断与进程"), ("/requests", "模型与工具请求检查"),
    ("/files", "工作区文件树 · /files path"), ("/git", "status / diff / history / conflicts"),
    ("/file", "预览工作区文本 · /file path"),
    ("/sessions", "本地会话列表 · /session ID 只读浏览"),
    ("/session", "只读浏览会话证据 · /session ID"),
    ("/metrics", "预算、趋势、分布与任务活动"), ("/status", "配置和实际检查结果 · /status check"),
    ("/explain", "architecture / sequence / state / flow / timeline / trace"),
    ("/new", "新建会话"), ("/resume", "核对后恢复聊天 · /resume ID"),
    ("/recover", "只读检查恢复证据 · /recover ID"), ("/reconcile", "核对操作 · session ID + operation ID"),
    ("/resolve", "冲突补丁草稿 · ours|theirs|base path"), ("/approve", "打开空白审批输入"), ("/deny", "拒绝当前操作"),
    ("/motion", "切换动画；静态罗盘朝北"), ("/help", "快捷键和数据约定"), ("/exit", "清理执行并退出"),
]

EFFECTS = [
    ("欢迎", "Gimbal Gyroscope / Spinning Gold Coin / Extruded Word Spin"),
    ("会话", "Chat Thread / Terminal Session / Spinner Set"),
    ("导航", "Command Palette / Inbox List / Modal Dialog / Form Validation Errors"),
    ("仓库", "File Tree / Git Log Graph / Merge Conflict Resolver"),
    ("运行", "Infra Plan and Apply / Test Suite Dots / Compiler Warnings / Process Tree Live"),
    ("请求", "API Request Inspector"),
    ("指标", "Sparkline Panel / Status Page / Donut Chart / Live Line Chart / Contribution Heatmap / Histogram"),
    ("解释", "Architecture Map / Sequence Diagram / State Machine / Flowchart / Timeline / Trace Span Waterfall"),
]


def pretty(value):
    return safe_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _source(data):
    return observed(data)


def _data(state, name, argument=""):
    return state.views.get(name + (":" + argument if argument else ""))


def transcript(state):
    rows = ["[较早对话已截断；仅显示最近内容]"] if state.transcript_truncated else []
    last_tool = None
    repeated = 0
    for entry in state.entries:
        if entry.role == "tool":
            compact = entry.key not in state.expanded and entry.status in {"ok", "success", "succeeded"} and entry.text in {"read_file", "list_files", "search_text", "git_status", "git_diff"}
            if compact and last_tool == (entry.text, entry.status):
                repeated += 1
                rows[-1] = rows[-1].split(" · 连续")[0] + f" · 连续 {repeated + 1} 次"
                continue
            repeated = 0
            last_tool = (entry.text, entry.status) if compact else None
            duration = f" · {entry.duration_ms:.0f}ms" if entry.duration_ms is not None else ""
            rows.append(f"  {'·' if entry.status == 'running' else '+' if entry.status in {'ok','success','succeeded'} else '!'} {entry.text}  {entry.status}{duration}")
            if entry.key in state.expanded:
                detail = state.details.get(entry.key, {})
                for kind in ("tool_arguments", "tool_result"):
                    if kind in detail:
                        rows.append(safe_text(detail[kind].get("text", "")))
        else:
            last_tool = None
            label = "YOU" if entry.role == "user" else "CODEATLAS"
            rows.extend(["", label, entry.text, ""])
    return "\n".join(rows)


def _metrics(state, width):
    events = list(state.events)
    model = [e.get("duration_ms", e.get("elapsed_ms")) for e in events if e.get("type") == "model_finished"]
    tools = [e.get("duration_ms", e.get("elapsed_ms")) for e in events if e.get("type") == "tool_finished"]
    values = [float(v) for v in [*model, *tools] if isinstance(v, (float, int))]
    samples = [e for e in events if e.get("type") == "model_sample"]
    rates: list[float | None] = []
    previous: dict[tuple[str | None, str | None], float] = {}
    for sample in samples:
        current = sample.get("duration_ms")
        if isinstance(current, (int, float)):
            key=(sample.get("turn_id"),sample.get("span_id"))
            if key not in previous and rates:
                rates.append(None)
            delta = current - previous.get(key, 0)
            chars=sample.get("delta_chars")
            rates.append(chars / delta * 1000 if isinstance(chars,(int,float)) and delta > 0 else None)
            previous[key] = current
    budget = state.views.get("budgets", {})
    rows = ["RUN METRICS", "", f"调用耗时 · {len(values)} 个实际样本", sparkline(values, min(60, width - 6)), "", "可见字符速率（字符/秒；非 tokens/s）", line_chart(rates, min(55, width - 10)), "", "预算用量"]
    for label, used_key, remaining_key, limit_key in (("模型轮数", "model_calls", "remaining_model_calls", "max_model_turns"), ("工具次数", "tool_calls", "remaining_tool_calls", "max_tool_calls"), ("输出字符", "output_chars", "remaining_output_chars", "max_output_chars")):
        maximum = budget.get(limit_key)
        observed: dict = next((e for e in reversed(events) if used_key in e or remaining_key in e), {})
        used = observed.get(used_key)
        if used is None and maximum is not None and remaining_key in observed:
            used = max(0, maximum - observed[remaining_key])
        rows.extend([label, donut(used, maximum), ""])
    rows.extend(["耗时分布", histogram(values, min(35, width - 18)), ""])
    activity = _data(state, "activity") or {}
    rows.append(heatmap(activity.get("events", [])))
    if activity.get("truncated"):
        rows.append("历史扫描已截断")
    return "\n".join(rows)


def _tools(state, selected=0):
    entries = [e for e in state.entries if e.role == "tool"]
    if not entries:
        return "TOOLS\n\n暂无工具调用；实际调用后在这里查看详情。"
    rows = ["TOOLS  ↑↓ 选择 · Enter 展开／收起", ""]
    for index, entry in enumerate(entries):
        rows.append(f"{'>' if index == selected else ' '} {index + 1:02} {entry.text} · {entry.status}")
        rows.append(f"    call_id {entry.key}")
        if entry.key in state.expanded:
            detail = state.details.get(entry.key)
            if detail:
                for kind in ("tool_arguments", "tool_result"):
                    if kind in detail:
                        rows.extend([kind, safe_text(detail[kind].get("text", ""))])
                if "process_output" in detail:
                    rows.extend(["受管进程日志", detail["process_output"]])
            else:
                rows.append("历史仅保存摘要；完整详情未记录。")
    return "\n".join(rows)


def _run(state):
    rows = ["PLAN → PREVIEW → APPROVE → EXECUTE → RECEIPT", "实际操作状态", ""]
    operation_events = [e for e in state.events if e.get("operation_id") or e.get("type", "").startswith("approval")]
    for event in operation_events:
        rows.append(f"{event.get('type')}  {event.get('operation_id', '')}  {event.get('status', event.get('decision', ''))}")
    if not operation_events:
        rows.append("暂无受控操作")
    rows.extend(["", "TEST BATCHES · 每个点对应一次实际测试批次"])
    tests = [e for e in state.entries if e.role == "tool" and e.text == "run_tests"]
    rows.append(" ".join("+" if e.status == "succeeded" else "x" if e.status == "failed" else "?" for e in tests) or "暂无测试批次")
    rows.extend(["", "PROCESS TREE · 仅显示观察到的受管进程"])
    starts = [e for e in state.events if e.get("type") == "process_started"]
    for event in starts:
        ended = next((e for e in reversed(state.events) if e.get("type") == "process_finished" and e.get("span_id") == event.get("span_id")), None)
        rows.append(f"  +-- PID {event.get('pid')}  {ended.get('status', 'finished') if ended else 'running'}  call {event.get('call_id', '')}")
    if not starts:
        rows.append("暂无受管进程记录")
    logs = "\n".join(d.get("process_output", "") for d in state.details.values())
    diagnostics = [line for line in logs.splitlines() if re.search(r"(?:^|[ :])(?:warning|error|SyntaxWarning|DeprecationWarning)(?:[ :]|$)", line, re.I)]
    rows.extend(["", "DIAGNOSTICS · 从实际日志提取", "\n".join(diagnostics[:100]) or "暂无可识别诊断", "", "TERMINAL SESSION", logs or "暂无执行日志"])
    if state.completion_report:
        rows.extend(["", "COMPLETION REPORT", pretty(state.completion_report)])
    elif state.last_run:
        rows.extend(["", "LAST RUN · 持久化摘要；完整完成报告未记录", pretty(state.last_run)])
    if "conflict-draft" in state.views:
        rows.extend(["", "CONFLICT DRAFT / RESULT", pretty(state.views["conflict-draft"])])
    return "\n".join(rows)


def _explain(state, section, width):
    events = list(state.events)
    if section == "architecture":
        data = _data(state, "architecture")
        if not data:
            return "ARCHITECTURE MAP\n\n静态导入关系尚未分析；/explain architecture 开始有界扫描。"
        rows = ["ARCHITECTURE MAP · Python 静态导入关系", _source(data), ""]
        for edge in data.get("edges", [])[:200]:
            rows.append(f"{edge['source']} ──> {edge['target']}" + (" [外部]" if edge.get("external") else ""))
        if not data.get("edges"):
            rows.append("暂无导入关系")
        if data.get("cycles"):
            rows.extend(["", "静态循环", pretty(data["cycles"])])
        if data.get("errors"):
            rows.extend(["解析限制", pretty(data["errors"])])
        return "\n".join(rows)
    if section == "state":
        from app.harness.persistence import _TRANSITIONS
        rows = ["STATE MACHINE · 已定义的操作转换", ""]
        for source, targets in _TRANSITIONS.items():
            rows.append(f"[{source}] ──> " + " / ".join(sorted(targets)))
        rows.append(f"\n当前聊天状态 [{state.status}] · 该状态与单个操作状态分开记录")
        return "\n".join(rows)
    if section == "flow":
        return "EXECUTION FLOW · 产品实际执行规则\n\n任务 → 模型 → 只读工具 → 回答\n           └→ 受控操作提案 → 完整预览\n                              ├→ 拒绝 → denied\n                              └→ 精确批准 → 快照核对 → 执行\n                                                ├→ 回执 → succeeded / failed\n                                                └→ 结果不明 → unknown → 核对\n\n恢复不重放操作，旧审批不会恢复。"
    if section == "trace":
        spans = [e for e in events if e.get("span_id") and e.get("type", "").endswith("finished")]
        rows = ["TRACE SPAN WATERFALL · 实际跨度；缺终点不推断完成", ""]
        started = {e.get("span_id"): e for e in events if e.get("type", "").endswith("started")}
        known = [e for e in spans if isinstance(e.get("duration_ms"), (int, float))]
        columns=max(1,min(45,width-8))
        maximum = max([e.get("turn_duration_ms",e["duration_ms"]) for e in known] or [1]) or 1
        previous_turn=None
        for event in known:
            start = started.get(event["span_id"], {})
            if event.get("turn_id") != previous_turn:
                rows.append("turn "+str(event.get("turn_id", "未记录")))
                previous_turn=event.get("turn_id")
            offset = start.get("turn_duration_ms")
            if not isinstance(offset,(int,float)):
                end=event.get("turn_duration_ms")
                offset=max(0,end-event["duration_ms"]) if isinstance(end,(int,float)) else None
            rows.append(f"{event.get('tool_name', event.get('type', 'span'))} {event['duration_ms']:.0f}ms")
            if offset is None:
                rows.append("  起点未记录；不推断时间位置")
            else:
                left=min(columns-1,round(offset/maximum*columns))
                length=min(columns-left,max(1,round(event["duration_ms"]/maximum*columns)))
                rows.append("  |" + " "*left + "#"*length + f"  +{offset:.0f}ms")
            rows.append(f"  span {event['span_id']} · parent {event.get('parent_span_id', 'root')}")
        finished = {e.get("span_id") for e in spans}
        for span_id, start in started.items():
            if span_id not in finished:
                rows.append(f"{start.get('tool_name', start.get('type'))} · 未记录终点 / 结果未知 · {span_id}")
        if not started:
            rows.append("暂无跨度记录")
        return "\n".join(rows)
    if section == "sequence":
        rows = ["SEQUENCE DIAGRAM · 观察到的调用顺序", "", "YOU          RUNNER          MODEL          TOOL / GATE"]
        mapping = {"turn_started": "YOU ───────> RUNNER", "model_started": "             RUNNER ───────> MODEL", "model_finished": "             RUNNER <─────── MODEL", "tool_started": "             RUNNER ──────────────────────> TOOL", "tool_finished": "             RUNNER <────────────────────── TOOL", "approval_required": "YOU <───────────────────────────────────── GATE", "approval_decided": "YOU ─────────────────────────────────────> GATE"}
        rows.extend(mapping[e["type"]] + " " + safe_text(e.get("tool_name", e.get("status", ""))) for e in events if e.get("type") in mapping)
        if len(rows) == 4:
            rows.append("暂无调用记录")
        return "\n".join(rows)
    rows = ["TIMELINE · 实际事件记录", ""]
    for event in events:
        if event.get("type") == "model_sample":
            continue
        rows.append(f"{event.get('timestamp', '未记录时间')}  {event.get('type')}  {event.get('status', '')} {event.get('tool_name', '')}")
    return "\n".join(rows) if events else "TIMELINE\n\n暂无事件记录"


def render_view(name, state, width=120, height=40, *, selected=0):
    if name == "chat":
        text = transcript(state)
    elif name in {"view", "help"}:
        text = "CODEATLAS · 直接输入任务\n\n" + "\n".join(f"{command:16} {description}" for command, description in COMMANDS)
        text += "\n\nEnter 发送 · Alt+Enter 换行 · Ctrl+P 菜单 · Tab 焦点\nPgUp/PgDn 滚动 · End 跟随 · Esc 返回 · Ctrl+C 取消\n\n全部 30 项视觉参考（自行绘制）\n" + "\n".join(f"{label}: {effects}" for label, effects in EFFECTS)
    elif name == "tools":
        text = _tools(state, selected)
    elif name == "run":
        text = _run(state)
    elif name == "metrics":
        text = _metrics(state, width)
    elif name == "requests":
        rows = ["API REQUEST INSPECTOR · 脱敏元信息，正文不留存", ""]
        for key, detail in state.details.items():
            if "model_request" in detail:
                rows.extend([key, pretty(detail["model_request"]), ""])
            if "tool_arguments" in detail:
                rows.extend([key, safe_text(detail["tool_arguments"].get("text", "")), ""])
        text = "\n".join(rows) if len(rows) > 2 else "API REQUEST INSPECTOR\n\n暂无请求记录；端点配置不代表连接成功。"
    elif name == "explain":
        text = _explain(state, state.argument or "timeline", width)
    elif name == "git":
        text=git_panel(_data(state,name,state.argument or "status"), (state.argument or "status").partition(" ")[0], width)
    elif name in {"files","file"}:
        text=file_panel(_data(state,name,state.argument),selected=selected,preview=name=="file")
    elif name == "sessions":
        text=sessions_panel(_data(state,name,state.argument),selected=selected)
    elif name in {"session","recover"}:
        text=session_panel(_data(state,name,state.argument))
    elif name == "status":
        text=status_panel(_data(state,name,state.argument),state)
    else:
        key = name + (":" + state.argument if state.argument else "")
        data = state.views.get(key)
        rows = [name.upper(), ""]
        rows.append(_source(data))
        rows.append(pretty(data) if data is not None else "正在读取；运行中只显示已采集快照。")
        text = "\n".join(rows)
    return wrap(text, max(1, width - 4))
