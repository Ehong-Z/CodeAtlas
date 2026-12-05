"""Observed views; Pi result/log folding adapted per assets/THIRD_PARTY_NOTICES.txt."""
import json
import math
import re

from app.tui.charts import heatmap, histogram, line_chart, sparkline
from app.tui.diagrams import sequence_diagram
from app.tui.panels import file_panel, git_panel, observed, session_panel, sessions_panel, status_panel
from app.tui.state import Entry
from app.tui.text import safe_text, wrap

COMMANDS = [
    ("/settings", "编辑模型连接与系统凭据"),
    ("/model", "搜索并切换模型"),
    ("/reasoning", "推理强度"),
    ("/new", "新建会话"),
    ("/queue", "待发送消息 · 取回修改、删除或继续"),
    ("/memory", "查看长期记忆 · /memory 关键词"),
    ("/remember", "明确保存项目记忆 · /remember 内容"),
    ("/forget", "删除项目记忆 · /forget #编号 或完整内容"),
    ("/skills", "实时筛选技能；输入名称前缀，选择后填写任务"),
    ("/skill", "显式选择技能：名称 任务"),
    ("/remember-global", "明确保存个人通用偏好"),
    ("/forget-global", "删除通用记忆 · #编号 或完整内容"),
    ("/sessions", "历史会话"),
    ("/resume", "继续历史会话"),
    ("/cleanup-container", "预览遗留容器；确认令牌绑定精确容器"),
    ("/files", "浏览工作区文件"),
    ("/git", "浏览仓库变更"),
    ("/run", "执行计划、日志、测试、诊断与进程"),
    ("/status", "配置和实际检查结果 · /status check"),
    ("/help", "快捷键和数据约定"),
    ("/exit", "清理执行并退出"),
    ("/file", "预览工作区文本 · /file path"),
    ("/session", "只读浏览会话证据 · /session ID"),
    ("/tools", "工具详情 · Enter 展开"),
    ("/requests", "模型与工具请求检查"),
    ("/metrics", "运行概览与预算 · Enter 展开趋势"),
    ("/explain", "解释视图 · Enter 选择图类型"),
    ("/resolve", "冲突补丁草稿 · ours|theirs|base path"),
    ("/approve", "打开空白审批输入"),
    ("/deny", "拒绝当前操作"),
    ("/motion", "切换运行指示动画"),
]

EXPLAIN_SECTIONS = [
    ("timeline", "时间线 · 按时间浏览实际事件"),
    ("sequence", "调用时序 · 模型、工具与审批的调用顺序"),
    ("architecture", "项目架构 · 模块概览与文件依赖"),
    ("state", "操作状态 · 转换规则说明"),
    ("flow", "执行流程 · 任务与审批的固定规则"),
    ("trace", "耗时追踪 · 实际调用耗时与缺失记录"),
]




def pretty(value):
    return safe_text(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _source(data):
    return observed(data)


def _data(state, name, argument=""):
    return state.views.get(name + (":" + argument if argument else ""))


def transcript(state, width=120):
    rows = ["[较早对话已截断；仅显示最近内容]"] if state.transcript_truncated else []
    completed: list[Entry] = []

    def flush_completed():
        if len(completed) > 1:
            durations = [entry.duration_ms for entry in completed if isinstance(entry.duration_ms, (int, float)) and not isinstance(entry.duration_ms, bool) and math.isfinite(entry.duration_ms) and entry.duration_ms >= 0]
            duration = f" · {'累计' if len(durations) == len(completed) else '已记录'} {sum(durations) / 1000:.1f}s" if durations else ""
            names = " / ".join(dict.fromkeys(entry.text for entry in completed))
            if len(set(entry.text for entry in completed)) == 1:
                rows.append(f"  + {completed[0].text}  {completed[0].status} · 连续 {len(completed)} 次{duration}")
            else:
                rows.extend([f"  + 已完成 {len(completed)} 个动作{duration}", f"    ↳ {names} · /tools 查看详情"])
        elif completed:
            entry = completed[0]
            duration = f" · {entry.duration_ms:.0f}ms" if entry.duration_ms is not None else ""
            rows.append(f"  + {entry.text}  {entry.status}{duration}")
        completed.clear()

    for entry in state.entries:
        if entry.role == "tool" and entry.key not in state.expanded and entry.status in {"ok", "success", "succeeded"}:
            completed.append(entry)
            continue
        flush_completed()
        if entry.role == "tool":
            duration = f" · {entry.duration_ms:.0f}ms" if entry.duration_ms is not None else ""
            rows.append(f"  {'·' if entry.status == 'running' else '+' if entry.status in {'ok','success','succeeded'} else '!'} {entry.text}  {entry.status}{duration}")
            if entry.key in state.expanded:
                detail = state.details.get(entry.key, {})
                for kind in ("tool_arguments", "tool_result"):
                    if kind in detail:
                        rows.append(safe_text(detail[kind].get("text", "")))
        else:
            user = entry.role == "user"
            rows.append("")
            for index, line in enumerate(wrap(entry.text, max(1, width - 6)).splitlines()):
                prefix = ("❯ " if user else "● ") if index == 0 else "  "
                rows.append(prefix + line)
    flush_completed()
    return "\n".join(rows)


def approval_summary(preview):
    operation = preview.get("operation", {})
    action = operation.get("action", "operation")
    impact = "影响范围未记录"
    if action == "apply_patch" and isinstance(preview.get("diff"), str):
        files, added, removed = set(), 0, 0
        old, new = 0, 0
        for line in preview["diff"].splitlines():
            if old or new:
                if line.startswith("+"):
                    added, new = added + 1, new - 1
                elif line.startswith("-"):
                    removed, old = removed + 1, old - 1
                elif line.startswith(" "):
                    old, new = old - 1, new - 1
            elif line.startswith("+++ b/"):
                files.add(line[6:])
            else:
                hunk = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
                if hunk:
                    old, new = (int(count) if count is not None else 1 for count in hunk.groups())
        impact = f"{len(files)} 个文件 · +{added} −{removed}"
    elif action == "run_command":
        request = operation.get("arguments", {}).get("request", {})
        impact = f"本机命令 · {request.get('timeout_seconds', 30)} 秒 · 当前用户权限"
    elif action == "run_tests" and isinstance(preview.get("manifest"), dict):
        files = preview["manifest"].get("files")
        if isinstance(files, list):
            impact = f"{len(files)} 个快照文件"
    effects = preview.get("effects", {})
    scope = []
    if effects.get("workspace_modified") is True:
        scope.append("修改工作区")
    elif effects.get("workspace_modified") is False:
        scope.append("工作区不修改")
    if effects.get("execution") == "untrusted_python_tests_in_container":
        scope.append("容器内执行测试")
    if effects.get("network") == "none":
        scope.append("无网络")
    return f"等待审批 · {action} · {impact}" + ("\n" + " · ".join(scope) if scope else "")


def approval_view(preview, width):
    # OpenCode EditBody: lead with the operation and diff, keep metadata separate.
    operation = preview.get("operation", {})
    rows = [approval_summary(preview), "工作区  " + safe_text(operation.get("workspace", "未记录")), ""]
    if operation.get("action") == "run_command":
        arguments = operation.get("arguments", {})
        request = arguments.get("request", {})
        backend = arguments.get("backend", {})
        rows.extend(["命令", safe_text(request.get("command", "")), "目录  " + safe_text(request.get("cwd", ".")), "Shell  " + safe_text(backend.get("shell", "")) + " " + safe_text(backend.get("version", "")), "路径  " + safe_text(backend.get("executable", "")), "本机权限，可访问网络及工作区外文件。", ""])
    diff = preview.get("diff")
    if isinstance(diff, str) and diff:
        rows.extend(["文件差异 · + 新增 / - 删除", safe_text(diff)])
    else:
        rows.append("文件差异未提供")
    for key, label in (("manifest", "执行清单"), ("effects", "操作影响")):
        if key in preview:
            rows.extend(["", label, _detail_text(preview[key])])
    other = {key: value for key, value in preview.items() if key not in {"operation", "diff", "manifest", "effects"}}
    rows.extend(["", "操作详情", _detail_text(operation)])
    if other:
        rows.extend(["", "补充预览", json.dumps(json.loads(pretty(other)), ensure_ascii=False, indent=2)])
    return wrap("\n".join(rows), width)


def _metrics(state, width):
    def number(value):
        return type(value) in (int, float) and math.isfinite(value) and value >= 0

    events = list(state.events)
    rows = ["运行统计", "范围：当前会话已保留事件，非整个会话累计", ""]
    values = []
    for label, kind in (("模型", "model"), ("工具", "tool")):
        count = sum(e.get("type") == kind + "_started" for e in events)
        durations = [e.get("duration_ms", e.get("elapsed_ms")) for e in events if e.get("type") == kind + "_finished"]
        durations = [value for value in durations if number(value)]
        values.extend(durations)
        duration = f"{len(durations)} 个耗时样本 · 平均 {sum(durations) / len(durations) / 1000:.2f}s" if durations else "耗时未记录"
        rows.append(f"{label}调用  {count if count else '未记录'} · {duration}")
    if not values:
        rows.append("暂无运行记录" if not events else "暂无耗时样本")

    # Budgets belong to one task; never carry counters across its start boundary.
    boundary = next((i for i in range(len(events) - 1, -1, -1) if events[i].get("type") in {"turn_started", "run_started"}), None)
    current = events[boundary:] if boundary is not None else events
    if boundary is None:
        turn_id = next((e["turn_id"] for e in reversed(current) if e.get("turn_id")), None)
        current = [e for e in current if e.get("turn_id") == turn_id] if turn_id else []
        if state.last_run and (not turn_id or state.last_run.get("turn_id") == turn_id):
            current = [*current, state.last_run]
    limits: dict = next((e for e in current if e.get("type") == "run_started"), {})
    configured = state.views.get("budgets", {})
    rows.extend(["", "最近任务预算 · 已记录用量 / 上限"])
    for label, used_key, remaining_key, limit_key in (("模型轮数", "model_calls", "remaining_model_calls", "max_model_turns"), ("工具次数", "tool_calls", "remaining_tool_calls", "max_tool_calls"), ("输出字符", "output_chars", "remaining_output_chars", "max_output_chars")):
        maximum = limits.get(limit_key, configured.get(limit_key))
        used = None
        for event in reversed(current):
            value = event.get(used_key)
            if number(value) and not (used_key == "tool_calls" and event.get("type") == "model_finished"):
                used = value
                break
            remaining = event.get(remaining_key)
            if limit_key in limits and number(remaining) and number(maximum) and maximum >= remaining:
                used = maximum - remaining
                break
        usage = f"{used:g}" if used is not None else "未记录"
        limit = f"{maximum:g}" if number(maximum) else "未记录"
        percent = f" · {used / maximum:.0%}" if used is not None and number(maximum) and maximum > 0 else ""
        source = " · 配置上限" if limit_key not in limits and number(maximum) else ""
        warning = ""
        if used is not None and number(maximum) and maximum > 0:
            # ccusage limit_status, including its strict 80% warning threshold.
            warning = " · 已超预算" if used > maximum else " · 预算预警" if used > maximum * .8 else ""
        rows.append(f"{label}  {usage} / {limit}{percent}{source}{warning}")
        points = [(event.get("turn_duration_ms"), event.get(used_key)) for event in current
                  if not (used_key == "tool_calls" and event.get("type") == "model_finished")]
        points = [(elapsed, count) for elapsed, count in points if number(elapsed) and number(count)]
        if len(points) >= 2 and used is not None:
            elapsed = points[-1][0] - points[0][0]
            consumed = points[-1][1] - points[0][1]
            if elapsed > 0 and consumed > 0 and all(b[0] >= a[0] and b[1] >= a[1] for a, b in zip(points, points[1:])):
                rate = consumed / elapsed * 60000
                if not math.isfinite(rate) or rate <= 0:
                    continue
                rows.append(f"  实测速率 {rate:.1f}/分钟")
                if state.busy and number(maximum) and maximum > used and limit_key in limits:
                    seconds = (maximum - used) / rate * 60
                    rows.append(f"  按此速率估算约 {seconds:.0f} 秒耗尽；后续调用可能变化")
    rows.extend(["", "Enter 收起趋势 · Esc 返回任务" if state.metrics_expanded else "Enter 展开趋势 · Esc 返回任务"])
    if not state.metrics_expanded:
        return "\n".join(rows)

    samples = [e for e in events if e.get("type") == "model_sample"]
    rates: list[float | None] = []
    previous: dict[tuple[str | None, str | None], float] = {}
    for sample in samples:
        elapsed = sample.get("duration_ms")
        if number(elapsed):
            key=(sample.get("turn_id"),sample.get("span_id"))
            if key not in previous and rates:
                rates.append(None)
            delta = elapsed - previous.get(key, 0)
            chars=sample.get("delta_chars")
            rate = chars / delta * 1000 if number(chars) and delta > 0 else None
            rates.append(rate if number(rate) else None)
            previous[key] = elapsed
    rows.extend(["", f"调用耗时 · {len(values)} 个实际样本", sparkline(values, max(1, min(60, width - 6))), "", "可见字符速率（字符/秒；非 tokens/s）", line_chart(rates, max(1, min(55, width - 10))), "", "耗时分布", histogram(values, max(1, min(35, width - 18))), "", "工作区任务活动 · 上次读取的持久化记录"])
    activity = _data(state, "activity") or {}
    if activity.get("status") == "ok":
        rows.append(heatmap(activity.get("events", [])))
    else:
        rows.append("活动数据尚不可用；重新展开可重试。")
    if activity.get("truncated"):
        rows.append("历史扫描已截断")
    return "\n".join(rows)


def reconciliation_operations(data):
    return [operation for operation in (data or {}).get("operations", [])
            if operation.get("status") in {"unknown", "executing"} and operation.get("operation_id")]


def _reconciliation(state, selected):
    data = _data(state, "reconciliation", state.argument)
    result = _data(state, "reconciliation-result", state.argument)
    rows = ["检查操作结果 · ↑↓ 选择 · Enter 核对 · Esc 返回任务", "不会重新执行操作；快照一致不代表执行成功。", ""]
    if data is None:
        rows.append("操作记录尚未读取。" if result else "正在读取关联操作会话…")
    elif data.get("status") != "ok":
        rows.extend(["操作记录不可用", _source(data), pretty(data.get("error", {}))])
    else:
        rows.append(_source(data))
        operations = reconciliation_operations(data)
        for index, operation in enumerate(operations):
            rows.append(f"{'›' if index == selected else ' '} [{operation['status']}] {safe_text(operation.get('action', '操作'))} · {safe_text(operation['operation_id'])}")
        if not operations:
            rows.append("当前快照未包含待核对操作；不代表全部结果已确认。")
        if data.get("truncated"):
            rows.append("操作快照已截断；高级用法：/reconcile session_id operation_id")
        if operations:
            operation = operations[min(selected, len(operations) - 1)]
            identifier = operation["operation_id"]
            receipt = next((item for item in reversed(data.get("receipts", [])) if item.get("operation_id") == identifier), None)
            event_ids = {item.get("event_id") for item in data.get("events", []) if item.get("operation_id") == identifier and item.get("event_id")}
            checkpoint = next((item for item in reversed(data.get("checkpoints", [])) if item.get("event_id") in event_ids), None)
            rows.extend(["", "执行证据 · 当前读取快照", "回执  " + (pretty(receipt) if receipt else "当前快照未包含"),
                         "操作快照  " + (pretty(checkpoint) if checkpoint else "当前快照未包含")])
    if result:
        rows.extend(["", "核对结果", f"操作  {safe_text(result.get('operation_id', '未记录'))}",
                     f"状态  {safe_text(result.get('status', 'unknown'))}",
                     f"工作区核对  {safe_text(result.get('workspace_check', '未记录'))}",
                     f"当前快照哈希  {safe_text(result.get('current_snapshot_sha256') or '未记录')}",
                     "操作重放  " + ("未重放" if result.get("replayed") is False else "未记录"),
                     "结果仍待确认；继续保留保护。" if result.get("requires_reconciliation") else "清理登记已完成；原操作仍未知。请 /new 新建会话。" if result.get("status") == "abandoned" else "核对已返回；恢复会话仍须通过原有安全检查。"])
        if result.get("requires_reconciliation") and result.get("operation_id"):
            rows.append("预览遗留容器：/cleanup-container " + safe_text(state.argument) + " " + safe_text(result["operation_id"]))
    return "\n".join(rows)


def _container_cleanup(state):
    result = _data(state, "container-cleanup", state.argument)
    rows = ["遗留容器清理 · 精确确认后才删除", "原操作结果仍未知；不会重新执行。", ""]
    if result is None:
        return "\n".join([*rows, "正在核对已登记容器…"])
    rows.append("状态  " + safe_text(result.get("status", "unknown")))
    rows.append("容器状态  " + safe_text(result.get("resource_status", "未确认")))
    resource = result.get("resource")
    if isinstance(resource, dict):
        for field, label in (("container_id", "完整容器 ID"), ("name", "容器名称"), ("image", "固定镜像")):
            rows.append(label + "  " + safe_text(resource.get(field) or "未记录"))
    if result.get("requires_confirmation") is True and result.get("confirmation"):
        rows.extend(["", "确认命令", "/cleanup-container " + safe_text(result.get("session_id", "")) + " " + safe_text(result.get("operation_id", "")) + " " + safe_text(result["confirmation"])])
    if result.get("status") == "abandoned" and result.get("cleanup_confirmed") is True and result.get("requires_reconciliation") is False:
        rows.extend(["", "清理已确认；原结果仍未知。请 /new 新建会话，新操作仍需审批。"])
    if result.get("next_action") == "reconcile":
        rows.extend(["", "完成清理登记：/reconcile " + safe_text(result.get("session_id", "")) + " " + safe_text(result.get("operation_id", ""))])
    if result.get("error"):
        rows.append(pretty(result["error"]))
    return "\n".join(rows)


def _preview(text, width, *, expanded=False, limit=10, tail=False, hint="Enter 展开"):
    # Pi createResultFallback / BashExecutionComponent, counted in terminal cells.
    lines = wrap(text, max(1, width - 4)).split("\n")
    visible = lines if expanded else lines[-limit:] if tail else lines[:limit]
    rows = ["    " + line for line in visible]
    hidden = len(lines) - len(visible)
    if hidden:
        note = f"    … {'前' if tail else '后'} {hidden} 行已折叠 · {hint}"
        rows.insert(0, note) if tail else rows.append(note)
    return rows


def _detail_value(event, field):
    value = event.get(field, event.get("text", ""))
    text = safe_text(value) if isinstance(value, str) else pretty(value)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _detail_text(value):
    if isinstance(value, dict):
        return "\n".join(f"{key}  {item if isinstance(item, str) else pretty(item)}" for key, item in value.items()) or "无字段"
    return value if isinstance(value, str) else pretty(value)


def _tool_status(entry, state):
    if entry.status == "running" and not state.busy:
        return "unknown · 未记录结束结果"
    return entry.status or "unknown"


def _tool_detail(entry, state, width):
    detail = state.details.get(entry.key, {})
    expanded = entry.key in state.expanded
    rows = [f"    调用 ID  {entry.key}"] if expanded else []
    for kind, field, label, limit in (("tool_arguments", "arguments", "参数", 2), ("tool_result", "result", "结果", 10)):
        if kind not in detail:
            continue
        event = detail[kind]
        value = _detail_value(event, field)
        rows.append("  " + label)
        if kind == "tool_result" and isinstance(value, dict):
            if value.get("exit_code") is not None:
                rows.append(f"    退出码  {value['exit_code']}")
            error = value.get("error")
            if isinstance(error, dict):
                rows.append(f"    错误  {error.get('code', 'unknown')} · {safe_text(error.get('message', ''))}")
            diagnosis = value.get("diagnosis")
            if isinstance(diagnosis, dict):
                rows.append("    沙箱诊断  " + safe_text(diagnosis.get("category", "unknown")))
                if diagnosis.get("oom_killed") is True:
                    rows.append("    内存不足  Docker 已确认 OOMKilled")
            metrics = value.get("metrics")
            if isinstance(metrics, dict):
                parts = [f"{label} {safe_text(metrics[field])}{unit}" for field, label, unit in (("duration_ms", "总耗时", "ms"), ("containers_created", "容器", ""), ("docker_commands", "Docker 调用", ""), ("snapshot_bytes", "快照", "B")) if field in metrics]
                if parts:
                    rows.append("    " + " · ".join(parts))
        rows.extend(_preview(_detail_text(value), width, expanded=expanded, limit=limit))
        if event.get("truncated") or isinstance(value, dict) and value.get("truncated"):
            rows.append(f"    {label}已截断；展开仅显示保留内容。")
    if "process_output" in detail:
        rows.append("  执行日志")
        rows.extend(_preview(detail["process_output"], width, expanded=expanded, limit=20, tail=True))
        if detail.get("process_output_truncated"):
            rows.append("    较早日志已截断；仅保留末尾 24000 字符。")
        if detail.get("process_finished", {}).get("truncated"):
            rows.append("    执行端日志已截断；展开仅显示已收到内容。")
    if "tool_result" not in detail:
        rows.append("    等待工具结果。" if entry.status == "running" and state.busy else "    结果详情未记录或已从缓存淘汰。")
    return rows


def _tools(state, selected=0, width=116):
    entries = [e for e in state.entries if e.role == "tool"]
    if not entries:
        return "TOOLS\n\n暂无工具调用；实际调用后在这里查看详情。"
    rows = ["工具调用 · ↑↓ 选择 · Enter 展开／收起 · Esc 返回任务", ""]
    if state.transcript_truncated:
        rows.append("较早调用已截断；仅显示当前保留记录。")
    for index, entry in enumerate(entries):
        duration = entry.duration_ms
        elapsed = f" · {duration / 1000:.1f}s" if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0 else ""
        rows.append(f"{'›' if index == selected else ' '} {index + 1:02} {entry.text} · {_tool_status(entry, state)}{elapsed}")
        rows.extend(_tool_detail(entry, state, width))
        rows.append("")
    return "\n".join(rows)


def _run(state, width=116):
    rows = ["执行记录 · PgUp/PgDn 浏览 · Esc 返回任务", "",
            "当前  " + ("等待审批" if state.approval else "运行中" if state.busy else f"[{state.status}] · 当前无任务运行")]
    if state.error:
        rows.append("错误  " + state.error)
    rows.extend(["", "执行日志 · /tools 展开保留详情"])
    logs = []
    for key, detail in state.details.items():
        if "process_output" not in detail:
            continue
        name = next((entry.text for entry in state.entries if entry.role == "tool" and entry.key == key), "受管进程")
        rows.append("  " + name)
        rows.extend(_preview(detail["process_output"], width, expanded=key in state.expanded, limit=20, tail=True, hint="/tools 展开"))
        if detail.get("process_output_truncated"):
            rows.append("    较早日志已截断；仅保留末尾 24000 字符。")
        if detail.get("process_finished", {}).get("truncated"):
            rows.append("    执行端日志已截断；展开仅显示已收到内容。")
        logs.append(detail["process_output"])
    if not logs:
        rows.append("  暂无执行日志")
    rows.extend(["", "受管进程 · 仅显示观察到的记录"])
    starts = [e for e in state.events if e.get("type") == "process_started"]
    for event in starts:
        ended = next((e for e in reversed(state.events) if e.get("type") == "process_finished" and e.get("span_id") and e.get("span_id") == event.get("span_id")), None)
        status = ended.get("status", "unknown") if ended else "未记录结束结果"
        exit_code = f" · 退出码 {ended['exit_code']}" if ended and ended.get("exit_code") is not None else ""
        rows.append(f"  PID {event.get('pid', '未记录')} · {status}{exit_code}")
    if not starts:
        rows.append("  暂无受管进程记录")
    rows.extend(["", "测试批次 · 每项对应一次实际调用"])
    tests = [e for e in state.entries if e.role == "tool" and e.text == "run_tests"]
    rows.extend(f"  {index + 1:02} run_tests · {_tool_status(entry, state)}" for index, entry in enumerate(tests))
    if not tests:
        rows.append("  暂无测试批次")
    rows.extend(["", "操作记录"])
    operation_events = [e for e in state.events if e.get("operation_id") or e.get("type", "").startswith("approval")]
    for event in operation_events:
        rows.append(f"{event.get('type')}  {event.get('operation_id', '')}  {event.get('status', event.get('decision', ''))}")
    if not operation_events:
        rows.append("暂无受控操作")
    diagnostics = [line for log in logs for line in log.splitlines() if re.search(r"(?:^|[ :])(?:warning|error|SyntaxWarning|DeprecationWarning)(?:[ :]|$)", line, re.I)]
    rows.extend(["", "诊断 · 从保留日志提取", "\n".join(diagnostics[-100:]) or "暂无可识别诊断"])
    if len(diagnostics) > 100:
        rows.append("仅显示最近 100 行诊断。")
    if state.completion_report:
        rows.extend(["", "COMPLETION REPORT", pretty(state.completion_report)])
    elif state.last_run:
        rows.extend(["", "LAST RUN · 持久化摘要；完整完成报告未记录", pretty(state.last_run)])
    if "conflict-draft" in state.views:
        rows.extend(["", "CONFLICT DRAFT / RESULT", pretty(state.views["conflict-draft"])])
    return "\n".join(rows)


def _explain(state, section, width, height=40):
    events = list(state.events)
    if section == "architecture":
        return state.architecture.render(_data(state, "architecture"), max(1, width - 4), height)
    if section == "state":
        from app.agent.persistence import _TRANSITIONS
        labels = {"proposed": "已提议", "approved": "已批准", "executing": "执行中", "succeeded": "成功",
            "failed": "失败", "cancelled": "已取消", "unknown": "结果未知"}
        order = {name: index for index, name in enumerate(labels)}

        def ordering(status):
            return order.get(status, len(order)), status

        rows = ["操作状态 · 转换规则", "以下为允许发生的转换。", ""]
        terminals: set[str] = set()
        for source in sorted(_TRANSITIONS, key=ordering):
            targets = _TRANSITIONS[source]
            if not targets:
                continue
            destinations = " / ".join(labels.get(target, target) for target in sorted(targets, key=ordering))
            if width < 60:
                rows.extend([labels.get(source, source),
                    "  → " + wrap(destinations, max(1, width - 8)).replace("\n", "\n    ")])
            else:
                rows.append(labels.get(source, source) + "  → " + destinations)
            terminals.update(target for target in targets if not _TRANSITIONS.get(target))
        rows.extend(["", "终态：" + " / ".join(labels.get(target, target) for target in sorted(terminals, key=ordering)) + "。",
            "结果未知需要核对；取消不代表已经撤销产生的影响。", "", "实际记录：/tools 或 /session ID"])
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
        rows = ["SEQUENCE DIAGRAM · 观察到的调用顺序", ""]
        mapping = {"turn_started": ("YOU", "RUNNER"), "model_started": ("RUNNER", "MODEL"), "model_finished": ("MODEL", "RUNNER"),
                   "tool_started": ("RUNNER", "TOOL"), "tool_finished": ("TOOL", "RUNNER"),
                   "approval_required": ("GATE", "YOU"), "approval_decided": ("YOU", "GATE")}
        observed_events = [event for event in events if event.get("type") in mapping]
        if len(observed_events) > 120:
            rows.append("仅展示最近 120 个已记录调用事件。")
        messages = [(*mapping[event["type"]], event["type"] + " " + safe_text(event.get("tool_name", event.get("decision", event.get("status", "")))))
                    for event in observed_events[-120:]]
        rows.append(sequence_diagram(messages, max(1, width - 4)))
        return "\n".join(rows)
    rows = ["TIMELINE · 实际事件记录", ""]
    for event in events:
        if event.get("type") == "model_sample":
            continue
        rows.append(f"{event.get('timestamp', '未记录时间')}  {event.get('type')}  {event.get('status', '')} {event.get('tool_name', '')}")
    return "\n".join(rows) if events else "TIMELINE\n\n暂无事件记录"


def render_view(name, state, width=120, height=40, *, selected=0, file_query=""):
    if name == "chat":
        text = transcript(state, width)
    elif name == "help":
        text = "CODEATLAS · 直接输入任务\n\n" + "\n".join(f"{command:16} {description}" for command, description in COMMANDS)
        text += "\n\nEnter 发送，运行中排队 · Alt+Enter 换行 · Ctrl+P 菜单 · Tab 焦点\n队列页（/queue）：Enter 取回 · Delete 删除 · Ctrl+R 明确继续\n正文滚轮 / PgUp/PgDn 浏览 · End 返回底部并跟随（正文聚焦或草稿为空） · Esc 返回，任务输入中运行时停止\nCtrl+C 取消或清空草稿 · 连续两次 Ctrl+C 安全退出"
    elif name == "queue":
        rows = [f"待发送 {len(state.pending_messages)} · 未发送内容只保留在本次进程", ""]
        if state.queue_paused:
            rows.extend(["已暂停 · " + state.queue_paused, ""])
        for index, item in enumerate(state.pending_messages):
            rows.append(("› " if index == selected else "  ") + "未发送 · " + item["text"].replace("\n", " ↵ "))
        if not state.pending_messages:
            rows.append("暂无待发送消息。")
        rows.extend(["", "↑↓ 选择 · Enter 取回修改 · Delete 删除 · Ctrl+R 继续 · Esc 返回"])
        text = "\n".join(rows)
    elif name == "tools":
        text = _tools(state, selected, max(1, width - 4))
    elif name == "run":
        text = _run(state, max(1, width - 4))
    elif name == "metrics":
        text = _metrics(state, width)
    elif name == "reconciliation":
        text = _reconciliation(state, selected)
    elif name == "container-cleanup":
        text = _container_cleanup(state)
    elif name == "requests":
        rows = ["API REQUEST INSPECTOR · 脱敏元信息，正文不留存", ""]
        for key, detail in state.details.items():
            if "model_request" in detail:
                rows.extend([key, pretty(detail["model_request"]), ""])
            if "tool_arguments" in detail:
                rows.extend([key, safe_text(detail["tool_arguments"].get("text", "")), ""])
        text = "\n".join(rows) if len(rows) > 2 else "API REQUEST INSPECTOR\n\n暂无请求记录；端点配置不代表连接成功。"
    elif name == "explain":
        text = _explain(state, state.argument or "timeline", width, height)
    elif name == "git":
        text=git_panel(_data(state,name,state.argument or "status"), (state.argument or "status").partition(" ")[0], width)
    elif name in {"files","file"}:
        text=file_panel(_data(state,name,state.argument),selected=selected,preview=name=="file",query=file_query)
    elif name == "sessions":
        text=sessions_panel(_data(state,name,state.argument),selected=selected,width=max(1,width-4))
    elif name == "session":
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
