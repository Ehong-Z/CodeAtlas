"""Terminal I/O and focus; file-search UI adapted from agent-stuff/files.ts.

CodeAtlas changes and upstream licenses: assets/THIRD_PARTY_NOTICES.txt.
"""
import asyncio
import os
import sys
import time
from pathlib import PurePosixPath

from prompt_toolkit import Application
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings, merge_key_bindings
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.layout import HSplit, VSplit, Layout, Window, ConditionalContainer, DynamicContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.defaults import create_output
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from app.core.version import build_info
from app.agent.skills import SkillStore
from app.tui.banner import WORDMARK, banner_fragments
from app.tui.controller import TuiController
from app.tui.model_settings import ModelSettingsPanel
from app.tui.palette import filter_commands, filter_skills
from app.tui.panels import GIT_SECTIONS, file_entries
from app.tui.sessions import SessionPicker
from app.tui.state import TerminalState
from app.tui.startup_status import startup_labels, footer_line
from app.tui.text import cell_width, fit, safe_text, wrap
from app.tui.views import COMMANDS, EXPLAIN_SECTIONS, approval_summary, approval_view, reconciliation_operations, render_view

STYLE = Style.from_dict({
    "": "bg:default #d4d4d4", "header": "#a8a8a8", "input": "bg:default #eeeeee",
    "input-rule": "bg:default #444444",
    "hint": "#8a8a8a", "rule": "#444444", "title": "bold #ffffff",
    "palette": "#929292", "palette.selected": "bold #eeeeee bg:#242424",
    "approval": "bold #ffffff", "error": "#ffffff", "scrollbar.background": "#292929",
    "scrollbar.button": "#888888", "text-area.prompt": "bold #eeeeee",
})

ARGUMENT_COMMANDS = {"/file", "/session", "/resolve", "/remember", "/forget", "/remember-global", "/forget-global", "/skills", "/skill", "/cleanup-container"}


class _BodyLexer(Lexer):
    def __init__(self, lines):
        self.lines = tuple(tuple(line) for line in lines)

    def lex_document(self, document):
        def get_line(line_number):
            return list(self.lines[line_number]) if 0 <= line_number < len(self.lines) else []
        return get_line


class _BodyControl(BufferControl):
    def __init__(self, body, state):
        super().__init__(buffer=body.buffer, lexer=body.control.lexer,
            input_processors=body.control.input_processors, focusable=True)
        self.state = state

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type in {MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN}:
            self.state.follow = False
        return super().mouse_handler(mouse_event)


class TerminalUI:
    def __init__(self, workspace, config, backend, *, store=None, model_factory=None, input=None, output=None, model_settings=None):
        self.workspace, self.config, self.store = workspace, config, store
        self.model_settings = model_settings
        self._settings_open = False
        self._sessions_open = False
        self.state = TerminalState(animate=os.environ.get("CODEATLAS_REDUCED_MOTION", "").lower() not in {"1", "true", "yes"})
        self.state.views.update({"model_name": config.model_name, "model_configured": bool(config.model_endpoint), "persistence": store is not None,
            "budgets": {"max_model_turns": config.max_model_turns, "max_tool_calls": config.max_tool_calls, "max_output_chars": config.max_output_chars}})
        self.controller = TuiController(workspace, config, backend, store=store, model_factory=model_factory, model_settings=model_settings)
        self.started = time.monotonic()
        self.palette_open = False
        self.reasoning_open = False
        self._skill_entries: list[dict] | None = None
        self.palette_index = 0
        self._menu_document = None
        self._changing_menu = False
        self.tool_index = 0
        self.row_index = 0
        self.approval_visible = True
        self._approval_id = None
        self.denying = False
        self._activity_task = None
        self._indicator_started = None
        self._shutdown_requested = False
        self._queue_exit_confirmation = None
        self._last_document = ""
        self._last_selection: tuple | None = None
        self._last_body_fragments = None
        self._file_locations = {}
        self._architecture_restore = None
        self.file_search = TextArea(multiline=False, height=1, wrap_lines=False, prompt="筛选 ❯ ", name="file-search")
        self.file_search.buffer.on_text_changed += lambda _: self._file_filter_changed()
        self.body = TextArea(read_only=True, scrollbar=False, wrap_lines=True, focusable=True, name="conversation", text="")
        self.body.window.always_hide_cursor = Condition(lambda: True)
        self.body.control = _BodyControl(self.body, self.state)
        self.body.window.content = self.body.control
        self.draft = TextArea(multiline=True, height=Dimension(min=1, max=5), dont_extend_height=True,
            style="class:input", name="task-input")
        self.approval = TextArea(multiline=False, height=1, prompt="审批 › ", style="class:approval", name="approval-input")
        self.denial = TextArea(multiline=False, height=1, prompt="原因 › ", name="denial-input")
        self.draft.buffer.on_text_changed += lambda _: self._filter_changed()
        header = ConditionalContainer(Window(FormattedTextControl(self._header), height=1, style="class:header"),
            filter=Condition(lambda: not (self.state.welcome and self.state.view == "chat")))
        footer = Window(FormattedTextControl(self._footer), height=1, wrap_lines=False, style="class:hint")
        status = ConditionalContainer(
            Window(FormattedTextControl(self._status), height=1, wrap_lines=False, style="class:hint"),
            filter=Condition(lambda: bool(self._status())))
        approval_panel = ConditionalContainer(HSplit([
            Window(FormattedTextControl(self._approval_label), height=lambda: len(self._approval_label().splitlines())),
            DynamicContainer(lambda: self.denial if self.denying else self.approval),
            Window(FormattedTextControl(lambda: "Enter 确认拒绝 · 原因可留空，最多 2000 字 · Esc 返回审批" if self.denying else "精确输入 approve <完整 ID> · /deny 拒绝 · Esc 收起；收起不会批准"), height=1, style="class:hint")]),
            filter=Condition(lambda: self.state.approval is not None and self.approval_visible))
        root = HSplit([header,
            ConditionalContainer(self.file_search, filter=Condition(lambda: self.state.view == "files")),
            self.body, approval_panel, status,
            ConditionalContainer(Window(FormattedTextControl(self._queue_preview), height=self._queue_height,
                wrap_lines=False, style="class:hint"), filter=Condition(lambda: bool(self.state.pending_messages))),
            ConditionalContainer(Window(FormattedTextControl(self._palette_rows), height=self._palette_height,
                wrap_lines=False, style="class:palette"), filter=Condition(lambda:self.palette_open and self._skill_query() is not None)),
            Window(height=1, char="─", style="class:input-rule"),
            VSplit([Window(FormattedTextControl("❯ "), width=2), self.draft, Window(width=1)], height=self._editor_height, style="class:input"),
            Window(height=1, char="─", style="class:input-rule"),
            ConditionalContainer(Window(FormattedTextControl(self._palette_rows), height=self._palette_height,
                wrap_lines=False, style="class:palette"), filter=Condition(lambda:self.palette_open and self._skill_query() is None)), footer])
        self.settings_panel = ModelSettingsPanel(self)
        self.session_picker = SessionPicker(self)
        frame = VSplit([Window(width=self._inset), DynamicContainer(lambda: self.settings_panel.container if self._settings_open else self.session_picker.container if self._sessions_open else root), Window(width=self._inset)])
        self.app = Application(layout=Layout(frame, focused_element=self.draft), key_bindings=self._keys(), full_screen=True,
            input=input, output=output if output is not None else create_output(stdout=sys.stderr), style=STYLE,
            min_redraw_interval=.03, before_render=self._before_render,
            mouse_support=True, erase_when_done=True, cursor=CursorShape.BLOCK)
        self.controller.notify = self.app.invalidate

    def _size(self):
        size = self.app.output.get_size()
        return max(1, size.columns - 2 * self._inset()), size.rows

    def _inset(self):
        return 1 if self.app.output.get_size().columns >= 20 else 0

    def _header(self):
        frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        elapsed = max(0, time.monotonic() - self._indicator_started) if self._indicator_started is not None else 0
        spinner = frames[int(elapsed / .08) % len(frames)] if self.state.animate else "·"
        activity = "  等待审批" if self.state.approval else f"  {spinner} 运行中" if self.controller.active.is_set() else ""
        context = "" if self.state.view == "chat" else "  / " + safe_text(self.state.view.upper())
        if self.state.argument:
            context += " / " + safe_text(self.state.argument)
        return [("class:title", "CodeAtlas"), ("", "  v" + build_info()["version"] + context + activity)]

    def _sync_activity(self):
        # Pi Loader: reset on start, 80ms frames, no idle/static/approval timer.
        running = self.controller.active.is_set() and not self.state.approval and not self.state.closing and self.state.animate
        if not running:
            if self._activity_task is not None:
                self._activity_task.cancel()
                self._activity_task = None
            self._indicator_started = None
        elif self.app.is_running and (self._activity_task is None or self._activity_task.done()):
            self._indicator_started = time.monotonic()
            self._activity_task = self.app.create_background_task(self._refresh_activity())

    async def _refresh_activity(self):
        while self.controller.active.is_set() and not self.state.approval and not self.state.closing and self.state.animate:
            await asyncio.sleep(.08)
            self.app.invalidate()

    def _editor_height(self):
        width, height = self._size()
        approval_height = len(self._approval_label().splitlines()) + 2 if self.state.approval is not None and self.approval_visible else 0
        header_height = not (self.state.welcome and self.state.view == "chat")
        available = max(1, height - 4 - header_height - bool(self._status()) - approval_height - self._queue_height())
        return min(available, self.draft.window.preferred_height(max(1, width - 3), 5).preferred)

    def _queue_height(self):
        if not self.state.pending_messages:
            return 0
        height = self._size()[1]
        approval_height = len(self._approval_label().splitlines()) + 2 if self.state.approval is not None and self.approval_visible else 0
        available = height - 5 - (not (self.state.welcome and self.state.view == "chat")) - bool(self._status()) - approval_height
        return min(3, max(1, height - 10), max(0, available), 1 + len(self.state.pending_messages))

    def _queue_preview(self):
        messages = self.state.pending_messages
        width, _ = self._size()
        visible = max(0, self._queue_height() - 1)
        remaining = max(0, len(messages) - visible)
        label = f"待发送 {len(messages)} · /queue" + (" · 已暂停" if self.state.queue_paused else "")
        if remaining:
            label += f" · 另 {remaining} 条"
        return "\n".join(fit(line, width, pad=False) for line in [label,
            *("  未发送 · " + item["text"].replace("\n", " ↵ ") for item in messages[:visible])])

    def _status(self):
        if self.state.closing:
            status = "正在取消并等待执行清理与会话保存…"
        else:
            notice = self.state.notice
            rules = self.state.view == "explain" and self.state.argument == "state"
            if rules and not self.state.error and not self.state.approval and notice.startswith("检查完成；显示实际采集时间"):
                notice = ""
            status = self.state.error or notice
            if self.state.error and notice and notice != self.state.error:
                status = f"{self.state.error}: {notice}"
            if not status:
                status = "结果待核对 · 草稿可编辑" if self.state.status in {"unknown","conflict"} else "运行中 · 草稿可编辑" if self.controller.active.is_set() else ""
                if self.state.status not in {"unknown", "conflict"} and self.controller.active.is_set() and self.state.busy_started_at is not None:
                    elapsed = max(0, time.monotonic() - self.state.busy_started_at)
                    if elapsed >= 1:
                        status = f"{'仍在运行' if elapsed >= 10 else '运行中'} · 已用时 {elapsed:.1f}s · 草稿可编辑"
            if rules and not status:
                status = "规则说明 · Esc 返回"
        if self.state.status == "unknown" and self.state.operation_session_id and not self.state.closing:
            status = "/reconcile 检查操作结果 · " + status
        width, _ = self._size()
        return fit(" " + status, width, pad=False) if status else ""

    def _footer(self):
        width, _ = self._size()
        model = startup_labels(model_name=f"{self.config.model_name} · {self.config.model_reasoning_effort or 'default'}", model_configured=bool(self.config.model_endpoint),
            model_status=self.state.model_status)["model"]
        return footer_line(self.workspace, model, width)

    def _approval_label(self):
        preview = self.state.approval or {}
        operation = preview.get("operation", {})
        width, _ = self._size()
        label = "拒绝此操作 · 尚未提交" if self.denying else approval_summary(preview)
        return wrap(label + "\n操作 ID " + str(operation.get("operation_id", "")), max(1,width-4))

    def _open_denial(self, reason=""):
        if not self.state.approval:
            self.state.notice = "没有等待审批的操作。"
            return False
        if not self.denying:
            self.denial.text = reason
        self.denying, self.approval_visible = True, True
        self.state.view, self.state.argument = "approval", ""
        self.app.layout.focus(self.denial)
        return True

    def _welcome(self, width, height):
        return "\n".join("".join(text for _, text in row) for row in self._welcome_fragments(width, height))

    def _welcome_fragments(self, width, height):
        status = startup_labels(model_name=self.config.model_name, model_configured=bool(self.config.model_endpoint),
            model_status=self.state.model_status, session_status=self.state.session_status, backend=self.state.backend_status)
        name = os.path.basename(os.path.normpath(str(self.workspace))) or str(self.workspace)
        width = max(1, width - 2)
        brand_width = max(map(cell_width, WORDMARK))
        full_brand = width >= brand_width and height >= 20
        details = ["v" + build_info()["version"], "工作区  " + safe_text(name), "",
            "模型  " + status["model"], "会话  " + status["session"], "执行  " + status["execution"]]
        rows: list[list[tuple[str, str]]] = [[("", "")]]
        if full_brand:
            rows.extend(banner_fragments(line, index) for index, line in enumerate(WORDMARK))
            rows.append([("", "")])
        else:
            details[0] = "CodeAtlas  " + details[0]
        rows.extend([("#959595", fit(text, width))] for text in details)
        return rows

    def _filter_changed(self):
        self._queue_exit_confirmation = None
        if self._changing_menu:
            return
        self.palette_index = 0
        if self.palette_open:
            if not self.draft.text.startswith("/") or "\n" in self.draft.text:
                self._close_palette(restore=False)
            elif self.reasoning_open and self.draft.text.partition(" ")[0] != "/reasoning":
                self.reasoning_open = False
        elif self.draft.text.startswith("/") and not self.draft.text.startswith("/skill ") and "\n" not in self.draft.text:
            self._menu_document = Document("")
            self.palette_open = True
        self._sync_skill_entries()

    def _skill_query(self):
        command, separator, argument = self.draft.text.partition(" ")
        if command == "/skills" and separator and "\n" not in argument and argument.strip() != "--diagnostics":
            return argument.strip()
        return None

    def _explain_query(self):
        command, separator, argument = self.draft.text.partition(" ")
        return argument.strip() if command == "/explain" and separator and "\n" not in argument else None

    def _sync_skill_entries(self):
        if not self.palette_open or self._skill_query() is None:
            self._skill_entries = None
        elif self._skill_entries is None:
            self._skill_entries = list(SkillStore(self.workspace).entries.values())

    def _menu_text(self, text):
        self._changing_menu = True
        try:
            self.draft.buffer.document = Document(text, len(text))
        finally:
            self._changing_menu = False
        self._sync_skill_entries()

    def _filtered_commands(self):
        explain_query = self._explain_query()
        if explain_query is not None:
            return [("/explain " + section, description) for section, description in filter_commands(EXPLAIN_SECTIONS, explain_query)]
        skill_query = self._skill_query()
        if skill_query is not None:
            return filter_skills(self._skill_entries or [], skill_query)
        query = self.draft.text.strip().lstrip("/").lower()
        if self.reasoning_open:
            query = query.partition(" ")[2]
            items = [(level, description) for level, description in self.model_settings.reasoning_choices()]
            return [("/reasoning " + level, description) for level, description in filter_commands(items, query)]
        first = query.partition(" ")[0]
        items = COMMANDS
        if first == "reconcile" or self.state.status == "unknown" and self.state.operation_session_id:
            items = [*items, ("/reconcile", "检查操作结果")]
        exact = [(command, description) for command, description in items if command == "/"+first]
        if " " in query and exact:
            return exact
        return filter_commands(items, query)

    def _palette_height(self):
        return len(self._palette_lines())

    def _palette_lines(self):
        matches = self._filtered_commands()
        width, height = self._size()
        approval_height = 4 if self.state.approval is not None and self.approval_visible else 0
        budget = min(12, max(1, height - self._editor_height() - 5 - bool(self._status()) - approval_height - self._queue_height()))
        if self._skill_query() is not None:
            visible = min(8, budget - 2 if budget >= 3 else budget)
            self.palette_index = self.palette_index % len(matches) if matches else 0
            start = max(0, min(self.palette_index - visible // 2, len(matches) - visible))
            rows = []
            if budget >= 3:
                rows.append(("class:hint", fit(f"技能 · 匹配 {len(matches)} 个 · {self.palette_index + 1 if matches else 0}/{len(matches)}", width, pad=False)))
            for index in range(start, min(start + visible, len(matches))):
                command, description = matches[index]
                name = command.split(":", 1)[1]
                selected = index == self.palette_index
                label = fit(name, min(32, max(8, width // 2)))
                rows.append(("class:palette.selected" if selected else "class:palette", fit(f"{'› ' if selected else '  '}{label} {description}", width, pad=False)))
            if not matches:
                rows.append(("class:hint", fit("没有匹配的技能", width, pad=False)))
            if budget >= 3:
                rows.append(("class:hint", fit("↑↓ 选择 · PgUp/PgDn 翻页 · Tab/Enter 填入 · Esc 关闭", width, pad=False)))
            return rows
        if not matches:
            return [("class:hint", fit("  没有匹配命令", width, pad=False))]
        self.palette_index %= len(matches)
        column = min(56, max(20, int((width - 2) * .4)))

        def shorten(text, cells):
            return text if cell_width(text) <= cells else fit(text, cells - 1, pad=False) + "…"

        entries = []
        for index, (command, description) in enumerate(matches):
            label = command
            if self._explain_query() is not None:
                label, _, description = description.partition(" · ")
                description = command.partition(" ")[2] + " · " + description
            elif self.reasoning_open:
                level = command.partition(" ")[2]
                label = ("✓ " if level == (self.config.model_reasoning_effort or "default") else "  ") + level
            selected = index == self.palette_index
            prefix = "› " if selected else "  "
            row = prefix + fit(label, column if width >= 60 else max(1, width - 2))
            lines = [row]
            if width >= 60:
                cells = width - 2 - column
                parts = wrap(description, cells).split("\n") if selected else [description]
                lines[0] += shorten(parts[0], cells)
                if selected and len(parts) > 1:
                    lines.append(" " * (column + 2) + shorten("".join(parts[1:]), cells))
            entries.append([("class:palette.selected" if selected else "class:palette", fit(line, width, pad=False)) for line in lines])
        # Keep the selected entry visible; count rows rather than commands when wrapping.
        start = max(0, self.palette_index - budget // 2)
        end = self.palette_index + 1
        def used(first, last):
            return sum(len(entry) for entry in entries[first:last]) + bool(first) + (last < len(entries))
        while start < self.palette_index and used(start, end) > budget:
            start += 1
        while end < len(entries) and used(start, end + 1) <= budget:
            end += 1
        rows = [("class:hint", fit(f"  ↑ 还有 {start} 项", width, pad=False))] if start else []
        rows.extend(line for entry in entries[start:end] for line in entry)
        if end < len(entries):
            rows.append(("class:hint", fit(f"  ↓ 还有 {len(entries) - end} 项", width, pad=False)))
        if len(rows) > budget:
            return entries[self.palette_index][:budget]
        return rows

    def _palette_rows(self):
        rows = []
        for index, row in enumerate(self._palette_lines()):
            if index:
                rows.append(("", "\n"))
            rows.append(row)
        return rows

    def _move_palette(self, delta, *, page=False):
        total = len(self._filtered_commands())
        if total:
            index = self.palette_index + delta
            self.palette_index = max(0, min(index, total - 1)) if page else index % total

    def _open_palette(self, *, reasoning=False):
        if not self.palette_open:
            self._menu_document = self.draft.buffer.document
        self.reasoning_open=reasoning
        self.palette_open=True
        self.palette_index=0
        self._menu_text("/reasoning " if reasoning else "/")
        if reasoning:
            current="/reasoning " + (self.config.model_reasoning_effort or "default")
            self.palette_index=next((index for index, (command, _) in enumerate(self._filtered_commands()) if command==current), 0)
        self.app.layout.focus(self.draft)

    def _close_palette(self, *, restore=True):
        self.palette_open=False
        self.reasoning_open=False
        self._skill_entries = None
        document, self._menu_document = self._menu_document, None
        if restore and document is not None:
            self._changing_menu = True
            try:
                self.draft.buffer.document = document
            finally:
                self._changing_menu = False
        self.app.layout.focus(self.draft)

    def _load(self, name, argument=""):
        if self.state.view == "files":
            self._file_locations[self.state.argument] = (self.file_search.buffer.document, self.row_index)
        self.state.view, self.state.argument = name, argument
        self.row_index = 0
        self.state.follow=False
        self.body.buffer.cursor_position=0
        if name == "files":
            document, index = self._file_locations.get(argument, (Document(""), 0))
            self.file_search.buffer.document = document
            self.row_index = index
            self.app.layout.focus(self.file_search)
        elif name in {"file", "git", "session"}:
            self.app.layout.focus(self.body)
        if not self.controller.request_view(name,argument):
            self.state.notice="运行中：显示最近快照；完成后重新打开可刷新。"

    def _file_filter_changed(self):
        self.row_index = 0
        self.body.buffer.cursor_position = 0

    def command(self, text):
        command, _, argument = text.strip().partition(" ")
        argument=argument.strip()
        name=command.lstrip("/")
        if name not in {"exit", "quit"}:
            self._queue_exit_confirmation = None
        if name in {"new", "resume"} and self.controller.queued_messages():
            self.state.notice = "请先发送或删除 /queue 中的待处理消息。"
            return False
        if name == "queue":
            self.state.view, self.state.argument = "queue", ""
            self.state.follow = False
            self.row_index = 0
            self.app.layout.focus(self.body)
            return True
        if name in {"memory", "remember", "forget", "remember-global", "forget-global", "skills", "skill"}:
            if not self.controller.submit(text):
                self.state.notice="请先完成当前运行或结果核对。"
                return False
            self.state.view,self.state.argument="chat",""
            return True
        if name == "reasoning":
            if self.controller.active.is_set() or self._settings_open or self.state.approval or self.model_settings is None:
                self.state.notice="请等待任务和审批结束后再配置模型。"
                return False
            if not self.config.model_endpoint:
                self.state.notice="请先通过 /settings 配置模型。"
                return False
            if not argument:
                self._open_palette(reasoning=True)
            else:
                try:
                    message=self.controller.update_model({"model_reasoning_effort": None if argument=="default" else argument})
                except (OSError, ValueError):
                    self.state.notice="未更改推理强度，请检查选项、模型兼容性或配置文件。"
                    return False
                self.config=self.model_settings.config
                self.state.model_status = None
                self.state.notice=f"推理强度 {argument}；下一轮生效。{message}"
        elif name in {"settings", "model"}:
            if self.controller.active.is_set() or self._settings_open or self._sessions_open or self.state.approval or self.state.closing or self.model_settings is None:
                self.state.notice="请等待任务和审批结束后再配置模型。"
                return False
            self.settings_panel.open(switching=name == "model")
        elif name in {"exit", "quit"}:
            if self.controller.active.is_set():
                self.state.notice="运行期间请先 Ctrl+C 取消；清理完成后 /exit。"
                return False
            return self._request_shutdown()
        elif name == "deny":
            return self._open_denial(argument)
        elif name == "approve":
            if not self.state.approval:
                self.state.notice="没有等待审批的操作。"
                return False
            self.approval_visible=True
            self.denying=False
            self.state.view,self.state.argument="approval",""
            self.app.layout.focus(self.approval)
        elif name == "new":
            if not self.controller.new_session():
                self.state.notice="运行中或结果尚需核对；不能新建会话。"
                return False
            self.state.view,self.state.argument="chat",""
        elif name == "resume" and argument:
            if not self.controller.resume(argument):
                self.state.notice="请等待当前运行结束。"
                return False
            self.state.view,self.state.argument="chat",""
        elif name in {"sessions", "resume"}:
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            self.session_picker.open()
        elif name == "reconcile":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            identifiers=argument.split()
            if not identifiers and self.state.operation_session_id:
                session_id = self.state.operation_session_id
                accepted = self.controller.request_view("reconciliation", session_id)
            elif len(identifiers) == 2:
                session_id = identifiers[0]
                accepted = self.controller.reconcile(*identifiers)
                if accepted:
                    self.state.views.pop("reconciliation-result:" + session_id, None)
            else:
                self.state.notice="格式：/reconcile session_id operation_id；结果不明时可直接 /reconcile"
                return False
            if not accepted:
                self.state.notice="请等待当前运行结束后再检查；草稿已保留。"
                return False
            self.state.view,self.state.argument="reconciliation",session_id
            self.row_index = 0
            self.state.follow = False
            self.body.buffer.cursor_position = 0
            self.app.layout.focus(self.body)
        elif name == "cleanup-container":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            identifiers=argument.split()
            if len(identifiers) not in {2, 3}:
                self.state.notice="格式：/cleanup-container session_id operation_id [确认令牌]；省略令牌只预览。"
                return False
            if not self.controller.cleanup_container(*identifiers):
                self.state.notice="请等待当前运行结束后再清理；草稿已保留。"
                return False
            self.state.view,self.state.argument="container-cleanup"," ".join(identifiers[:2])
            self.state.views.pop("container-cleanup:" + self.state.argument, None)
            self.state.follow=False
            self.body.buffer.cursor_position=0
            self.app.layout.focus(self.body)
        elif name == "resolve":
            side,_,path=argument.partition(" ")
            if side not in {"base","ours","theirs"} or not path:
                self.state.notice="格式：/resolve ours|theirs|base path；生成草稿并逐项审批。"
                return False
            if not self.controller.apply_conflict_draft(path,side):
                self.state.notice="请先完成当前运行或结果核对。"
                return False
            self.state.view,self.state.argument="run",""
        elif name == "motion":
            self.state.animate=not self.state.animate
            self.state.notice="运行指示动画已开启" if self.state.animate else "减少动态效果：运行指示静止"
        elif name in {"help","tools","run","requests"}:
            if name in {"tools", "run"} and (self._settings_open or self._sessions_open or self.state.approval or self.state.closing):
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            self.state.view,self.state.argument=name,""
            self.state.follow=False
            if name in {"tools", "run"}:
                self.body.buffer.cursor_position=0
                self._last_selection=None
                self.app.layout.focus(self.body)
        elif name == "metrics":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            self.state.view,self.state.argument=name,""
            self.state.metrics_expanded = False
            self.state.follow = False
            self.body.buffer.cursor_position = 0
            self.app.layout.focus(self.body)
        elif name == "explain":
            if not argument:
                self._open_palette()
                self._menu_text("/explain ")
                return True
            if argument not in dict(EXPLAIN_SECTIONS):
                self.state.notice="未知图类型；/explain 打开选择菜单。"
                return False
            if argument == "state" and self.state.approval:
                return False
            self.state.view,self.state.argument="explain",argument
            self.state.follow = False
            self.body.buffer.cursor_position = 0
            self.app.layout.focus(self.body)
            if argument == "architecture":
                self.state.architecture.reset()
                self._architecture_restore = None
                self.controller.request_view("architecture")
        elif name in {"files","file","session","git","status"}:
            if name in {"files", "file", "git", "session"} and (self._settings_open or self._sessions_open or self.state.approval or self.state.closing):
                self.state.notice="请先关闭当前面板或处理审批。"
                return False
            if name in {"file","session"} and not argument:
                self.state.notice=f"需要参数：/{name} path_or_id"
                return False
            if name == "git":
                section, _, path = (argument or "status").partition(" ")
                if section not in dict(GIT_SECTIONS) or (path and section != "conflicts"):
                    self.state.notice="Git 页面：status / diff / history / conflicts [path]"
                    return False
            self._load(name,argument if name!="git" else argument or "status")
        else:
            self.state.notice="未知命令；Ctrl+P 查看菜单。"
            return False
        return True

    def _selectable_rows(self):
        if self.state.view == "queue":
            return self.state.pending_messages
        key=self.state.view+(":"+self.state.argument if self.state.argument else "")
        data=self.state.views.get(key) or {}
        if self.state.view=="files":
            return file_entries(data, self.file_search.text)
        if self.state.view=="sessions":
            return data.get("sessions", [])
        if self.state.view=="reconciliation":
            return reconciliation_operations(data)
        return []

    def _open_selected_row(self):
        rows=self._selectable_rows()
        if not rows:
            return
        row=rows[self.row_index % len(rows)]
        if self.state.view == "queue":
            text = self.controller.take_queued(row["id"])
            if text is None:
                self.state.notice = "消息已开始执行或已移除；请重新选择。"
                return
            draft = text + ("\n" + self.draft.text if self.draft.text else "")
            self.draft.buffer.document = Document(draft, len(text))
            self.state.view, self.state.argument = "chat", ""
            self.app.layout.focus(self.draft)
        elif self.state.view=="files":
            self._load("files" if row.get("type")=="directory" else "file", row["path"])
        elif self.state.view=="reconciliation":
            if self.controller.reconcile(self.state.argument, row["operation_id"]):
                self.state.views.pop("reconciliation-result:" + self.state.argument, None)
                self.state.notice = "正在检查操作结果…"
            else:
                self.state.notice = "请等待当前检查结束。"
        else:
            self._load("session", row["session_id"])

    def _parent_directory(self):
        key = self.state.view + (":" + self.state.argument if self.state.argument else "")
        data = self.state.views.get(key) or {}
        if data.get("status") != "ok":
            return
        path = PurePosixPath(data.get("path", "."))
        if self.state.view == "files" and path == PurePosixPath("."):
            return
        self._load("files", "" if path.parent == PurePosixPath(".") else path.parent.as_posix())
        self.row_index = next((index for index, entry in enumerate(self._selectable_rows()) if entry["path"] == path.as_posix()), 0)

    def _request_shutdown(self, *, confirmed=False):
        if not self._shutdown_requested:
            pending = tuple(item["id"] for item in self.controller.queued_messages())
            if pending and not confirmed and self._queue_exit_confirmation != pending:
                self._queue_exit_confirmation = pending
                self.state.notice = f"还有 {len(pending)} 条未发送消息，退出将丢弃；再次 /exit 或 Ctrl+D 确认，或 /queue 查看。"
                return False
            if self._settings_open:
                self.settings_panel.close()
            if self._sessions_open:
                self.session_picker.close()
            self._shutdown_requested=True
            self.state.closing=True
            self.controller.shutdown()
        return True

    def _send(self):
        if self._settings_open or self._sessions_open:
            return
        if self.model_settings is not None and not self.config.model_endpoint and not self.draft.text.startswith("/"):
            self.command("/settings")
            return
        text=self.draft.text
        if text.startswith("/"):
            accepted=self.command(text)
        else:
            accepted=self.controller.submit(text)
            if accepted:
                self.state.view,self.state.argument="chat",""
                self.state.follow=True
            else:
                self.state.notice="当前不能发送，或队列已满（20 条 / 64,000 字符）；草稿已保留。"
        if accepted and not self.palette_open:
            self.draft.text=""

    def _architecture_open(self):
        return self.state.view == "explain" and self.state.argument == "architecture"

    def _keys(self):
        keys=KeyBindings()
        lifecycle=KeyBindings()
        architecture_focus = Condition(lambda: self._architecture_open() and not self.palette_open and
            not self.state.approval and self.app.layout.has_focus(self.body))
        architecture_rows = Condition(lambda: architecture_focus() and bool(self.state.architecture.items()))
        @keys.add("c-r", filter=architecture_focus)
        def refresh_architecture(event):
            self.state.notice = "正在刷新静态导入关系…" if self.controller.request_view("architecture") else "当前无法刷新；显示最近快照。"
        queue_focus = Condition(lambda: not self.palette_open and self.state.view == "queue" and self.app.layout.has_focus(self.body))
        @keys.add("delete", filter=queue_focus)
        def delete_queued(event):
            rows = self._selectable_rows()
            if rows:
                removed = self.controller.take_queued(rows[min(self.row_index, len(rows) - 1)]["id"])
                self.state.notice = "已删除未发送消息。" if removed is not None else "消息已开始执行或已移除。"
        @keys.add("c-r", filter=queue_focus)
        def continue_queued(event):
            self.state.notice = "正在继续队列。" if self.controller.continue_queue() else "当前不能继续；请等待任务结束或先核对操作结果。"
        git_focus = Condition(lambda: not self.palette_open and self.state.view == "git" and self.app.layout.has_focus(self.body))
        file_focus = Condition(lambda: not self.palette_open and self.state.view == "files" and
            (self.app.layout.has_focus(self.file_search) or self.app.layout.has_focus(self.body)))
        @keys.add("c-r", filter=file_focus)
        def refresh_files(event):
            self._load("files", self.state.argument)
        @keys.add("escape", "left", filter=file_focus)
        def file_parent(event):
            self._parent_directory()
        @keys.add("c-f", filter=file_focus)
        def focus_file_search(event):
            self.app.layout.focus(self.file_search)
        @keys.add("left", filter=git_focus)
        @keys.add("right", filter=git_focus)
        def git_section(event):
            sections = [section for section, _ in GIT_SECTIONS]
            current = self.state.argument.partition(" ")[0] or "status"
            index = sections.index(current) if current in sections else 0
            delta = -1 if event.key_sequence[-1].key == "left" else 1
            self._load("git", sections[(index + delta) % len(sections)])
        @keys.add("c-r", filter=git_focus)
        def refresh_git(event):
            self._load("git", self.state.argument or "status")
        @keys.add("c-p")
        def palette(event):
            self._close_palette() if self.palette_open else self._open_palette()
        @keys.add("/", filter=Condition(lambda:not self.palette_open and self.app.layout.has_focus(self.draft) and not self.draft.text))
        def slash(event):
            self._open_palette()
        @keys.add("enter")
        def enter(event):
            if self.palette_open:
                matches=self._filtered_commands()
                if matches:
                    command=matches[self.palette_index%len(matches)][0]
                    if self._skill_query() is not None:
                        self._close_palette(restore=False)
                        self._menu_text(command + " ")
                        return
                    query=self.draft.text.strip().lstrip("/")
                    direct="/"+query if " " in query and "/"+query.partition(" ")[0]==command else None
                    if command in ARGUMENT_COMMANDS and not direct:
                        self._menu_text(command+" ")
                    else:
                        self._close_palette()
                        if not self.command(direct or command) and direct:
                            self._open_palette()
                            self._menu_text(direct)
                else:
                    self.state.notice="没有匹配的技能；请修改前缀或 Esc 关闭。" if self._skill_query() is not None else "未知命令；没有匹配命令，Esc 返回任务输入。"
            elif self.app.layout.has_focus(self.denial):
                if self.controller.deny_approval(self.denial.text):
                    self.state.notice="已提交拒绝，正在记录结果。"
                else:
                    self.state.notice="拒绝未提交：原因最多 2000 字，且操作必须仍在等待审批。"
            elif self.app.layout.has_focus(self.approval):
                if self.approval.text=="/deny":
                    self.approval.text=""
                    self._open_denial()
                elif not self.controller.answer_approval(self.approval.text):
                    self.state.notice="审批未提交：必须输入 approve <完整 operation_id>，逐字匹配。"
                else:
                    self.approval.text=""
                    self.state.notice="已提交批准，正在核对操作。"
            elif self.app.layout.has_focus(self.body) and self.state.view=="tools":
                entries=[e for e in self.state.entries if e.role=="tool"]
                if entries:
                    key=entries[self.tool_index%len(entries)].key
                    self.state.expanded.symmetric_difference_update({key})
            elif self.app.layout.has_focus(self.body) and self.state.view=="metrics":
                self.state.metrics_expanded = not self.state.metrics_expanded
                activity = self.state.views.get("activity") or {}
                if self.state.metrics_expanded and activity.get("status") != "ok":
                    if not self.controller.request_view("activity"):
                        self.state.notice = "运行中：显示已采集趋势；活动数据可稍后重新展开读取。"
            elif architecture_focus():
                if self.state.architecture.enter(self.body.buffer.cursor_position, self.body.window.vertical_scroll):
                    self.body.buffer.cursor_position = 0
                    self.body.window.vertical_scroll = 0
            elif (self.state.view == "files" and (self.app.layout.has_focus(self.body) or self.app.layout.has_focus(self.file_search))) or (self.app.layout.has_focus(self.body) and self.state.view in {"sessions", "reconciliation", "queue"}):
                self._open_selected_row()
            elif self.app.layout.has_focus(self.draft):
                self._send()
        @keys.add("escape","enter", filter=Condition(lambda:self.app.layout.has_focus(self.draft)))
        def newline(event):
            if not self.palette_open:
                self.draft.buffer.insert_text("\n")
        @keys.add("left", filter=Condition(lambda: not self.palette_open and ((self.state.view in {"files", "file"} and self.app.layout.has_focus(self.body)) or
            (self.state.view == "files" and not self.file_search.text and self.app.layout.has_focus(self.file_search)))))
        def parent(event):
            self._parent_directory()
        @keys.add("escape")
        def escape(event):
            if self.palette_open:
                self._close_palette(restore=self._skill_query() is None)
            elif self.state.approval and self.denying:
                self.denying=False
                self.state.notice="已返回审批；尚未拒绝操作。"
                self.app.layout.focus(self.approval)
            elif self.state.approval and self.approval_visible:
                self.approval_visible=False
                self.app.layout.focus(self.draft)
            elif architecture_focus() and self.state.architecture.path:
                self._architecture_restore = self.state.architecture.back()
            elif self.state.view!="chat":
                self.state.view,self.state.argument="chat",""
                self.app.layout.focus(self.draft)
            elif self.controller.active.is_set():
                self.controller.cancel()
                self.state.notice = "正在停止当前任务；草稿和未发送队列已保留。"
            else:
                if (not self.controller.active.is_set() and not self.state.busy and not self.state.approval
                    and not self.state.closing and not self.state.error and self.state.status not in {"unknown", "conflict"}):
                    self.state.welcome = not self.state.welcome if self.state.entries else True
                    if self.state.notice == self.state.status:
                        self.state.notice = ""
                self.app.layout.focus(self.draft)
        @keys.add("tab")
        def tab(event):
            if self.palette_open:
                matches = self._filtered_commands()
                if matches:
                    command = matches[self.palette_index % len(matches)][0]
                    if self._skill_query() is not None:
                        self._close_palette(restore=False)
                        self._menu_text(command + " ")
                        return
                    if self.draft.text.startswith(command + " "):
                        return
                    self._menu_text(command if self.reasoning_open or self._explain_query() is not None else command + " ")
            else:
                self.app.layout.focus_next()
        @keys.add("s-tab")
        def backtab(event):
            if self.palette_open:
                self._move_palette(-1)
            else:
                self.app.layout.focus_previous()
        @keys.add("up", filter=Condition(lambda:self.palette_open or file_focus() or architecture_rows() or (self.state.view in {"tools","sessions","reconciliation","queue"} and self.app.layout.has_focus(self.body))))
        def up(event):
            if self.palette_open:
                self._move_palette(-1)
            elif architecture_rows():
                self.state.architecture.move(-1)
            elif self.state.view=="tools":
                self.tool_index=max(0,self.tool_index-1)
            else:
                self.row_index=max(0,self.row_index-1)
        @keys.add("down", filter=Condition(lambda:self.palette_open or file_focus() or architecture_rows() or (self.state.view in {"tools","sessions","reconciliation","queue"} and self.app.layout.has_focus(self.body))))
        def down(event):
            if self.palette_open:
                self._move_palette(1)
            elif architecture_rows():
                self.state.architecture.move(1)
            elif self.state.view=="tools":
                self.tool_index=min(self.tool_index+1,max(0,len([e for e in self.state.entries if e.role=="tool"])-1))
            else:
                self.row_index=min(self.row_index+1,max(0,len(self._selectable_rows())-1))
        @keys.add("pageup")
        def pageup(event):
            if self.palette_open:
                self._move_palette(-self._palette_height(), page=True)
            elif architecture_rows():
                self.state.architecture.move(-max(1, min(12, self._size()[1] - 10)))
            elif file_focus():
                self.row_index = max(0, self.row_index - max(1, self._size()[1] - 10))
            else:
                self.state.follow=False
                self.body.buffer.cursor_up(count=max(1,self._size()[1]-10))
        @keys.add("pagedown")
        def pagedown(event):
            if self.palette_open:
                self._move_palette(self._palette_height(), page=True)
            elif architecture_rows():
                self.state.architecture.move(max(1, min(12, self._size()[1] - 10)))
            elif file_focus():
                self.row_index = min(max(0, len(self._selectable_rows()) - 1), self.row_index + max(1, self._size()[1] - 10))
            else:
                self.state.follow=False
                self.body.buffer.cursor_down(count=max(1,self._size()[1]-10))
        @keys.add("end", filter=Condition(lambda:self.app.layout.has_focus(self.body) or
            (not self.state.follow and not self.palette_open and self.app.layout.has_focus(self.draft) and not self.draft.text)))
        def end(event):
            self.state.follow=True
            self.body.buffer.cursor_position=len(self.body.text)
        @lifecycle.add("c-c")
        def cancel(event):
            self._interrupt(event)
        @lifecycle.add("c-d")
        def eof(event):
            self._request_shutdown()
        return merge_key_bindings([ConditionalKeyBindings(keys, Condition(lambda: not self._settings_open and not self._sessions_open)), lifecycle])

    def _interrupt(self, event):
        if event.is_repeat:
            self._request_shutdown(confirmed=True)
        elif self._settings_open:
            self.settings_panel.close()
            self.state.notice = "已取消设置；再按一次 Ctrl+C 退出"
        elif self._sessions_open:
            self.session_picker.close()
            self.state.notice = "已返回任务；再按一次 Ctrl+C 退出"
        elif self.controller.active.is_set():
            self.controller.cancel()
            self.state.notice = "已请求取消；再按一次 Ctrl+C 退出并等待清理。"
        elif self.state.view == "files" and self.app.layout.has_focus(self.file_search):
            self.file_search.buffer.reset()
            self.state.notice = "已清空文件筛选；再按一次 Ctrl+C 退出"
        else:
            if self.palette_open:
                self._close_palette(restore=False)
            self.draft.text = ""
            self.state.notice = "再按一次 Ctrl+C 退出"
        if not event.is_repeat and self.controller.queued_messages():
            self.state.notice += f"；{len(self.controller.queued_messages())} 条未发送消息将在退出时丢弃"

    def _before_render(self, app):
        for event in self.controller.drain():
            self.state.apply(event)
            if self._sessions_open:
                self.session_picker.observe(event)
            if event.get("type")=="approval":
                if self._settings_open:
                    self.settings_panel.close()
                if self._sessions_open:
                    self.session_picker.close()
                if self.palette_open:
                    self._close_palette()
                identifier=event["preview"].get("operation",{}).get("operation_id")
                if identifier!=self._approval_id:
                    self.approval.text=""
                    self.denial.text=""
                    self.denying=False
                    self._approval_id=identifier
                self.approval_visible=True
                self.state.view,self.state.argument="approval",""
                app.layout.focus(self.approval)
            elif event.get("type")=="approval_closed":
                self.approval.text=""
                self.denial.text=""
                self.denying=False
                if app.layout.has_focus(self.approval) or app.layout.has_focus(self.denial):
                    app.layout.focus(self.draft)
                self.state.view="run"
        self._sync_activity()
        if self._sessions_open and self.session_picker.detail is not None:
            self.session_picker._render_preview()
        width,height=self._size()
        architecture = self._architecture_open()
        if architecture:
            restored = self.state.architecture.update(self.state.views.get("architecture"))
            if restored is not None:
                self._architecture_restore = restored
                self.state.notice = "所选条目已不在本次扫描结果中，已返回可用层级。"
        fragments = None
        if self.state.view=="approval" and self.state.approval:
            text=approval_view(self.state.approval, max(1,width-4))
        elif self.state.welcome and self.state.view=="chat":
            fragments=self._welcome_fragments(width,height)
            text="\n".join("".join(value for _, value in row) for row in fragments)
        else:
            if self.state.view in {"files", "reconciliation", "queue"}:
                self.row_index = min(self.row_index, max(0, len(self._selectable_rows()) - 1))
            elif self.state.view == "tools":
                self.tool_index = min(self.tool_index, max(0, sum(entry.role == "tool" for entry in self.state.entries) - 1))
            text=render_view(self.state.view,self.state,min(width,100) if self.state.view=="chat" else width,height,selected=self.tool_index if self.state.view=="tools" else self.row_index,
                file_query=self.file_search.text)
            if self.state.view in {"files", "tools", "reconciliation", "queue"} or architecture:
                fragments = [[("class:palette.selected" if line.startswith("› ") else "", line)] for line in text.split("\n")]
            elif self.state.view in {"chat", "sessions"}:
                fragments = []
                for line in text.split("\n"):
                    if self.state.view == "sessions":
                        if line.startswith(("› ", "  ")) and "  [" in line:
                            left, status = line.rsplit("  [", 1)
                            title, stamp = left.rsplit("  ", 1)
                            style = "bold #eeeeee bg:#242424" if line.startswith("› ") else ""
                            fragments.append([(style, title), (style + " #858585", "  " + stamp + "  [" + status)])
                        else:
                            fragments.append([("#858585", line)])
                    elif line.startswith(("❯ ", "● ")):
                        fragments.append([("#d4d4d4" if line.startswith("❯ ") else "#a6a6a6", line[:2]), ("#eeeeee", line[2:])])
                    elif line.startswith("  ! "):
                        fragments.append([("bold #eeeeee", line)])
                    elif line.startswith(("  · ", "  + ")):
                        fragments.append([("#a6a6a6", line)])
                    else:
                        fragments.append([("", line)])
        selection = (self.state.view, self.state.argument, (self.state.architecture.path, self.state.architecture.selected) if architecture else self.tool_index if self.state.view=="tools" else self.row_index)
        if text!=self._last_document:
            cursor=len(text) if self.state.follow and self.state.view=="chat" and not self.state.welcome else min(self.body.buffer.cursor_position,len(text))
            if (selection != self._last_selection or self.state.view == "tools" and self.body.buffer.document.current_line.startswith("› ")) and (self.state.view in {"files","sessions","tools","reconciliation","queue"} or architecture) and (app.layout.has_focus(self.body) or
                (self.state.view == "files" and app.layout.has_focus(self.file_search))):
                marker="› "
                position=text.find("\n"+marker)
                cursor=0 if text.startswith(marker) else position+1 if position>=0 else cursor
            self.body.buffer.set_document(Document(text,cursor),bypass_readonly=True)
            self._last_document=text
        if architecture and self._architecture_restore is not None:
            cursor, scroll = self._architecture_restore
            self.body.buffer.cursor_position = min(cursor, len(text))
            self.body.window.vertical_scroll = scroll
            self._architecture_restore = None
        self._last_selection = selection
        if fragments != self._last_body_fragments:
            self.body.lexer = _BodyLexer(fragments) if fragments is not None else None
            self._last_body_fragments = fragments
        if self._shutdown_requested and self.controller.stopped.is_set() and app.is_running and not app.is_done:
            app.exit(result=self.state.final_payload())

    def run(self, *, configure_model=False):
        self.controller.start()
        try:
            return self.app.run(pre_run=lambda: self.command("/settings") if self.model_settings is not None and (configure_model or not self.config.model_endpoint) else None)
        finally:
            self.controller.shutdown(wait=True)
            for event in self.controller.drain():
                self.state.apply(event)


def run_tui(workspace, config, backend, *, store=None, model_factory=None, model_settings=None, configure_model=False):
    interface=TerminalUI(workspace,config,backend,store=store,model_factory=model_factory,model_settings=model_settings)
    try:
        interface.run(configure_model=configure_model)
    except (EOFError,KeyboardInterrupt):
        interface.controller.shutdown(wait=True)
        if interface.state.status not in {"unknown", "conflict"}:
            interface.state.status="cancelled"
    except Exception:
        interface.controller.shutdown(wait=True)
        if interface.state.status not in {"unknown", "conflict"}:
            interface.state.status="error"
        interface.state.error="terminal_error"
    payload=interface.state.final_payload()
    status=payload["status"]
    code=2 if payload.get("error",{}).get("code") in {"persistence_error","initialization_failed","model_not_configured"} else 3 if status=="awaiting_approval" else 0 if status in {"incomplete","truncated","completed"} and interface.state.completion_report is None else 0 if status=="completed" else 1
    return payload,code
