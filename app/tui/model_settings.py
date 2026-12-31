"""Inline model picker and staged connection editor on the existing terminal surface."""
import asyncio

from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
from prompt_toolkit.widgets import TextArea

from app.cli.model_settings import PROVIDERS, REASONING_LEVELS
from app.core.model_settings import prepare_model_settings, same_model_identity, validate_endpoint
from app.models.model_discovery import ModelDiscoveryError, discover_models
from app.models.redaction import redact_text, redaction_secrets
from app.tui.palette import filter_commands
from app.tui.text import fit


PROTOCOLS = (
    ("openai_chat", "OpenAI Chat Completions"),
    ("openai_responses", "OpenAI Responses"),
    ("anthropic_messages", "Anthropic Messages"), ("gemini", "Gemini"),
)
PROVIDER_NAMES = {"custom": "Custom / local service", "deepseek": "DeepSeek", "openai": "OpenAI", "anthropic": "Anthropic", "gemini": "Gemini"}
FIELDS = {"model_endpoint": "Endpoint", "api_key": "API Key", "model_name": "Model ID"}


class ModelSettingsPanel:
    def __init__(self, ui):
        self.ui = ui
        self.mode = "form"
        self.index = 0
        self.payload: dict = {}
        self.cache: dict[tuple, list[str]] = {}
        self.generation = 0
        self.loading = False
        self.message = ""
        self.switching = False
        self.document = Document("")
        self.editor = TextArea(multiline=False, height=1, wrap_lines=False, history=DummyHistory(),
            password=Condition(lambda: self.mode == "api_key"),
            prompt=lambda: self.ui._text("API Key › " if self.mode == "api_key" else "❯ "),
            input_processors=[ConditionalProcessor(AfterInput("Paste API key (masked with *)", style="class:hint"),
                filter=Condition(lambda: self.mode == "api_key" and not self.editor.text))],
            read_only=Condition(lambda: not self.editable), name="model-settings-input", style="class:input")
        self.editor.window.always_hide_cursor = Condition(lambda: not self.editable)
        self.editor.buffer.on_text_changed += lambda _: self._query_changed()
        self.editor.control.key_bindings = self._keys()
        self.container = HSplit([
            Window(FormattedTextControl(self._title), height=2, style="class:title"),
            Window(FormattedTextControl(self._rows), wrap_lines=False,
                dont_extend_height=Condition(lambda: self.mode in FIELDS)),
            Window(FormattedTextControl(self._message), height=2, style="class:hint", wrap_lines=False),
            Window(height=1, char=self.ui._text("─"), style="class:input-rule"),
            self.editor,
            Window(height=1, char=self.ui._text("─"), style="class:input-rule"),
            Window(FormattedTextControl(self._hint), height=1, style="class:hint", wrap_lines=False),
            ConditionalContainer(Window(), filter=Condition(lambda: self.mode in FIELDS)),
        ], modal=True)

    @property
    def editable(self):
        return self.mode in {*FIELDS, "models"}

    def open(self, *, switching=False):
        self.document = self.ui.draft.buffer.document
        if self.document.text.strip() in {"/settings", "/model"}:
            self.document = Document("")
        self.payload = {}
        self.switching = switching and bool(self.ui.config.model_endpoint)
        self.ui._settings_open = True
        self.message = ""
        self.mode = ""
        self._show("models" if self.switching else "form")

    def close(self):
        self.generation += 1
        self.loading = False
        self.payload = {}
        self.editor.buffer.reset()
        self.ui._settings_open = False
        self.ui._changing_menu = True
        try:
            self.ui.draft.buffer.document = self.document
        finally:
            self.ui._changing_menu = False
        self.ui.app.layout.focus(self.ui.draft)
        self.ui.app.invalidate()

    def _show(self, mode, text=""):
        previous = self.mode
        self.mode, self.index = mode, 0
        if mode == "form":
            field = "models" if previous == "model_name" else previous
            self.index = next((index for index, item in enumerate(self._items()) if item[0] == field), 0)
        self.editor.buffer.reset(Document(text, len(text)))
        self.ui.app.layout.focus(self.editor)
        self.ui.app.invalidate()

    def _query_changed(self):
        if self.mode == "models":
            self.index = 0
        elif self.mode in FIELDS:
            self.message = ""

    def _value(self, field):
        return self.payload.get(field, getattr(self.ui.config, field))

    def _identity(self):
        protocol = self._value("model_protocol")
        return protocol, validate_endpoint(self._value("model_endpoint"), protocol)

    def _title(self):
        title = "Switch model" if self.mode == "models" or self.switching else "Connection details" if self.mode == "details" else "Model connection"
        if self.mode in FIELDS:
            title += " / " + FIELDS[self.mode]
        return fit(title, self.ui._size()[0], pad=False)

    def _key_label(self):
        if self.payload.get("clear_api_key"):
            return "Pending removal"
        if self.payload.get("api_key"):
            return "Entered · Unsaved"
        try:
            candidate, _ = prepare_model_settings(self.ui.config, None, self.payload, validate_options=False)
            same = same_model_identity(self.ui.config, candidate)
        except ValueError:
            same = False
        if not same:
            return "Read system credential for this connection on save"
        return "Configured" if self.ui.model_settings.api_key else "Not configured"

    def _items(self):
        if self.mode == "form":
            return [
                ("provider", "Provider preset", "Choose endpoint and protocol"),
                ("model_endpoint", "Endpoint", self._value("model_endpoint") or "Not configured"),
                ("protocol", "API protocol", self._value("model_protocol")),
                ("api_key", "API Key", self._key_label()),
                ("models", "Model", self._value("model_name") or "Not configured"),
                ("reasoning", "Reasoning effort", self._value("model_reasoning_effort") or "default"),
                ("details", "Advanced details", "Config source and location"),
                ("save", "Save", "Applies to future requests"), ("cancel", "Cancel", "Discard changes"),
            ]
        if self.mode == "provider":
            return [(key, title, "") for key, title in PROVIDER_NAMES.items()]
        if self.mode == "protocol":
            return [(key, title, "✓" if key == self._value("model_protocol") else "") for key, title in PROTOCOLS]
        if self.mode == "reasoning":
            current = self._value("model_reasoning_effort") or "default"
            return [(key, ("✓ " if key == current else "") + key, description) for key, description in REASONING_LEVELS]
        if self.mode == "models":
            try:
                cached = self.cache.get(self._identity(), [])
            except ValueError:
                cached = []
            current = self._value("model_name")
            names = list(dict.fromkeys([current, *cached]))
            models = [(name, "Current configuration" if name == self.ui.config.model_name else "Unsaved" if name == current else "Loaded · Unverified") for name in names if name]
            matches = filter_commands(models, self.editor.text.strip())
            return [("model:" + name, name, label) for name, label in matches] + [
                ("refresh", "Refresh models", "Loading endpoint" if self.loading else "Manual network request"),
                ("model_name", "Enter model ID", ""),
                ("form", "Edit connection" if self.switching else "Back to connection", ""),
            ]
        return []

    def _rows(self):
        width, height = self.ui._size()
        rows = []
        if self.mode == "details":
            service = self.ui.model_settings
            lines = ["Startup priority: CLI > environment > config > defaults", "Saved settings apply now; startup keeps the priority above.",
                "Config file: " + str(service.path), "Key source: " + service.key_source,
                *[f"{name}: {source}" for name, source in service.sources.items() if name.startswith("model_")]]
        elif self.mode in FIELDS:
            lines = ["Endpoint  " + (self._value("model_endpoint") or "Not configured"),
                "Current key  " + self._key_label(), "Leave blank to keep; /delete removes."] if self.mode == "api_key" else ["Enter stages; save connection to apply."]
        else:
            items = self._items()
            self.index %= max(1, len(items))
            budget = min(10, max(1, height - 8))
            start = max(0, min(self.index - budget // 2, len(items) - budget))
            for index, (_, title, value) in enumerate(items[start:start + budget], start):
                selected = index == self.index
                label = ("› " if selected else "  ") + title
                if value:
                    column = max(2, int(width * .65)) if self.mode == "models" else min(22, max(2, width // 2))
                    label = fit(label, column) + "  " + str(value)
                rows.append(("class:palette.selected" if selected else "", label))
            lines = []
        rows.extend(("class:hint", line) for line in lines[:max(1, height - 8)])
        result = []
        with redaction_secrets(*self.ui.model_settings.secrets):
            for index, (style, text) in enumerate(rows):
                if index:
                    result.append(("", "\n"))
                result.append((style, fit(self.ui._text(redact_text(text)), width, pad=False)))
        return result

    def _message(self):
        if self.mode == "api_key":
            default = f"Entered {len(self.editor.text)} chars · Input masked" if self.editor.text else "Paste API key; Ctrl+S saves connection."
        else:
            default = "Search configured or loaded models; Enter confirms." if self.mode == "models" else "Changes staged; Ctrl+S or Save connection to apply."
        text = self.message or default
        return fit(self.ui._text(text), self.ui._size()[0], pad=False)

    def _hint(self):
        text = "Ctrl+S save · Enter stage · Esc back" if self.mode in FIELDS else "Search · ↑↓ select · Enter confirm · Esc back" if self.mode == "models" else "Ctrl+S save · ↑↓ select · Enter edit · Esc cancel" if self.mode == "form" else "↑↓ select · Enter edit · Esc back"
        return fit(self.ui._text(text), self.ui._size()[0], pad=False)

    def _stage(self, field, value):
        changes = {**self.payload, field: value}
        prepare_model_settings(self.ui.config, self.ui.model_settings.api_key, changes, validate_options=False)
        if field in {"model_endpoint", "model_protocol", "api_key", "clear_api_key"}:
            self.generation += 1
            self.loading = False
            self.cache.clear()
        self.payload = changes

    def enter(self, *, save=False):
        try:
            if self.mode in FIELDS:
                field, value = self.mode, self.editor.text.strip()
                if field == "api_key":
                    if value == "/delete":
                        self.payload.pop("api_key", None)
                        self._stage("clear_api_key", True)
                    elif value:
                        self._stage("api_key", value)
                        self.payload.pop("clear_api_key", None)
                        if value not in self.ui.model_settings.secrets:
                            self.ui.model_settings.secrets.append(value)
                elif value:
                    self._stage(field, value)
                if save:
                    self.editor.buffer.reset()
                    self.save()
                elif field == "model_name" and self.switching:
                    self.save()
                else:
                    self._show("form")
                return
            items = self._items()
            if not items:
                return
            action = items[self.index % len(items)][0]
            if self.mode in {"provider", "protocol", "reasoning"}:
                if self.mode == "provider":
                    protocol, endpoint = PROVIDERS[action]
                    if protocol:
                        # Replace both together so a former native URL is not validated as the new protocol.
                        changes = {**self.payload, "model_protocol": protocol, "model_endpoint": endpoint, "model_reasoning_effort": None}
                        prepare_model_settings(self.ui.config, self.ui.model_settings.api_key, changes, validate_options=False)
                        self.payload = changes
                        self.generation += 1
                        self.loading = False
                        self.cache.clear()
                else:
                    self._stage("model_protocol" if self.mode == "protocol" else "model_reasoning_effort", None if action == "default" else action)
                self._show("form")
            elif action.startswith("model:"):
                self._stage("model_name", action.removeprefix("model:"))
                self.save() if self.switching else self._show("form")
            elif action == "refresh":
                self.refresh()
            elif action == "save":
                self.save()
            elif action == "cancel":
                self.close()
            else:
                if action == "form":
                    self.switching = False
                text = (self._value(action) or "") if action in FIELDS and action != "api_key" else ""
                if action == "model_name" and self.mode == "models" and self.editor.text.strip():
                    text = self.editor.text.strip()
                self._show(action, text)
        except (OSError, ValueError):
            self.message = "Invalid key; paste one API key without spaces or newlines." if self.mode == "api_key" else "Changes not applied; check fields, protocol or config."

    def save(self):
        if self.ui.controller.active.is_set() or self.ui.state.approval or self.ui.state.closing:
            self.message = "Wait for task and approval before saving."
            return
        try:
            message = self.ui.controller.update_model(self.payload)
        except (OSError, ValueError):
            self.message = "Save failed; check fields and config; restart after external changes."
            return
        self.ui.config = self.ui.model_settings.config
        self.ui.state.views.update({"model_name": self.ui.config.model_name, "model_configured": bool(self.ui.config.model_endpoint)})
        self.ui.state.model_status = None
        self.ui.state.notice = message
        self.close()

    def refresh(self):
        if self.loading:
            return
        try:
            candidate, key = self.ui.model_settings.discovery_candidate(self.payload)
            identity = self._identity()
            if not candidate.model_endpoint:
                raise ValueError()
        except (OSError, ValueError):
            self.message = "Enter a valid endpoint and protocol first."
            return
        self.generation += 1
        generation = self.generation
        self.loading = True
        self.message = "Loading models; search or go back."

        async def load():
            def fetch():
                with redaction_secrets(*self.ui.model_settings.secrets):
                    return discover_models(candidate, key)
            try:
                result = await asyncio.to_thread(fetch)
            except ModelDiscoveryError as error:
                message = "Load failed: " + str(error)
            except (OSError, ValueError):
                message = "Load failed; retry or enter a model ID."
            else:
                message = "List loaded; availability unverified." if result["models"] else "No models; enter a model ID."
                if result["truncated"]:
                    message = "List truncated; search or enter a model ID."
                if generation == self.generation:
                    self.cache[identity] = [item["id"] for item in result["models"]]
            if generation == self.generation and self.ui._settings_open:
                self.loading = False
                self.message = message
                self.ui.app.invalidate()
        self.ui.app.create_background_task(load())

    def escape(self):
        if self.mode == "form" or (self.mode == "models" and self.switching):
            self.close()
        else:
            self.message = ""
            self._show("models" if self.switching else "form")

    def _keys(self):
        keys = KeyBindings()
        @keys.add("enter")
        def enter(event):
            self.enter()
        @keys.add("escape")
        def escape(event):
            self.escape()
        @keys.add("c-s", filter=Condition(lambda: self.mode in FIELDS or self.mode == "form"))
        def save(event):
            self.enter(save=True) if self.mode in FIELDS else self.save()
        @keys.add("up")
        @keys.add("s-tab")
        def up(event):
            self.index = (self.index - 1) % max(1, len(self._items()))
        @keys.add("down")
        @keys.add("tab")
        def down(event):
            self.index = (self.index + 1) % max(1, len(self._items()))
        return keys
