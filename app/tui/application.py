"""CodeAtlas fullscreen terminal. Only this module owns terminal I/O and focus."""
import os
import sys
import time
from importlib.resources import files

from prompt_toolkit import Application
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.layout import HSplit, Layout, Window, FloatContainer, Float, ConditionalContainer
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.defaults import create_output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import TextArea

from app.tui.compass import _compass_frame_fragments
from app.tui.controller import TuiController
from app.tui.state import TerminalState
from app.tui.startup_status import startup_labels
from app.tui.text import fit, safe_text, wrap
from app.tui.views import COMMANDS, pretty, render_view

STYLE = Style.from_dict({
    "": "bg:#0c0c0c #d4d4d4", "header": "#a8a8a8", "input": "#eeeeee",
    "hint": "#8a8a8a", "rule": "#444444", "title": "bold #ffffff",
    "palette": "bg:#171717 #cccccc", "selected": "bg:#d0d0d0 #101010",
    "approval": "bold #ffffff", "error": "#ffffff", "scrollbar.background": "#292929",
    "scrollbar.button": "#888888", "text-area.prompt": "bold #eeeeee",
})

WORDMARK = files("app.tui").joinpath("assets/wordmark.txt").read_text(encoding="utf-8").splitlines()
ARGUMENT_COMMANDS = {"/file", "/session", "/resume", "/recover", "/reconcile", "/resolve"}


class _BodyLexer(Lexer):
    def __init__(self, lines):
        self.lines = tuple(tuple(line) for line in lines)

    def lex_document(self, document):
        def get_line(line_number):
            return list(self.lines[line_number]) if 0 <= line_number < len(self.lines) else []
        return get_line


class TerminalUI:
    def __init__(self, workspace, config, backend, *, store=None, model_factory=None, input=None, output=None):
        self.workspace, self.config, self.store = workspace, config, store
        self.state = TerminalState(animate=os.environ.get("CODEATLAS_REDUCED_MOTION", "").lower() not in {"1", "true", "yes"})
        self.state.views.update({"model_name": config.model_name, "model_configured": bool(config.model_endpoint), "persistence": store is not None,
            "budgets": {"max_model_turns": config.max_model_turns, "max_tool_calls": config.max_tool_calls, "max_output_chars": config.max_output_chars}})
        self.controller = TuiController(workspace, config, backend, store=store, model_factory=model_factory)
        self.started = time.monotonic()
        self.palette_open = False
        self.palette_index = 0
        self.tool_index = 0
        self.row_index = 0
        self.approval_visible = True
        self._approval_id = None
        self._shutdown_requested = False
        self._last_document = ""
        self._last_body_fragments = None
        self.body = TextArea(read_only=True, scrollbar=True, wrap_lines=True, focusable=True, name="conversation", text="")
        self.draft = TextArea(multiline=True, height=Dimension(min=2, max=5), dont_extend_height=True,
            prompt="› ", style="class:input", name="task-input")
        self.approval = TextArea(multiline=False, height=1, prompt="审批 › ", style="class:approval", name="approval-input")
        self.search = TextArea(multiline=False, height=1, prompt="/ ", name="command-filter", style="class:palette")
        self.search.buffer.on_text_changed += lambda _: self._filter_changed()
        header = Window(FormattedTextControl(self._header), height=1, style="class:header")
        hint = Window(FormattedTextControl(self._hint), height=1, style="class:hint")
        self.welcome_prompt = Window(FormattedTextControl(self._welcome_prompt), height=2, wrap_lines=False)
        welcome_prompt = ConditionalContainer(self.welcome_prompt,
            filter=Condition(lambda: self.state.welcome and self.state.view == "chat"))
        approval_panel = ConditionalContainer(HSplit([
            Window(FormattedTextControl(self._approval_label), height=2), self.approval,
            Window(FormattedTextControl("精确输入 approve <完整 ID> · /deny 拒绝 · Esc 收起；收起不会批准"), height=1, style="class:hint")]),
            filter=Condition(lambda: self.state.approval is not None and self.approval_visible))
        root = HSplit([header, self.body, approval_panel, welcome_prompt,
            Window(height=1, char="─", style="class:rule"), self.draft, hint])
        palette = HSplit([
            Window(FormattedTextControl("COMMAND PALETTE"), height=1, style="class:title"),
            self.search, Window(FormattedTextControl(self._palette_rows), height=Dimension(min=3,max=12)),
            Window(FormattedTextControl("↑↓ 选择 · Enter 打开 · Esc 返回"), height=1, style="class:hint")], style="class:palette", padding=1)
        container = FloatContainer(root, floats=[Float(top=3,left=3,right=3,content=ConditionalContainer(palette, filter=Condition(lambda:self.palette_open)))])
        self.app = Application(layout=Layout(container, focused_element=self.draft), key_bindings=self._keys(), full_screen=True,
            input=input, output=output if output is not None else create_output(stdout=sys.stderr), style=STYLE,
            min_redraw_interval=.03, refresh_interval=.1, before_render=self._before_render,
            mouse_support=False, erase_when_done=True)
        self.controller.notify = self.app.invalidate

    def _size(self):
        size = self.app.output.get_size()
        return size.columns, size.rows

    def _header(self):
        spinner = "|/-\\"[int((time.monotonic()-self.started)*10) % 4] if self.state.animate else "*"
        activity = f"  {spinner} 运行中" if self.controller.active.is_set() else ""
        return [("class:title", " CODEATLAS "), ("", " / " + safe_text(self.state.view.upper()) + (" / " + safe_text(self.state.argument) if self.state.argument else "") + activity)]

    def _hint(self):
        if self.state.closing:
            return "正在取消并等待执行清理与会话保存…"
        status = "结果待核对 · 草稿可编辑" if self.state.status in {"unknown","conflict"} else "运行中 · 草稿可编辑" if self.controller.active.is_set() else ""
        parts = [status, "Enter 发送 · Alt+Enter 换行 · Ctrl+P 菜单 · Esc 返回", self.state.notice or self.state.error]
        return safe_text(" " + "   ".join(part for part in parts if part))

    def _approval_label(self):
        operation = (self.state.approval or {}).get("operation", {})
        width, _ = self._size()
        return wrap("等待审批 · " + str(operation.get("action", "operation")) + "\n" + str(operation.get("operation_id", "")), max(1,width-4))

    def _welcome_prompt(self):
        width, _ = self._size()
        width = max(1, width - 2)
        return [("", fit("从一个具体任务开始。", width, pad=False) + "\n")]

    def _welcome(self, width, height):
        return "\n".join("".join(text for _, text in row) for row in self._welcome_fragments(width, height))

    def _welcome_fragments(self, width, height):
        wide = width >= 110
        show_compass = width >= 79 and height >= 28
        left_width = max(20, width - (40 if wide else 28) - 4) if show_compass else width - 4
        brand = WORDMARK if wide else ["CODEATLAS  /  LOCAL CODING AGENT"]
        status = startup_labels(model_name=self.config.model_name, model_configured=bool(self.config.model_endpoint),
            model_status=self.state.model_status, session_status=self.state.session_status, backend=self.state.backend_status)
        rows = ["", *brand, "", "v0.5.0  ·  探索代码，明确下一步", "",
            "工作区", safe_text(self.workspace), "", "模型  " + status["model"],
            "会话  " + status["session"], "执行环境  " + status["execution"]]
        if show_compass:
            size = (36,17) if wide else (24,12)
            compass = _compass_frame_fragments(*size, elapsed=time.monotonic()-self.started, animate=self.state.animate)
            return [[("", fit(rows[index] if index < len(rows) else "", left_width) + "  ")]
                + (compass[index] if index < len(compass) else []) for index in range(max(len(rows), len(compass)))]
        return [[("", row)] for row in wrap("\n".join(rows), max(1, width-4)).splitlines()]

    def _filter_changed(self):
        self.palette_index = 0

    def _filtered_commands(self):
        query = self.search.text.strip().lstrip("/").lower()
        first = query.partition(" ")[0]
        exact = [(command, description) for command, description in COMMANDS if command == "/"+first]
        if " " in query and exact:
            return exact
        return [(command, description) for command, description in COMMANDS if query in (command + " " + description).lower()]

    def _palette_rows(self):
        rows = []
        matches = self._filtered_commands()
        if not matches:
            return [("", "没有匹配命令")]
        self.palette_index %= len(matches)
        start = max(0,self.palette_index-8)
        for index,(command, description) in enumerate(matches[start:start+10],start):
            rows.append(("class:selected" if index==self.palette_index else "", f" {command:14} {description}\n"))
        return rows

    def _open_palette(self):
        self.search.text=""
        self.palette_open=True
        self.palette_index=0
        self.app.layout.focus(self.search)

    def _close_palette(self):
        self.palette_open=False
        self.app.layout.focus(self.draft)

    def _load(self, name, argument=""):
        self.state.view, self.state.argument = name, argument
        self.row_index = 0
        self.state.follow=False
        self.body.buffer.cursor_position=0
        if not self.controller.request_view(name,argument):
            self.state.notice="运行中：显示最近快照；完成后重新打开可刷新。"

    def command(self, text):
        command, _, argument = text.strip().partition(" ")
        argument=argument.strip()
        name=command.lstrip("/")
        if name in {"exit", "quit"}:
            if self.controller.active.is_set():
                self.state.notice="运行期间请先 Ctrl+C 取消；清理完成后 /exit。"
                return False
            self._request_shutdown()
        elif name == "deny":
            self.controller.deny_approval()
        elif name == "approve":
            if not self.state.approval:
                self.state.notice="没有等待审批的操作。"
                return False
            self.approval_visible=True
            self.app.layout.focus(self.approval)
        elif name == "new":
            if not self.controller.new_session():
                self.state.notice="运行中或结果尚需核对；不能新建会话。"
                return False
            self.state.view,self.state.argument="chat",""
        elif name == "resume":
            if not argument:
                self.state.notice="需要完整聊天会话 ID：/resume ID"
                return False
            if not self.controller.resume(argument):
                self.state.notice="请等待当前运行结束。"
                return False
            self.state.view,self.state.argument="chat",""
        elif name == "reconcile":
            identifiers=argument.split()
            if len(identifiers)!=2:
                self.state.notice="格式：/reconcile session_id operation_id"
                return False
            self.state.view,self.state.argument="reconciliation",""
            self.controller.reconcile(*identifiers)
        elif name == "resolve":
            side,_,path=argument.partition(" ")
            if side not in {"base","ours","theirs"} or not path:
                self.state.notice="格式：/resolve ours|theirs|base path；生成草稿并逐项审批。"
                return False
            self.state.view,self.state.argument="run",""
            if not self.controller.apply_conflict_draft(path,side):
                self.state.notice="请先完成当前运行或结果核对。"
                return False
        elif name == "motion":
            self.state.animate=not self.state.animate
            self.state.notice="动画已开启" if self.state.animate else "减少动态效果：罗盘朝北"
        elif name in {"view","help","tools","run","requests"}:
            self.state.view,self.state.argument=name,""
            self.state.follow=False
        elif name == "metrics":
            self.state.view,self.state.argument=name,""
            self.controller.request_view("activity")
        elif name == "explain":
            if argument and argument not in {"architecture","sequence","state","flow","timeline","trace"}:
                self.state.notice="解释图：architecture / sequence / state / flow / timeline / trace"
                return False
            self.state.view,self.state.argument="explain",argument or "timeline"
            if argument == "architecture":
                self.controller.request_view("architecture")
        elif name in {"files","file","sessions","session","git","status","recover"}:
            if name in {"file","session","recover"} and not argument:
                self.state.notice=f"需要参数：/{name} path_or_id"
                return False
            self._load(name,argument if name!="git" else argument or "status")
        else:
            self.state.notice="未知命令；Ctrl+P 查看菜单。"
            return False
        return True

    def _selectable_rows(self):
        key=self.state.view+(":"+self.state.argument if self.state.argument else "")
        data=self.state.views.get(key) or {}
        if self.state.view=="files":
            return data.get("entries", [])
        if self.state.view=="sessions":
            return data.get("sessions", [])
        return []

    def _open_selected_row(self):
        rows=self._selectable_rows()
        if not rows:
            return
        row=rows[self.row_index % len(rows)]
        if self.state.view=="files":
            self._load("files" if row.get("type")=="directory" else "file", row["path"])
        else:
            self._load("session", row["session_id"])

    def _request_shutdown(self):
        if not self._shutdown_requested:
            self._shutdown_requested=True
            self.state.closing=True
            self.controller.shutdown()

    def _send(self):
        text=self.draft.text
        if text.startswith("/"):
            accepted=self.command(text)
        else:
            accepted=self.controller.submit(text)
            if accepted:
                self.state.view,self.state.argument="chat",""
                self.state.follow=True
            else:
                self.state.notice="当前不能发送；草稿已保留。"
        if accepted:
            self.draft.text=""

    def _keys(self):
        keys=KeyBindings()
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
                    query=self.search.text.strip().lstrip("/")
                    direct="/"+query if " " in query and "/"+query.partition(" ")[0]==command else None
                    self._close_palette()
                    if direct:
                        if not self.command(direct):
                            self.draft.text=direct
                    elif command in ARGUMENT_COMMANDS:
                        self.draft.text=command+" "
                        self.draft.buffer.cursor_position=len(self.draft.text)
                    else:
                        self.command(command)
                else:
                    self.state.notice="没有匹配命令；Esc 返回任务输入。"
            elif self.app.layout.has_focus(self.approval):
                if self.approval.text=="/deny":
                    self.controller.deny_approval()
                elif not self.controller.answer_approval(self.approval.text):
                    self.state.notice="审批未提交：必须输入 approve <完整 operation_id>，逐字匹配。"
                self.approval.text=""
            elif self.app.layout.has_focus(self.body) and self.state.view=="tools":
                entries=[e for e in self.state.entries if e.role=="tool"]
                if entries:
                    key=entries[self.tool_index%len(entries)].key
                    self.state.expanded.symmetric_difference_update({key})
            elif self.app.layout.has_focus(self.body) and self.state.view in {"files","sessions"}:
                self._open_selected_row()
            elif self.app.layout.has_focus(self.draft):
                self._send()
        @keys.add("escape","enter", filter=Condition(lambda:self.app.layout.has_focus(self.draft)))
        def newline(event):
            self.draft.buffer.insert_text("\n")
        @keys.add("escape")
        def escape(event):
            if self.palette_open:
                self._close_palette()
            elif self.state.approval and self.approval_visible:
                self.approval_visible=False
                self.app.layout.focus(self.draft)
            elif self.state.view!="chat":
                self.state.view,self.state.argument="chat",""
                self.app.layout.focus(self.draft)
            else:
                self.app.layout.focus(self.draft)
        @keys.add("tab")
        def tab(event):
            self.app.layout.focus_next()
        @keys.add("s-tab")
        def backtab(event):
            self.app.layout.focus_previous()
        @keys.add("up", filter=Condition(lambda:self.palette_open or (self.state.view in {"tools","files","sessions"} and self.app.layout.has_focus(self.body))))
        def up(event):
            if self.palette_open:
                self.palette_index=max(0,self.palette_index-1)
            elif self.state.view=="tools":
                self.tool_index=max(0,self.tool_index-1)
            else:
                self.row_index=max(0,self.row_index-1)
        @keys.add("down", filter=Condition(lambda:self.palette_open or (self.state.view in {"tools","files","sessions"} and self.app.layout.has_focus(self.body))))
        def down(event):
            if self.palette_open:
                self.palette_index+=1
            elif self.state.view=="tools":
                self.tool_index=min(self.tool_index+1,max(0,len([e for e in self.state.entries if e.role=="tool"])-1))
            else:
                self.row_index=min(self.row_index+1,max(0,len(self._selectable_rows())-1))
        @keys.add("pageup")
        def pageup(event):
            self.state.follow=False
            self.body.buffer.cursor_up(count=max(1,self._size()[1]-10))
        @keys.add("pagedown")
        def pagedown(event):
            self.state.follow=False
            self.body.buffer.cursor_down(count=max(1,self._size()[1]-10))
        @keys.add("end", filter=Condition(lambda:self.app.layout.has_focus(self.body)))
        def end(event):
            self.state.follow=True
            self.body.buffer.cursor_position=len(self.body.text)
        @keys.add("c-c")
        def cancel(event):
            if self.controller.active.is_set():
                self.controller.cancel()
                self.state.notice="已请求取消；等待当前读取或执行清理。"
            else:
                self.draft.text=""
                self.state.notice="/exit 退出"
        @keys.add("c-d")
        def eof(event):
            self._request_shutdown()
        return keys

    def _before_render(self, app):
        for event in self.controller.drain():
            self.state.apply(event)
            if event.get("type")=="approval":
                self.palette_open=False
                self.search.text=""
                identifier=event["preview"].get("operation",{}).get("operation_id")
                if identifier!=self._approval_id:
                    self.approval.text=""
                    self._approval_id=identifier
                self.approval_visible=True
                self.state.view,self.state.argument="approval",""
                app.layout.focus(self.approval)
            elif event.get("type")=="approval_closed":
                self.approval.text=""
                if app.layout.has_focus(self.approval):
                    app.layout.focus(self.draft)
                self.state.view="run"
        width,height=self._size()
        fragments = None
        if self.state.view=="approval" and self.state.approval:
            text="APPROVAL PREVIEW\n\n"+wrap(pretty(self.state.approval),max(1,width-4))
        elif self.state.welcome and self.state.view=="chat":
            fragments=self._welcome_fragments(width,height)
            text="\n".join("".join(value for _, value in row) for row in fragments)
        else:
            text=render_view(self.state.view,self.state,width,height,selected=self.tool_index if self.state.view=="tools" else self.row_index)
        if text!=self._last_document:
            cursor=len(text) if self.state.follow and self.state.view=="chat" and not self.state.welcome else min(self.body.buffer.cursor_position,len(text))
            if app.layout.has_focus(self.body) and self.state.view in {"files","sessions","tools"}:
                marker="> " if self.state.view=="tools" else "› "
                position=text.find("\n"+marker)
                cursor=0 if text.startswith(marker) else position+1 if position>=0 else cursor
            self.body.buffer.set_document(Document(text,cursor),bypass_readonly=True)
            self._last_document=text
        if fragments != self._last_body_fragments:
            self.body.lexer = _BodyLexer(fragments) if fragments is not None else None
            self._last_body_fragments = fragments
        if self._shutdown_requested and self.controller.stopped.is_set() and app.is_running and not app.is_done:
            app.exit(result=self.state.final_payload())

    def run(self):
        self.controller.start()
        try:
            return self.app.run()
        finally:
            self.controller.shutdown(wait=True)
            for event in self.controller.drain():
                self.state.apply(event)


def run_tui(workspace, config, backend, *, store=None, model_factory=None):
    interface=TerminalUI(workspace,config,backend,store=store,model_factory=model_factory)
    try:
        interface.run()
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
