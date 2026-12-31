"""Bounded streaming redaction for model text and structured events."""

from __future__ import annotations

import json
import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar


_REDACTED = "<redacted>"
_NAMES = (
    "authorization", "auth", "api_key", "api-key", "apikey", "access_token",
    "access-token", "accesstoken", "token", "secret", "password", "passwd",
    "private_key", "private-key", "privatekey",
)
_SCHEMES = ("bearer", "basic")
_JSON_BYTE_BUDGET = 1024 * 1024
_JSON_NODE_BUDGET = 10000
_JSON_DEPTH_LIMIT = 16
_SENSITIVE_FIELDS = tuple({name.replace("-", "_") for name in _NAMES})
_MEMORY_SECRETS: ContextVar[tuple[str, ...]] = ContextVar("codeatlas_redaction_secrets", default=())


@contextmanager
def redaction_secrets(*values: str | None):
    """Protect process-memory credentials within one request or task context."""
    if any(value is not None and not isinstance(value, str) for value in values):
        raise TypeError("Redaction credentials must be strings.")
    combined = tuple(sorted({*_MEMORY_SECRETS.get(), *(value for value in values if value)}, key=len, reverse=True))
    token = _MEMORY_SECRETS.set(combined)
    try:
        yield
    finally:
        _MEMORY_SECRETS.reset(token)


def _is_word(character):
    return character.isalnum() or character == "_"


class _AssignmentRedactor:
    def __init__(self):
        self.pending = ""
        self.previous = ""
        self.state = "scan"
        self.authorization = False
        self.quote = None
        self.escaped = False
        self.masked = False

    def feed(self, text, *, final=False):
        data = self.pending + text
        self.pending = ""
        folded = data.lower()
        position = 0
        output = []
        while position < len(data):
            character = data[position]
            remaining = len(data) - position
            if self.state == "scan":
                if not self.previous or self.previous in "_-" or not _is_word(self.previous):
                    partial = any(remaining < len(name) and name.startswith(folded[position:]) for name in _NAMES)
                    if partial and not final:
                        self.pending = data[position:]
                        break
                    matches = [name for name in _NAMES if folded.startswith(name, position)]
                    if matches:
                        name = max(matches, key=len)
                        output.append(data[position:position + len(name)])
                        position += len(name)
                        self.previous = data[position - 1]
                        self.authorization = name in {"auth", "authorization"}
                        self.state = "after_name"
                        continue
                output.append(character)
            elif self.state in {"after_name", "after_name_quote"}:
                if character.isspace():
                    output.append(character)
                elif character in "=:":
                    output.append(character)
                    self.state = "before_value"
                    self.quote = None
                    self.masked = False
                    self.escaped = False
                elif self.state == "after_name" and character in "\"'":
                    output.append(character)
                    self.state = "after_name_quote"
                else:
                    self.state = "scan"
                    continue
            elif self.state in {"before_value", "before_auth_token"}:
                if character.isspace():
                    output.append(character)
                elif self.state == "before_value" and character in "\"'":
                    self.quote = character
                    output.append(character)
                    self.state = "auth_scheme" if self.authorization else "value"
                else:
                    self.state = "auth_scheme" if self.authorization and self.state == "before_value" else "value"
                    continue
            elif self.state == "auth_scheme":
                partial = any(remaining <= len(scheme) and scheme.startswith(folded[position:]) for scheme in _SCHEMES)
                if partial and not final:
                    self.pending = data[position:]
                    break
                scheme = next((scheme for scheme in _SCHEMES if folded.startswith(scheme, position) and remaining > len(scheme) and data[position + len(scheme)].isspace()), None)
                if scheme is not None:
                    output.append(data[position:position + len(scheme)])
                    position += len(scheme)
                    self.previous = data[position - 1]
                    self.state = "before_auth_token"
                    continue
                self.state = "value"
                continue
            else:
                if self.quote is not None:
                    if not self.escaped and character == self.quote:
                        output.append(character)
                        self.state = "scan"
                        self.quote = None
                    else:
                        if not self.masked:
                            output.append(_REDACTED)
                            self.masked = True
                        self.escaped = character == "\\" and not self.escaped
                elif character.isspace() or character in ",;\"'}])":
                    self.state = "scan"
                    continue
                elif not self.masked:
                    output.append(_REDACTED)
                    self.masked = True
            self.previous = character
            position += 1
        return "".join(output)


class _ConfiguredSecretRedactor:
    def __init__(self):
        environment = {value for name in ("CODEATLAS_MODEL_API_KEY", "CODING_MODEL_API_KEY", "EMBEDDING_API_KEY", "CODEATLAS_POSTGRES_DSN", "CODEATLAS_REDIS_URL", "CODEATLAS_GATEWAY_TOKEN") if (value := os.environ.get(name))}
        self.secrets = tuple(sorted(environment | set(_MEMORY_SECRETS.get()), key=len, reverse=True))
        self.pending = ""

    def feed(self, text, *, final=False):
        if not self.secrets:
            return text
        data = self.pending + text
        self.pending = ""
        output = []
        position = 0
        while position < len(data):
            remaining = len(data) - position
            partial = any(remaining < len(secret) and secret.startswith(data[position:]) for secret in self.secrets)
            if partial and not final:
                self.pending = data[position:]
                break
            secret = next((secret for secret in self.secrets if data.startswith(secret, position)), None)
            if secret is not None:
                output.append(_REDACTED)
                position += len(secret)
            else:
                output.append(data[position])
                position += 1
        return "".join(output)


class StreamingRedactor:
    """Emit ordinary text promptly and discard recognized credential values."""

    def __init__(self):
        self._assignments = _AssignmentRedactor()
        self._configured = _ConfiguredSecretRedactor()
        self._finished = False

    def feed(self, text):
        if not isinstance(text, str):
            raise TypeError("Streaming text must be a string.")
        if self._finished:
            raise ValueError("The redaction stream has ended.")
        return self._configured.feed(self._assignments.feed(text))

    def finish(self):
        if self._finished:
            return ""
        self._finished = True
        return self._configured.feed(self._assignments.feed("", final=True), final=True)


def redact_text(text):
    if not isinstance(text, str):
        raise TypeError("Text to redact must be a string.")
    sanitizer = StreamingRedactor()
    return sanitizer.feed(text) + sanitizer.finish()


def redact_value(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            redact_text(key) if isinstance(key, str) else key: redact_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    return value


class _JSONBudgetExceeded(ValueError):
    pass


def _reject_json_constant(value):
    raise ValueError("Non-finite numbers are not valid JSON.")


def _sensitive_field(name):
    normalized = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
    return any(normalized == field or normalized.endswith("_" + field) for field in _SENSITIVE_FIELDS)


class _SerializedRedactor:
    def __init__(self):
        self.remaining_bytes = _JSON_BYTE_BUDGET
        self.remaining_nodes = _JSON_NODE_BUDGET

    def parse(self, text):
        if len(text) > self.remaining_bytes:
            raise _JSONBudgetExceeded()
        size = len(text.encode("utf-8", errors="surrogatepass"))
        if size > self.remaining_bytes:
            raise _JSONBudgetExceeded()
        self.remaining_bytes -= size
        return json.loads(text, parse_constant=_reject_json_constant)

    def sanitize(self, value, depth=0):
        self.remaining_nodes -= 1
        if depth > _JSON_DEPTH_LIMIT or self.remaining_nodes < 0:
            return _REDACTED
        if isinstance(value, dict):
            if len(value) > self.remaining_nodes:
                return _REDACTED
            return {
                redact_text(key): _REDACTED if _sensitive_field(key) else self.sanitize(item, depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, list):
            if len(value) > self.remaining_nodes:
                return _REDACTED
            return [self.sanitize(item, depth + 1) for item in value]
        if isinstance(value, str):
            candidate = value.lstrip()
            if candidate.startswith(("{", "[", '"')):
                try:
                    nested = self.parse(value)
                except (_JSONBudgetExceeded, RecursionError):
                    return json.dumps(_REDACTED)
                except ValueError:
                    return redact_text(value)
                return json.dumps(self.sanitize(nested, depth + 1), ensure_ascii=True, allow_nan=False)
            return redact_text(value)
        if isinstance(value, float) and not math.isfinite(value):
            return _REDACTED
        return value


def redact_serialized_text(text):
    """Redact nested JSON strings within fixed byte, node, and depth budgets."""
    if not isinstance(text, str):
        raise TypeError("Text to redact must be a string.")
    sanitizer = _SerializedRedactor()
    try:
        value = sanitizer.parse(text)
    except (_JSONBudgetExceeded, RecursionError):
        return json.dumps(_REDACTED)
    except ValueError:
        return redact_text(text)
    return json.dumps(sanitizer.sanitize(value), ensure_ascii=True, allow_nan=False)


__all__ = ["StreamingRedactor", "redact_text", "redact_value", "redact_serialized_text"]
