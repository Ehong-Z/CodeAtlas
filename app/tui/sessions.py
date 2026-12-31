"""Pi session selector adapted to bounded CodeAtlas inspection and recovery."""
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.widgets import TextArea

from app.agent.conversation import CHAT_POLICY_VERSION
from app.tui.palette import filter_commands
from app.tui.panels import observed, session_row, session_title, timestamp
from app.tui.text import fit, safe_text, wrap


class SessionPicker:
    def __init__(self, ui):
        self.ui = ui
        self.document = Document("")
        self.focus = None
        self.data = None
        self.detail = None
        self.selected = None
        self.index = 0
        self.waiting = ""
        self.message = ""
        self.query = TextArea(multiline=False, height=1, wrap_lines=False, history=DummyHistory(), name="session-search")
        self.query.buffer.on_text_changed += lambda _: self._query_changed()
        self.preview = TextArea(read_only=True, scrollbar=False, wrap_lines=True, name="session-preview")
        self.preview.window.always_hide_cursor = Condition(lambda: True)
        keys = self._keys()
        self.query.control.key_bindings = keys
        self.preview.control.key_bindings = keys
        self.container = HSplit([
            Window(FormattedTextControl(self._title), height=2, style="class:title", wrap_lines=False),
            ConditionalContainer(HSplit([
                VSplit([Window(FormattedTextControl(self.ui._text("❯ ")), width=2), self.query], height=1),
                Window(height=1, char=self.ui._text("─"), style="class:input-rule"),
                Window(FormattedTextControl(self._rows), wrap_lines=False),
            ]), filter=Condition(lambda: self.selected is None)),
            ConditionalContainer(self.preview, filter=Condition(lambda: self.selected is not None)),
            ConditionalContainer(Window(FormattedTextControl(self._action), height=1),
                filter=Condition(lambda: self.selected is not None)),
            Window(FormattedTextControl(self._message), height=1, style="class:hint", wrap_lines=False),
            Window(height=1, char=self.ui._text("─"), style="class:input-rule"),
            Window(FormattedTextControl(self._hint), height=1, style="class:hint", wrap_lines=False),
        ], modal=True)

    def open(self):
        self.document = self.ui.draft.buffer.document
        if self.document.text.strip() in {"/sessions", "/resume"}:
            self.document = Document("")
        self.focus = self.ui.app.layout.current_control
        self.ui._sessions_open = True
        self.selected, self.detail = None, None
        self.query.buffer.reset()
        self.data = self.ui.state.views.get("sessions")
        self.refresh()
        self.ui.app.layout.focus(self.query)

    def close(self):
        self.waiting = ""
        self.ui._sessions_open = False
        self.ui._changing_menu = True
        try:
            self.ui.draft.buffer.document = self.document
        finally:
            self.ui._changing_menu = False
        self.ui.app.layout.focus(self.focus or self.ui.draft.control)
        self.ui.app.invalidate()

    def _query_changed(self):
        self.index = 0

    def _items(self):
        sessions = (self.data or {}).get("sessions", []) if (self.data or {}).get("status") == "ok" else []
        by_id = {session["session_id"]: session for session in sessions}
        pairs = [(session_title(session), session["session_id"]) for session in sessions]
        return [by_id[key] for _, key in filter_commands(pairs, self.query.text.strip())]

    def _budget(self):
        return min(12, max(1, self.ui._size()[1] - 9))

    def _title(self):
        return fit("Session preview" if self.selected is not None else "Sessions · Current workspace", self.ui._size()[0], pad=False)

    def _rows(self):
        width, _ = self.ui._size()
        items = self._items()
        if not items:
            text = "Loading sessions..." if self.waiting else "Sessions not loaded" if self.data is None else "No matching sessions" if self.query.text.strip() else "No saved sessions"
            if self.data and self.data.get("status") != "ok":
                text = "Session unavailable; Ctrl+R retries"
            return [("class:hint", fit(text, width, pad=False))]
        self.index = min(self.index, len(items) - 1)
        budget = self._budget()
        # Pi SessionList.render keeps the selected row near the viewport center.
        start = max(0, min(self.index - budget // 2, len(items) - budget))
        rows: list[tuple[str, str]] = []
        for index in range(start, min(start + budget, len(items))):
            if rows:
                rows.append(("", "\n"))
            rows.extend(session_row(items[index], selected=index == self.index, width=width))
        return [(style, self.ui._text(text)) for style, text in rows]

    def _message(self):
        data = self.detail if self.selected is not None else self.data
        text = self.message or observed(data)
        if self.selected is None and self._items():
            text = f"{self.index + 1}/{len(self._items())} · " + text
        return fit(self.ui._text(text), self.ui._size()[0], pad=False)

    def _hint(self):
        text = ("↑↓ scroll · " + ("Enter verify and resume · " if self._can_resume() else "") + "Esc back to list · Ctrl+R refresh") if self.selected is not None else "Search · ↑↓ select · Enter preview · Esc back · Ctrl+R refresh"
        return fit(self.ui._text(text), self.ui._size()[0], pad=False)

    def refresh(self):
        if self.waiting:
            return
        name, argument = ("session", self.selected["session_id"]) if self.selected is not None else ("sessions", "")
        if self.ui.controller.request_view(name, argument):
            self.waiting = name + (":" + argument if argument else "")
            self.message = "Loading preview..." if self.selected is not None else "Loading sessions; search remains available."
        else:
            self.message = "Cannot load; latest snapshot shown; Ctrl+R after task to retry."

    def observe(self, event):
        if event.get("type") == "view_loaded" and event.get("key") == self.waiting:
            self.waiting, self.message = "", ""
            if self.selected is None:
                self.data = event["data"]
            else:
                self.detail = event["data"]
                self._render_preview()
        elif event.get("type") == "worker_error" and self.waiting:
            self.waiting = ""
            self.message = "Load failed; Ctrl+R retry, Esc back."

    def _render_preview(self):
        width, _ = self.ui._size()
        data = self.detail or {}
        if data.get("status") != "ok":
            text = "Preview unavailable; Ctrl+R retries.\n" + safe_text(data.get("error", {}).get("code", ""))
        else:
            session = data.get("session", {})
            lines = [session_title(self.selected), "", "Session " + safe_text(session.get("session_id")),
                "Workspace " + safe_text(session.get("workspace")), "Status " + safe_text(session.get("status", "unknown")), ""]
            # The bounded inspection API deliberately omits full conversation bodies.
            answers = [event for event in data.get("events", []) if event.get("type") == "run_finished" and event.get("answer")]
            if answers:
                lines.append("Latest recorded result")
                for event in answers[-3:]:
                    answer = safe_text(event["answer"])
                    lines.extend(["", answer[:2000] + ("\n[Result truncated]" if len(answer) > 2000 else "")])
            else:
                lines.append("No recorded answer in this range.")
                for event in data.get("events", [])[-8:]:
                    lines.append(f"{timestamp(event.get('timestamp', event.get('created_at')))}  {safe_text(event.get('type'))}  {safe_text(event.get('status', ''))}")
            lines.extend(["", f"Operations {len(data.get('operations', []))} · Checkpoint {len(data.get('checkpoints', []))} · Receipt {len(data.get('receipts', []))}",
                "Verify workspace and outcome before resuming; approvals are not replayed."])
            text = "\n".join(lines)
        text = wrap(text, width)
        if self.preview.text != text:
            position = min(self.preview.buffer.cursor_position, len(text))
            self.preview.buffer.set_document(Document(text, position), bypass_readonly=True)

    def _can_resume(self):
        data = self.detail or {}
        session = data.get("session", {})
        return (self.selected is not None and not self.waiting and data.get("status") == "ok"
            and session.get("session_id") == self.selected["session_id"] and session.get("workspace") == str(self.ui.workspace)
            and session.get("policy_version") == CHAT_POLICY_VERSION and not data.get("operations"))

    def _action(self):
        label = "› Verify and resume session" if self._can_resume() else "Loading preview..." if self.waiting else "Read-only record" if self.detail else "Preview not loaded · Ctrl+R retries"
        return [("class:title", fit(label, self.ui._size()[0], pad=False))]

    def enter(self):
        if self.selected is not None:
            if self._can_resume():
                if self.ui.state.approval or self.ui.state.closing:
                    self.message = "Resolve current approval or exit first."
                elif self.ui.command("/resume " + self.selected["session_id"]):
                    self.close()
                    self.ui.state.follow = True
                    self.ui.state.notice = "Verifying session and workspace..."
                else:
                    self.message = "Finish current task or reconcile outcome before resuming."
            return
        items = self._items()
        if self.waiting or not items:
            return
        self.selected = items[min(self.index, len(items) - 1)]
        self.detail = None
        self.preview.buffer.set_document(Document("Loading preview..."), bypass_readonly=True)
        self.refresh()
        self.ui.app.layout.focus(self.preview)

    def escape(self):
        if self.selected is not None:
            self.selected, self.detail, self.waiting, self.message = None, None, "", ""
            self.ui.app.layout.focus(self.query)
        else:
            self.close()

    def _keys(self):
        keys = KeyBindings()
        @keys.add("enter")
        def enter(event):
            self.enter()
        @keys.add("escape")
        def escape(event):
            self.escape()
        @keys.add("c-r")
        def refresh(event):
            self.refresh()
        @keys.add("up", filter=Condition(lambda: self.selected is None))
        @keys.add("down", filter=Condition(lambda: self.selected is None))
        @keys.add("pageup", filter=Condition(lambda: self.selected is None))
        @keys.add("pagedown", filter=Condition(lambda: self.selected is None))
        def move(event):
            delta = -1 if event.key_sequence[-1].key in {"up", "pageup"} else 1
            if event.key_sequence[-1].key in {"pageup", "pagedown"}:
                delta *= self._budget()
            self.index = max(0, min(self.index + delta, len(self._items()) - 1))
        return keys
