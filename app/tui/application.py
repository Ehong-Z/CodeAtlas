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
from app.tui.theme import STYLE, chrome, status_label, use_ascii
from app.tui.views import COMMANDS, EXPLAIN_SECTIONS, approval_summary, approval_view, reconciliation_operations, render_view

ARGUMENT_COMMANDS = {"/file", "/session", "/resolve", "/remember", "/forget", "/remember-global", "/forget-global", "/skills", "/skill", "/cleanup-container", "/plan", "/tasks"}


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
        self.ascii_only = use_ascii()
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
        self.file_search = TextArea(multiline=False, height=1, wrap_lines=False, prompt=self._text("Filter ❯ "), name="file-search")
        self.file_search.buffer.on_text_changed += lambda _: self._file_filter_changed()
        self.body = TextArea(read_only=True, scrollbar=False, wrap_lines=True, focusable=True, name="conversation", text="")
        self.body.window.always_hide_cursor = Condition(lambda: True)
        self.body.control = _BodyControl(self.body, self.state)
        self.body.window.content = self.body.control
        self.draft = TextArea(multiline=True, height=Dimension(min=1, max=5), dont_extend_height=True,
            style="class:input", name="task-input")
        self.approval = TextArea(multiline=False, height=1, prompt=self._text("Approve › "), style="class:approval", name="approval-input")
        self.denial = TextArea(multiline=False, height=1, prompt=self._text("Reason › "), name="denial-input")
        self.draft.buffer.on_text_changed += lambda _: self._filter_changed()
        header = ConditionalContainer(Window(FormattedTextControl(self._header), height=1, style="class:header"),
            filter=Condition(lambda: not (self.state.welcome and self.state.view == "chat")))
        footer = Window(FormattedTextControl(self._footer), height=1, wrap_lines=False, style="class:hint")
        status = ConditionalContainer(
            Window(FormattedTextControl(self._status), height=1, wrap_lines=False, style="class:hint"),
            filter=Condition(lambda: bool(self._status())))
        approval_panel = ConditionalContainer(HSplit([
            Window(FormattedTextControl(self._approval_label), height=lambda: min(len(self._approval_label().splitlines()), max(1, self._size()[1] - 10))),
            DynamicContainer(lambda: self.denial if self.denying else self.approval),
            Window(FormattedTextControl(lambda: "Enter deny · Optional reason (max 2000 chars) · Esc back" if self.denying else "Type approve <full ID> · /deny deny · Esc hide (keeps pending)"), height=1, style="class:hint")]),
            filter=Condition(lambda: self.state.approval is not None and self.approval_visible))
        root = HSplit([header,
            ConditionalContainer(self.file_search, filter=Condition(lambda: self.state.view == "files")),
            self.body, approval_panel, status,
            ConditionalContainer(Window(FormattedTextControl(self._queue_preview), height=self._queue_height,
                wrap_lines=False, style="class:hint"), filter=Condition(lambda: bool(self.state.pending_messages))),
            ConditionalContainer(Window(FormattedTextControl(self._palette_rows), height=self._palette_height,
                wrap_lines=False, style="class:palette"), filter=Condition(lambda:self.palette_open and self._skill_query() is not None)),
            Window(height=1, char=self._text("─"), style="class:input-rule"),
            VSplit([Window(FormattedTextControl(self._text("❯ ")), width=2), self.draft, Window(width=1)], height=self._editor_height, style="class:input"),
            Window(height=1, char=self._text("─"), style="class:input-rule"),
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

    def _text(self, value):
        return chrome(value, self.ascii_only)

    def _size(self):
        size = self.app.output.get_size()
        return max(1, size.columns - 2 * self._inset()), size.rows

    def _inset(self):
        return 1 if self.app.output.get_size().columns >= 20 else 0

    def _header(self):
        frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        elapsed = max(0, time.monotonic() - self._indicator_started) if self._indicator_started is not None else 0
        spinner = frames[int(elapsed / .08) % len(frames)] if self.state.animate and not self.ascii_only else "·"
        activity = "  Awaiting approval" if self.state.approval else f"  {spinner} Running" if self.controller.active.is_set() else ""
        context = "" if self.state.view == "chat" else "  / " + safe_text(self.state.view.upper())
        if self.state.argument:
            context += " / " + safe_text(self.state.argument)
        return [("class:title", "CodeAtlas"), ("", self._text("  v" + build_info()["version"] + context + activity))]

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
        label = f"Queued {len(messages)} · /queue" + (" · Paused" if self.state.queue_paused else "")
        if remaining:
            label += f" · More {remaining} messages"
        return "\n".join(fit(line, width, pad=False) for line in [label,
            *("  Unsent · " + item["text"].replace("\n", " ↵ ") for item in messages[:visible])])

    def _status(self):
        if self.state.closing:
            status = "Cancelling; waiting for cleanup and session save..."
        else:
            notice = self.state.notice
            rules = self.state.view == "explain" and self.state.argument == "state"
            if rules and not self.state.error and not self.state.approval and notice.startswith("Inspection complete; actual observation time shown"):
                notice = ""
            status = self.state.error or notice
            if self.state.error and notice and notice != self.state.error:
                status = f"{self.state.error}: {notice}"
            if not status:
                status = "Unknown outcome · Draft editable" if self.state.status in {"unknown","conflict"} else "Running · Draft editable" if self.controller.active.is_set() else ""
                if self.state.status not in {"unknown", "conflict"} and self.controller.active.is_set() and self.state.busy_started_at is not None:
                    elapsed = max(0, time.monotonic() - self.state.busy_started_at)
                    if elapsed >= 1:
                        status = f"{'Still running' if elapsed >= 10 else 'Running'} · Elapsed {elapsed:.1f}s · Draft editable"
            if rules and not status:
                status = "State rules · Esc back"
        if self.state.status == "unknown" and self.state.operation_session_id and not self.state.closing:
            status = "/reconcile inspect outcome · " + status
        width, _ = self._size()
        return fit(self._text(" " + status), width, pad=False) if status else ""

    def _footer(self):
        width, _ = self._size()
        model = startup_labels(model_name=f"{self.config.model_name} · {self.config.model_reasoning_effort or 'default'}", model_configured=bool(self.config.model_endpoint),
            model_status=self.state.model_status)["model"]
        snapshot = self.state.views.get("git:status", {}) or {}
        branch = next((line[3:].split("...", 1)[0] for line in snapshot.get("porcelain", "").splitlines()
                       if line.startswith("## ")), None) if snapshot.get("status") == "ok" else None
        status = "Awaiting approval" if self.state.approval else "Running" if self.state.busy else status_label(self.state.status)
        if self.state.status == "completed" and self.state.completion_report and self.state.completion_report.get("is_complete") is not True:
            status = "Incomplete"
        token_summary = None
        if width >= 100 and self.state.usage_records:
            from app.agent.usage import summarize
            usage = summarize([record for record in self.state.usage_records.values() if record["task_id"] == self.state.task_id])
            if usage["has_confirmed"]:
                incomplete = usage["requests"] - usage["classes"].get("complete", 0)
                token_summary = f"confirmed {usage['confirmed_total']} tokens"
                if incomplete:
                    token_summary += f" · {incomplete} incomplete"
        elapsed = max(0, time.monotonic() - self.state.busy_started_at) if self.state.busy_started_at is not None else None
        return self._text(footer_line(self.workspace, model, width, branch=branch, status=status, elapsed=elapsed, usage=token_summary))

    def _approval_label(self):
        preview = self.state.approval or {}
        operation = preview.get("operation", {})
        width, _ = self._size()
        label = "Deny operation · Not submitted" if self.denying else approval_summary(preview)
        return wrap(self._text(label + "\nOperation ID " + str(operation.get("operation_id", ""))), max(1,width-4))

    def _open_denial(self, reason=""):
        if not self.state.approval:
            self.state.notice = "No operation awaiting approval."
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
        full_brand = not self.ascii_only and width >= brand_width and height >= 20
        details = ["v" + build_info()["version"], "Workspace  " + safe_text(name), "",
            "Model  " + status["model"], "Session  " + status["session"], "Execution  " + status["execution"]]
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
        if first in {"thinking", "view", "recover"}:
            return []
        items = COMMANDS
        if first == "reconcile" or self.state.status == "unknown" and self.state.operation_session_id:
            items = [*items, ("/reconcile", "Inspect operation outcome")]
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
                rows.append(("class:hint", fit(f"Skills · Matches {len(matches)} · {self.palette_index + 1 if matches else 0}/{len(matches)}", width, pad=False)))
            for index in range(start, min(start + visible, len(matches))):
                command, description = matches[index]
                name = command.split(":", 1)[1]
                selected = index == self.palette_index
                label = fit(name, min(32, max(8, width // 2)))
                rows.append(("class:palette.selected" if selected else "class:palette", fit(f"{'› ' if selected else '  '}{label} {description}", width, pad=False)))
            if not matches:
                rows.append(("class:hint", fit("No matching skills", width, pad=False)))
            if budget >= 3:
                rows.append(("class:hint", fit("↑↓ select · PgUp/PgDn page · Tab/Enter fill · Esc close", width, pad=False)))
            return rows
        if not matches:
            return [("class:hint", fit("  No matching commands", width, pad=False))]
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
        rows = [("class:hint", fit(f"  ↑ More {start} items", width, pad=False))] if start else []
        rows.extend(line for entry in entries[start:end] for line in entry)
        if end < len(entries):
            rows.append(("class:hint", fit(f"  ↓ More {len(entries) - end} items", width, pad=False)))
        if len(rows) > budget:
            return entries[self.palette_index][:budget]
        return rows

    def _palette_rows(self):
        rows = []
        for index, row in enumerate(self._palette_lines()):
            if index:
                rows.append(("", "\n"))
            rows.append((row[0], self._text(row[1])))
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
        elif name in {"file", "git", "session", "usage", "changes", "tests"}:
            self.app.layout.focus(self.body)
        if not self.controller.request_view(name,argument):
            self.state.notice="Running: latest snapshot shown; reopen after task to refresh."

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
            self.state.notice = "Send or remove pending messages in /queue first."
            return False
        if name == "queue":
            self.state.view, self.state.argument = "queue", ""
            self.state.follow = False
            self.row_index = 0
            self.app.layout.focus(self.body)
            return True
        if name == "tasks" and argument in {"", "show"}:
            self.state.view, self.state.argument = "tasks", ""
            self.state.follow = False
            self.app.layout.focus(self.body)
            return True
        if name in {"memory", "remember", "forget", "remember-global", "forget-global", "skills", "skill", "plan", "tasks"}:
            if not self.controller.submit(text):
                self.state.notice="Finish current task or reconcile outcome first."
                return False
            self.state.view,self.state.argument="chat",""
            return True
        if name == "reasoning":
            if self.controller.active.is_set() or self._settings_open or self.state.approval or self.model_settings is None:
                self.state.notice="Wait for task and approval before configuring a model."
                return False
            if not self.config.model_endpoint:
                self.state.notice="Configure a model with /settings first."
                return False
            if not argument:
                self._open_palette(reasoning=True)
            else:
                try:
                    message=self.controller.update_model({"model_reasoning_effort": None if argument=="default" else argument})
                except (OSError, ValueError):
                    self.state.notice="Reasoning unchanged; check option, model compatibility or config."
                    return False
                self.config=self.model_settings.config
                self.state.model_status = None
                self.state.notice=f"Reasoning {argument}; applies next turn.{message}"
        elif name in {"settings", "model"}:
            if self.controller.active.is_set() or self._settings_open or self._sessions_open or self.state.approval or self.state.closing or self.model_settings is None:
                self.state.notice="Wait for task and approval before configuring a model."
                return False
            self.settings_panel.open(switching=name == "model")
        elif name in {"exit", "quit"}:
            if self.controller.active.is_set():
                self.state.notice="Ctrl+C to cancel; /exit after cleanup."
                return False
            return self._request_shutdown()
        elif name == "deny":
            return self._open_denial(argument)
        elif name == "approve":
            if not self.state.approval:
                self.state.notice="No operation awaiting approval."
                return False
            self.approval_visible=True
            self.denying=False
            self.state.view,self.state.argument="approval",""
            self.app.layout.focus(self.approval)
        elif name == "new":
            if not self.controller.new_session():
                self.state.notice="Cannot start a session while running or outcome needs reconciliation."
                return False
            self.state.view,self.state.argument="chat",""
        elif name == "resume" and argument:
            if not self.controller.resume(argument):
                self.state.notice="Wait for current task."
                return False
            self.state.view,self.state.argument="chat",""
        elif name in {"sessions", "resume"}:
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="Close the panel or resolve approval first."
                return False
            self.session_picker.open()
        elif name == "reconcile":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="Close the panel or resolve approval first."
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
                self.state.notice="Usage: /reconcile session_id operation_id; /reconcile for current unknown outcome"
                return False
            if not accepted:
                self.state.notice="Wait for task before inspecting; draft preserved."
                return False
            self.state.view,self.state.argument="reconciliation",session_id
            self.row_index = 0
            self.state.follow = False
            self.body.buffer.cursor_position = 0
            self.app.layout.focus(self.body)
        elif name == "cleanup-container":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="Close the panel or resolve approval first."
                return False
            identifiers=argument.split()
            if len(identifiers) not in {2, 3}:
                self.state.notice="Usage: /cleanup-container session_id operation_id [confirmation]; omit token to preview."
                return False
            if not self.controller.cleanup_container(*identifiers):
                self.state.notice="Wait for task before cleanup; draft preserved."
                return False
            self.state.view,self.state.argument="container-cleanup"," ".join(identifiers[:2])
            self.state.views.pop("container-cleanup:" + self.state.argument, None)
            self.state.follow=False
            self.body.buffer.cursor_position=0
            self.app.layout.focus(self.body)
        elif name == "resolve":
            side,_,path=argument.partition(" ")
            if side not in {"base","ours","theirs"} or not path:
                self.state.notice="Usage: /resolve ours|theirs|base path; prepare a draft for separate approval."
                return False
            if not self.controller.apply_conflict_draft(path,side):
                self.state.notice="Finish current task or reconcile outcome first."
                return False
            self.state.view,self.state.argument="run",""
        elif name == "motion":
            self.state.animate=not self.state.animate
            self.state.notice="Activity animation enabled" if self.state.animate else "Reduced motion: static activity indicator"
        elif name in {"help","tools","run","requests"}:
            if name in {"tools", "run"} and (self._settings_open or self._sessions_open or self.state.approval or self.state.closing):
                self.state.notice="Close the panel or resolve approval first."
                return False
            self.state.view,self.state.argument=name,""
            self.state.follow=False
            if name in {"tools", "run"}:
                self.body.buffer.cursor_position=0
                self._last_selection=None
                self.app.layout.focus(self.body)
        elif name == "metrics":
            if self._settings_open or self._sessions_open or self.state.approval or self.state.closing:
                self.state.notice="Close the panel or resolve approval first."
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
                self.state.notice="Unknown diagram; /explain to choose."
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
        elif name in {"files","file","session","git","status", "usage", "changes", "tests"}:
            if name in {"files", "file", "git", "session", "usage", "changes", "tests"} and (self._settings_open or self._sessions_open or self.state.approval or self.state.closing):
                self.state.notice="Close the panel or resolve approval first."
                return False
            if name in {"file","session"} and not argument:
                self.state.notice=f"Argument required: /{name} path_or_id"
                return False
            if name == "git":
                section, _, path = (argument or "status").partition(" ")
                if section not in dict(GIT_SECTIONS) or (path and section != "conflicts"):
                    self.state.notice="Git: status / diff / history / conflicts [path]"
                    return False
            self._load(name,argument if name!="git" else argument or "status")
        else:
            self.state.notice="Unknown command; Ctrl+P for commands."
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
                self.state.notice = "Message started or removed; select again."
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
                self.state.notice = "Inspecting operation outcome..."
            else:
                self.state.notice = "Wait for current inspection."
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
                self.state.notice = f"Pending {len(pending)} unsent messages will be discarded; /exit or Ctrl+D again to confirm, /queue to inspect."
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
                self.state.notice="Cannot send or queue full (20 messages / 64,000 chars); draft preserved."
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
        @keys.add("c-o", filter=Condition(lambda: not self.state.approval and not self.palette_open))
        def toggle_output(event):
            keys = {entry.key for entry in self.state.entries if entry.role == "tool" and entry.key}
            if keys and keys <= self.state.expanded:
                self.state.expanded.difference_update(keys)
            else:
                self.state.expanded.update(keys)

        @keys.add("c-r", filter=architecture_focus)
        def refresh_architecture(event):
            self.state.notice = "Refreshing static imports..." if self.controller.request_view("architecture") else "Cannot refresh; showing latest snapshot."
        queue_focus = Condition(lambda: not self.palette_open and self.state.view == "queue" and self.app.layout.has_focus(self.body))
        @keys.add("delete", filter=queue_focus)
        def delete_queued(event):
            rows = self._selectable_rows()
            if rows:
                removed = self.controller.take_queued(rows[min(self.row_index, len(rows) - 1)]["id"])
                self.state.notice = "Unsent message removed." if removed is not None else "Message started or removed."
        @keys.add("c-r", filter=queue_focus)
        def continue_queued(event):
            self.state.notice = "Continuing queue." if self.controller.continue_queue() else "Cannot continue; wait for task or reconcile outcome first."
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
                    self.state.notice="No matching skills; edit prefix or Esc close." if self._skill_query() is not None else "Unknown command; Esc back to input."
            elif self.app.layout.has_focus(self.denial):
                if self.controller.deny_approval(self.denial.text):
                    self.state.notice="Denial submitted; recording result."
                else:
                    self.state.notice="Denial not submitted: max 2000 chars; operation must still be pending."
            elif self.app.layout.has_focus(self.approval):
                if self.approval.text=="/deny":
                    self.approval.text=""
                    self._open_denial()
                elif not self.controller.answer_approval(self.approval.text):
                    self.state.notice="Approval not submitted: type approve <full operation_id> exactly."
                else:
                    self.approval.text=""
                    self.state.notice="Approval submitted; verifying operation."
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
                        self.state.notice = "Running: recorded trends shown; reopen later to refresh."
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
                self.state.notice="Returned to approval; denial not submitted."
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
                self.state.notice = "Stopping task; draft and unsent queue preserved."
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
            self.state.notice = "Settings cancelled; Press Ctrl+C again to exit"
        elif self._sessions_open:
            self.session_picker.close()
            self.state.notice = "Returned to task; Press Ctrl+C again to exit"
        elif self.controller.active.is_set():
            self.controller.cancel()
            self.state.notice = "Cancellation requested; Ctrl+C again to exit after cleanup."
        elif self.state.view == "files" and self.app.layout.has_focus(self.file_search):
            self.file_search.buffer.reset()
            self.state.notice = "File filter cleared; Press Ctrl+C again to exit"
        else:
            if self.palette_open:
                self._close_palette(restore=False)
            self.draft.text = ""
            self.state.notice = "Press Ctrl+C again to exit"
        if not event.is_repeat and self.controller.queued_messages():
            self.state.notice += f"; {len(self.controller.queued_messages())} unsent messages will be discarded on exit"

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
                self.body.buffer.cursor_position = 0
                self.body.window.vertical_scroll = 0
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
                self.state.notice = "Selected entry no longer exists; returned to available level."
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
                        fragments.append([("class:message.user" if line.startswith("❯ ") else "class:message.assistant", line[:2]), ("class:message.text", line[2:])])
                    elif line.startswith("  ! "):
                        fragments.append([("class:error", line)])
                    elif line.startswith(("  · ", "  + ")):
                        fragments.append([("class:hint", line)])
                    else:
                        fragments.append([("", line)])
        text = self._text(text)
        if fragments is not None:
            fragments = [[(style, self._text(value)) for style, value in row] for row in fragments]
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
