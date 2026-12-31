import copy
import json
import math
import os
import re
import socket
import ssl
from typing import Protocol, runtime_checkable
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import urlsplit

from app.models.messages import FINISH_REASONS, ProtocolError, checked_messages, parse_response
from app.models.redaction import redact_text
from app.core.config import MODEL_REASONING_EFFORTS, environment_value


_MODEL_ERROR_CODES = frozenset({"model_error", "configuration_error", "protocol_error", "authentication_error", "rate_limited", "timeout", "provider_error", "network_error", "response_too_large", "invalid_json_response", "invalid_model_response", "invalid_stream_chunk", "stream_interrupted"})
_MAX_STREAM_LINE_BYTES = 64 * 1024


class ModelError(RuntimeError):
    """A model request failed before a valid assistant response was produced."""

    default_code = "model_error"

    def __init__(self, message="", *, code=None, diagnostic=None):
        inferred = str(message).split(":", 1)[0]
        selected = code if code is not None else inferred
        self.code = selected if selected in _MODEL_ERROR_CODES else self.default_code
        self.diagnostic = None
        if (isinstance(diagnostic, dict) and set(diagnostic) == {"phase", "category"}
                and isinstance(diagnostic["phase"], str) and isinstance(diagnostic["category"], str)
                and diagnostic["phase"] in {"open", "response_read", "stream_read"}
                and diagnostic["category"] in {"dns", "tls_certificate", "tls", "timeout",
                    "connection_reset", "connection_refused", "connection", "os_error", "unknown"}):
            self.diagnostic = dict(diagnostic)
        super().__init__(message)


def _transport_diagnostic(error, phase):
    reason = getattr(error, "reason", error)
    category = "unknown"
    for kind, label in ((socket.gaierror, "dns"), (ssl.SSLCertVerificationError, "tls_certificate"),
                        (ssl.SSLError, "tls"), (TimeoutError, "timeout"),
                        (ConnectionResetError, "connection_reset"), (ConnectionRefusedError, "connection_refused"),
                        (ConnectionError, "connection"), (OSError, "os_error")):
        if isinstance(reason, kind):
            category = label
            break
    return {"phase": phase, "category": category}


class ModelConfigurationError(ModelError):
    default_code = "configuration_error"


class ModelProtocolError(ModelError, ProtocolError):
    default_code = "protocol_error"


@runtime_checkable
class ModelAdapter(Protocol):
    def complete(self, messages, tools=None, *, max_tokens=None):
        """Return an OpenAI-compatible chat completion payload."""

    def stream(self, messages, tools=None, *, max_tokens=None):
        """Yield normalized streaming events without exposing credentials."""


def _redact(text, secret=None):
    value = str(text)
    secrets = {item for item in (
        secret,
        os.environ.get("CODEATLAS_MODEL_API_KEY"),
        os.environ.get("CODING_MODEL_API_KEY"),
    ) if isinstance(item, str) and item}
    for candidate in sorted(secrets, key=len, reverse=True):
        value = value.replace(candidate, "<redacted>")
    value = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;]+", r"\1<redacted>", value)
    value = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+", r"\1=<redacted>", value)
    return value


class _RejectModelRedirects(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Credentials and conversation data belong only to the configured URL.
        raise urllib_error.HTTPError(req.full_url, code, "Model endpoint redirects are disabled.", headers, fp)


class OpenAICompatibleModel:
    """Small stdlib-only adapter for OpenAI-compatible chat endpoints."""

    def __init__(self, endpoint, model_name, *, timeout_seconds=60.0, api_key_env="CODEATLAS_MODEL_API_KEY", reasoning_effort=None, api_key: str | None = None, opener=None):
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ModelConfigurationError("The model endpoint must not be empty.")
        if not isinstance(model_name, str) or not model_name.strip():
            raise ModelConfigurationError("The model name must not be empty.")
        if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ModelConfigurationError("The model timeout must be positive.")
        if not isinstance(api_key_env, str) or not api_key_env.strip():
            raise ModelConfigurationError("Invalid API key environment variable name.")
        if reasoning_effort is not None and (not isinstance(reasoning_effort, str) or reasoning_effort not in MODEL_REASONING_EFFORTS):
            raise ModelConfigurationError("Invalid model reasoning_effort configuration.")
        if api_key is not None and (not isinstance(api_key, str) or not api_key.isascii() or any(ord(character) < 32 or ord(character) == 127 for character in api_key)):
            raise ModelConfigurationError("Invalid API key configuration.")
        self.endpoint = endpoint.strip()
        self.model_name = model_name.strip()
        self.timeout_seconds = float(timeout_seconds)
        self.api_key_env = api_key_env.strip()
        self.reasoning_effort = reasoning_effort
        self._api_key = api_key
        self._opener = opener if opener is not None else urllib_request.build_opener(_RejectModelRedirects()).open

    def request_metadata(self):
        """Return an inspector summary without request bodies or credentials."""
        try:
            address = urlsplit(self.endpoint)
            hostname = address.hostname or ""
            if ":" in hostname:
                hostname = f"[{hostname}]"
            port = f":{address.port}" if address.port is not None else ""
            origin = f"{address.scheme}://{hostname}{port}" if address.scheme in {"http", "https"} and hostname else "unknown"
        except ValueError:
            origin = "unknown"
        return {"model": redact_text(self.model_name)[:128], "origin": redact_text(origin)[:512]}

    def _headers(self, *, stream):
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        api_key = self._api_key if self._api_key is not None else environment_value(os.environ, self.api_key_env)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return headers, api_key

    def _request(self, messages, tools, max_tokens, *, stream):
        try:
            checked = checked_messages(messages)
        except ProtocolError:
            raise
        if tools is not None and not isinstance(tools, list):
            raise ModelConfigurationError("Tool definitions must be an array.")
        # Other protocols retain opaque reasoning state locally; it is not a
        # Chat Completions message field.
        wire_messages = [{key: value for key, value in item.items() if key != "provider_state"} for item in checked]
        payload = {"model": self.model_name, "messages": wire_messages, "stream": stream}
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        if tools is not None:
            normalized_tools = []
            for tool in tools:
                if not isinstance(tool, dict):
                    raise ModelConfigurationError("Tool definitions must be objects.")
                if "type" in tool:
                    normalized_tools.append(copy.deepcopy(tool))
                else:
                    normalized_tools.append({"type": "function", "function": copy.deepcopy(tool)})
            payload["tools"] = normalized_tools
        if max_tokens is not None:
            if type(max_tokens) is not int or max_tokens <= 0:
                raise ModelConfigurationError("max_tokens must be a positive integer.")
            payload["max_tokens"] = max_tokens
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ModelConfigurationError("Model request arguments are not valid JSON.") from exc
        headers, api_key = self._headers(stream=stream)
        request = urllib_request.Request(self.endpoint, data=body, headers=headers, method="POST")
        return request, api_key

    def _open(self, request, api_key):
        try:
            return self._opener(request, timeout=self.timeout_seconds)
        except urllib_error.HTTPError as exc:
            status = getattr(exc, "code", None)
            if status in {401, 403}:
                code = "authentication_error"
            elif status == 429:
                code = "rate_limited"
            elif status in {408, 504}:
                code = "timeout"
            else:
                code = "provider_error"
            close = getattr(exc, "close", None)
            if close is not None:
                close()
            raise ModelError(code) from None
        except (TimeoutError, urllib_error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            code = "timeout" if isinstance(reason, TimeoutError) else "network_error"
            raise ModelError(code, diagnostic=_transport_diagnostic(exc, "open")) from None

    @staticmethod
    def _read_json(response, api_key):
        try:
            raw = response.read(4 * 1024 * 1024 + 1)
        except (TimeoutError, OSError) as exc:
            raise ModelError("timeout" if isinstance(exc, TimeoutError) else "network_error",
                             diagnostic=_transport_diagnostic(exc, "response_read")) from None
        if len(raw) > 4 * 1024 * 1024:
            raise ModelError("response_too_large")
        try:
            text = raw if isinstance(raw, str) else raw.decode("utf-8")
            payload = json.loads(text)
        except (UnicodeError, ValueError):
            raise ModelError("invalid_json_response") from None
        if not isinstance(payload, dict):
            raise ModelError("invalid_json_response")
        try:
            parse_response(payload)
        except ProtocolError as exc:
            raise ModelProtocolError("invalid_model_response") from exc
        return payload

    def complete(self, messages, tools=None, *, max_tokens=None):
        request, api_key = self._request(messages, tools, max_tokens, stream=False)
        response = self._open(request, api_key)
        try:
            return self._read_json(response, api_key)
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                close()

    def stream(self, messages, tools=None, *, max_tokens=None):
        request, api_key = self._request(messages, tools, max_tokens, stream=True)
        response = self._open(request, api_key)
        finish_reason = None
        usage = None
        try:
            while True:
                try:
                    line = response.readline(_MAX_STREAM_LINE_BYTES + 1)
                except (TimeoutError, OSError) as exc:
                    raise ModelError("timeout" if isinstance(exc, TimeoutError) else "stream_interrupted",
                                     diagnostic=_transport_diagnostic(exc, "stream_read")) from None
                if not line:
                    break
                if len(line) > _MAX_STREAM_LINE_BYTES:
                    raise ModelError("response_too_large")
                text = line if isinstance(line, str) else line.decode("utf-8", errors="replace")
                text = text.strip()
                if not text or text.startswith(":"):
                    continue
                if not text.startswith("data:"):
                    continue
                data = text[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except (TypeError, ValueError):
                    raise ModelError("invalid_stream_chunk") from None
                if not isinstance(chunk, dict):
                    raise ModelError("invalid_stream_chunk")
                choices = chunk.get("choices")
                if not isinstance(choices, list):
                    raise ModelError("invalid_stream_chunk")
                if "usage" in chunk:
                    usage = copy.deepcopy(chunk["usage"])
                    observer = getattr(self, "_usage_observer", None)
                    if callable(observer):
                        observer(usage)
                if not choices:
                    continue
                if len(choices) != 1 or not isinstance(choices[0], dict):
                    raise ModelError("invalid_stream_chunk")
                if finish_reason is not None:
                    raise ModelError("invalid_stream_chunk")
                choice = choices[0]
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    raise ModelError("invalid_stream_chunk")
                content = delta.get("content")
                if content is not None and not isinstance(content, str):
                    raise ModelError("invalid_stream_chunk")
                if content:
                    yield {"type": "delta", "text": content}
                calls = delta.get("tool_calls") or []
                if not isinstance(calls, list):
                    raise ModelError("invalid_stream_chunk")
                for call in calls:
                    if not isinstance(call, dict):
                        raise ModelError("invalid_stream_chunk")
                    yield {**copy.deepcopy(call), "type": "tool_call_delta"}
                reason = choice.get("finish_reason")
                if reason is not None and (not isinstance(reason, str) or reason not in FINISH_REASONS):
                    raise ModelError("invalid_stream_chunk")
                if reason is not None:
                    finish_reason = reason
            if finish_reason is None:
                raise ModelError("stream_interrupted")
            yield {"type": "done", "finish_reason": finish_reason, "usage": usage}
        finally:
            close = getattr(response, "close", None)
            if close is not None:
                close()
