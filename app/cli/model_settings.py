"""Interactive model configuration and user-config persistence."""

from contextlib import ExitStack, contextmanager
import json
import os
import stat
from pathlib import Path
import sys
import tempfile

from prompt_toolkit import PromptSession
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.output.defaults import create_output

from app.core.config import _configuration_values, environment_value
from app.core.credentials import CredentialError, delete_api_key, load_api_key, save_api_key
from app.core.model_settings import ModelSettingsError, prepare_model_settings, same_model_identity, validate_endpoint
from app.core.paths import default_config_path
from app.policy.paths import _check_existing_components
from app.models.redaction import redact_text, redaction_secrets
from app.models.model_discovery import ModelDiscoveryError, discover_models


PROVIDERS = {
    "custom": (None, None),
    "deepseek": ("openai_chat", "https://api.deepseek.com"),
    "openai": ("openai_chat", "https://api.openai.com/v1"),
    "anthropic": ("anthropic_messages", "https://api.anthropic.com/v1"),
    "gemini": ("gemini", "https://generativelanguage.googleapis.com/v1beta"),
}

REASONING_LEVELS = (
    ("default", "Default · Provider setting"), ("none", "Disable reasoning"),
    ("minimal", "Minimal"), ("low", "Low"), ("medium", "Medium"),
    ("high", "High"), ("xhigh", "Higher"), ("max", "Maximum"), ("ultra", "Extra high"),
)


def _read_config(path):
    _configuration_values(path, required=False)
    return path.read_bytes() if path.exists() else None


@contextmanager
def _config_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    target = path.with_name(path.name + ".lock")
    _check_existing_components(target)
    with target.open("a+b") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 1:
            raise ValueError("Invalid configuration lock file.")
        if not metadata.st_size:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        if sys.platform == "win32":
            import msvcrt
            def lock():
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            def unlock():
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def lock():
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            def unlock():
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        try:
            lock()
        except OSError:
            raise ValueError("Another process is saving configuration; retry later.") from None
        try:
            yield
        finally:
            unlock()


def _replace_config(path, content, expected):
    if _read_config(path) != expected:
        raise ValueError("Configuration changed by another process; reopen settings.")
    path.parent.mkdir(parents=True, exist_ok=True)
    _check_existing_components(path.parent)
    if content is None:
        path.unlink(missing_ok=True)
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".codeatlas-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if _read_config(path) != expected:
            raise ValueError("Configuration changed by another process; reopen settings.")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class ModelSettingsSession:
    def __init__(self, config, path=None, *, environ=None, sources=None):
        self.config = config
        self.path = Path(path) if path is not None else default_config_path()
        self.environ = dict(os.environ if environ is None else environ)
        self.sources = sources or {}
        self.api_key = environment_value(self.environ, "CODEATLAS_MODEL_API_KEY")
        self.key_source = "environment" if self.api_key is not None else "none"
        self.notice = ""
        self.secrets = []
        self._original = _read_config(self.path)
        if self.api_key is None and config.model_endpoint:
            try:
                self.api_key = load_api_key(config.model_endpoint, config.model_protocol)
                self.key_source = "system" if self.api_key else "none"
            except (CredentialError, ModelSettingsError):
                self.notice = "System credentials unavailable; enter a key for this session in settings."
        if self.api_key:
            self.secrets.append(self.api_key)

    def build_model(self):
        from app.cli.codeatlas import build_chat_model
        return build_chat_model(self.config, api_key=self.api_key)

    def discovery_candidate(self, payload):
        candidate, key = prepare_model_settings(self.config, self.api_key, payload, validate_options=False)
        if not same_model_identity(self.config, candidate) and "api_key" not in payload and not payload.get("clear_api_key"):
            try:
                key = load_api_key(candidate.model_endpoint, candidate.model_protocol) or ""
            except CredentialError:
                key = ""
        if key and key not in self.secrets:
            self.secrets.append(key)
        return candidate, key

    def update(self, payload):
        candidate, key = prepare_model_settings(self.config, self.api_key, payload)
        if not candidate.model_endpoint:
            raise ModelSettingsError()
        with ExitStack() as stack:
            try:
                stack.enter_context(_config_lock(self.path))
            except OSError:
                return self._activate(candidate, key, "Config save failed; settings and key apply to this session only; saved configuration unchanged.", "memory" if key else "none")
            return self._update(payload, candidate, key)

    def _update(self, payload, candidate, key):
        identity_changed = not same_model_identity(self.config, candidate)
        source = self.key_source
        if identity_changed and "api_key" not in payload and not payload.get("clear_api_key"):
            try:
                key = load_api_key(candidate.model_endpoint, candidate.model_protocol) or ""
            except CredentialError:
                key = ""
            source = "system" if key else "none"
        existing, _ = _configuration_values(self.path, required=False)
        values = {**existing, **{name: getattr(candidate, name) for name in
            ("model_protocol", "model_endpoint", "model_name", "model_reasoning_effort")}}
        lines = ["[codeatlas]"]
        for name, value in values.items():
            if value is not None:
                rendered = str(value).lower() if isinstance(value, bool) else json.dumps(value, ensure_ascii=False)
                lines.append(f"{name} = {rendered}")
        content = ("\n".join(lines) + "\n").encode("utf-8")
        try:
            _replace_config(self.path, content, self._original)
        except OSError:
            return self._activate(candidate, key, "Config save failed; settings and key apply to this session only; saved configuration unchanged.", "memory" if key else "none")
        message = "Settings saved; future requests use new configuration."
        try:
            if payload.get("clear_api_key"):
                delete_api_key(candidate.model_endpoint, candidate.model_protocol)
                source = "none"
            elif payload.get("api_key"):
                save_api_key(candidate.model_endpoint, candidate.model_protocol, key)
                source = "system"
        except CredentialError:
            _replace_config(self.path, self._original, content)
            message = "Credential save failed; settings and key apply to this session only; saved configuration unchanged."
            source = "memory" if key else "none"
        else:
            self._original = content
        return self._activate(candidate, key, message, source)

    def _activate(self, candidate, key, message, source):
        self.config, self.api_key = candidate, key
        if key and key not in self.secrets:
            self.secrets.append(key)
        self.key_source = source
        self.notice = message
        return message

    def reasoning_choices(self):
        choices = []
        for level, description in REASONING_LEVELS:
            try:
                prepare_model_settings(self.config, self.api_key, {"model_reasoning_effort": None if level == "default" else level})
            except ModelSettingsError:
                continue
            choices.append((level, description))
        return choices

    def configure_reasoning(self, effort=None):
        try:
            if effort is None:
                choices = self.reasoning_choices()
                current = self.config.model_reasoning_effort or "default"
                print("Reasoning effort · Provider support required; /cancel cancels", file=sys.stderr)
                for index, (level, description) in enumerate(choices, 1):
                    print(f"  {index}. {'✓ ' if level == current else '  '}{level} · {description}", file=sys.stderr)
                print(f"Choose [{current}]: ", end="", file=sys.stderr, flush=True)
                effort = input().strip() or current
                if effort.isascii() and effort.isdecimal() and 1 <= int(effort) <= len(choices):
                    effort = choices[int(effort) - 1][0]
            if effort == "/cancel":
                return False
            message = self.update({"model_reasoning_effort": None if effort == "default" else effort})
            print(f"Reasoning effort {effort}; applies next turn.{message}", file=sys.stderr)
            return True
        except (EOFError, KeyboardInterrupt):
            print("Reasoning settings cancelled.", file=sys.stderr)
        except (OSError, ValueError):
            print("Reasoning unchanged; check option, model compatibility or config.", file=sys.stderr)
        return False

    def configure(self):
        print("Model settings · Key masked with *; /cancel cancels.", file=sys.stderr)
        print(f"Current key: {'Configured' if self.api_key else 'Not configured'} ({self.key_source})", file=sys.stderr)
        print("Enter keeps current value; /protocol edits protocol, /reasoning edits effort, /models loads models.", file=sys.stderr)
        print("Configuration priority: CLI > environment > config > defaults; settings apply to future requests.", file=sys.stderr)
        for name, source in self.sources.items():
            if name.startswith("model_"):
                print(f"{name}: {source}", file=sys.stderr)
        payload = {"model_protocol": self.config.model_protocol, "model_reasoning_effort": self.config.model_reasoning_effort}
        secrets = list(self.secrets)
        try:
            def read():
                value = input().strip()
                if value == "/cancel":
                    raise EOFError()
                return value

            def choice(label, options, default):
                print(label, file=sys.stderr)
                for index, (value, title) in enumerate(options, 1):
                    print(f"  {index}. {title}", file=sys.stderr)
                selected = next(index for index, (value, title) in enumerate(options, 1) if value == default)
                print(f"Choose [{selected}]: ", end="", file=sys.stderr, flush=True)
                value = read()
                if not value:
                    return default
                if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(options):
                    return options[int(value) - 1][0]
                if value in {item[0] for item in options}:
                    return value
                raise ModelSettingsError()

            def field(label, default):
                while True:
                    with redaction_secrets(*secrets):
                        print(f"{label} [{redact_text(default or 'Empty')}]: ", end="", file=sys.stderr, flush=True)
                    value = read()
                    if value == "/protocol":
                        payload["model_protocol"] = choice("API protocol", (("openai_chat", "OpenAI Chat Completions"), ("openai_responses", "OpenAI Responses"), ("anthropic_messages", "Anthropic Messages"), ("gemini", "Gemini")), payload["model_protocol"])
                    elif value == "/reasoning":
                        effort = choice("Reasoning effort", REASONING_LEVELS, payload["model_reasoning_effort"] or "default")
                        payload["model_reasoning_effort"] = None if effort == "default" else effort
                    else:
                        return value or default

            provider = choice("Provider", (("deepseek", "DeepSeek"), ("openai", "OpenAI"), ("anthropic", "Anthropic"), ("gemini", "Gemini"), ("custom", "Custom relay / local service")), "custom")
            protocol, endpoint = PROVIDERS[provider]
            if protocol:
                payload["model_protocol"] = protocol
            if endpoint is None and self.config.model_endpoint:
                try:
                    endpoint = validate_endpoint(self.config.model_endpoint, self.config.model_protocol)
                except ModelSettingsError:
                    endpoint = ""
            payload["model_endpoint"] = field("Endpoint", endpoint or "")
            payload["model_endpoint"] = validate_endpoint(payload["model_endpoint"], payload["model_protocol"])
            # The TUI settings callback already runs inside an asyncio loop.
            key = PromptSession[str](history=DummyHistory(), output=create_output(stdout=sys.stderr)).prompt(
                "API key (masked; Enter keeps same connection; /delete removes; /cancel cancels): ",
                is_password=True, wrap_lines=False, in_thread=True).strip()
            if key == "/cancel":
                return False
            if key == "/delete":
                payload["clear_api_key"] = True
            elif key:
                payload["api_key"] = key
                secrets.append(key)
            models: list[str] = []
            default_model = self.config.model_name if self.config.model_endpoint else ""
            while True:
                model = field("Model name (manual entry or /models)", default_model)
                if model != "/models":
                    payload["model_name"] = models[int(model) - 1] if model.isascii() and model.isdecimal() and 1 <= int(model) <= len(models) else model
                    break
                candidate, candidate_key = self.discovery_candidate({**payload, "model_name": default_model or "model-list"})
                if candidate_key:
                    secrets.append(candidate_key)
                print("Loading model list (does not save settings)...", file=sys.stderr)
                try:
                    with redaction_secrets(*secrets):
                        result = discover_models(candidate, candidate_key)
                        models = [item["id"] for item in result["models"]]
                        for index, identifier in enumerate(models, 1):
                            print(f"  {index}. {redact_text(identifier)}", file=sys.stderr)
                    if result["truncated"]:
                        print("List truncated; model name can be entered manually.", file=sys.stderr)
                    if len(models) == 1:
                        default_model = models[0]
                    elif models:
                        print("Choose a number or enter a model name; Enter keeps current model.", file=sys.stderr)
                    else:
                        print("No models; enter model name manually.", file=sys.stderr)
                except ModelDiscoveryError:
                    models = []
                    print("Model list failed; check connection or enter model name.", file=sys.stderr)
            candidate, _ = prepare_model_settings(self.config, self.api_key, payload)
            with redaction_secrets(*secrets):
                print(redact_text(f"Confirm before saving: {candidate.model_protocol} · {candidate.model_endpoint} · {candidate.model_name} · Reasoning effort {candidate.model_reasoning_effort or 'default'}"), file=sys.stderr)
            print("Enter saves; cancel discards: ", end="", file=sys.stderr, flush=True)
            action = read() or "save"
            if action != "save":
                return False
            print(self.update(payload), file=sys.stderr)
            return True
        except (EOFError, KeyboardInterrupt):
            print("Model settings cancelled.", file=sys.stderr)
        except (OSError, ValueError):
            print("Settings not saved; check fields, config or terminal input.", file=sys.stderr)
        return False
