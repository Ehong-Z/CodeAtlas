"""Native Messages and Gemini transports with bounded, resumable tool state."""

import copy
from collections.abc import Callable
import json
import math
import os
import re
from urllib import request as urllib_request
from urllib.parse import quote, urlsplit
from uuid import uuid4

from app.core.config import environment_value
from app.models.messages import ProtocolError, checked_messages, checked_provider_state, decode_arguments, parse_response
from app.models.model import ModelConfigurationError, ModelError, ModelProtocolError, OpenAICompatibleModel


_RESPONSE_BYTES = 4 * 1024 * 1024
_SSE_LINE_BYTES = 64 * 1024
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z", re.ASCII)


def _invalid(code="invalid_model_response"):
    return ModelProtocolError(code)


def _object_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError()


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError()
    return result


def _loads(raw, code, *, object_only=True):
    try:
        text = raw if isinstance(raw, str) else raw.decode("utf-8")
        value = json.loads(text, object_pairs_hook=_object_pairs, parse_constant=_nonfinite, parse_float=_float)
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise _invalid(code) from None
    if object_only and not isinstance(value, dict):
        raise _invalid(code)
    return value


def _dump(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        raise ModelConfigurationError("Model request arguments are not valid JSON.") from None


def _state(protocol, data):
    try:
        return checked_provider_state({"protocol": protocol, "data": data})
    except ProtocolError:
        raise _invalid() from None


def _calls_match(calls, native):
    if len(calls) != len(native):
        raise ModelConfigurationError("Inconsistent tool state in model history.")
    for call, (name, arguments) in zip(calls, native):
        if call["function"]["name"] != name or decode_arguments(call["function"]["arguments"]) != arguments:
            raise ModelConfigurationError("Inconsistent tool state in model history.")


def _tool_functions(tools):
    if tools is None:
        return None
    if not isinstance(tools, list):
        raise ModelConfigurationError("Tool definitions must be an array.")
    functions = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) and tool.get("type") == "function" else tool
        if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"].strip() or not isinstance(function.get("parameters", {}), dict):
            raise ModelConfigurationError("Invalid tool definition.")
        functions.append(copy.deepcopy(function))
    return functions


def _normalized(content, calls, reason, usage, state):
    message = {"role": "assistant", "content": content or None, "provider_state": state}
    if calls:
        message["tool_calls"] = calls
    payload = {"choices": [{"message": message, "finish_reason": reason}], "usage": usage}
    try:
        parse_response(payload)
    except ProtocolError:
        raise _invalid() from None
    return payload


def _call(identifier, name, arguments):
    if not isinstance(identifier, str) or not _CALL_ID.fullmatch(identifier) or not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
        raise _invalid()
    serialized = _dump(arguments)
    if len(serialized) > 16000:
        raise _invalid()
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": serialized}}


class _NativeModel(OpenAICompatibleModel):
    _normalize: Callable[..., dict]
    """Reuse the redirect-denying transport and sanitize all provider errors."""

    def _key(self):
        return self._api_key if self._api_key is not None else environment_value(os.environ, self.api_key_env)

    def _native_request(self, url, payload, *, stream):
        headers, key = self._headers(stream=stream)
        try:
            request = urllib_request.Request(url, data=_dump(payload).encode("utf-8"), headers=headers, method="POST")
        except (ValueError, UnicodeError):
            raise ModelConfigurationError("Invalid model endpoint or credentials.") from None
        return request, key

    def _read_native_json(self, response):
        try:
            raw = response.read(_RESPONSE_BYTES + 1)
        except (TimeoutError, OSError) as error:
            raise ModelError("timeout" if isinstance(error, TimeoutError) else "network_error") from None
        if len(raw) > _RESPONSE_BYTES:
            raise ModelError("response_too_large")
        return _loads(raw, "invalid_json_response")

    def _sse(self, response):
        total = 0
        fields: list[str] = []
        event_name = None
        while True:
            try:
                line = response.readline(_SSE_LINE_BYTES + 1)
            except (TimeoutError, OSError) as error:
                raise ModelError("timeout" if isinstance(error, TimeoutError) else "stream_interrupted") from None
            if not line:
                if fields:
                    yield event_name, _loads("\n".join(fields), "invalid_stream_chunk")
                return
            total += len(line)
            if len(line) > _SSE_LINE_BYTES or total > _RESPONSE_BYTES:
                raise ModelError("response_too_large")
            try:
                text = (line if isinstance(line, str) else line.decode("utf-8")).rstrip("\r\n")
            except UnicodeError:
                raise _invalid("invalid_stream_chunk") from None
            if not text:
                if fields:
                    yield event_name, _loads("\n".join(fields), "invalid_stream_chunk")
                fields, event_name = [], None
            elif text.startswith("data:"):
                fields.append(text[5:].removeprefix(" "))
            elif text.startswith("event:"):
                event_name = text[6:].strip()

    def complete(self, messages, tools=None, *, max_tokens=None):
        request, key = self._request(messages, tools, max_tokens, stream=False)
        response = self._open(request, key)
        try:
            return self._normalize(self._read_native_json(response))
        finally:
            response.close()


class AnthropicMessagesModel(_NativeModel):
    protocol = "anthropic_messages"

    def __init__(self, endpoint, model_name, **options):
        super().__init__(endpoint, model_name, **options)
        self._thinking_options()

    def _headers(self, *, stream):
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json", "anthropic-version": "2023-06-01"}
        key = self._key()
        if key:
            headers["x-api-key"] = key
        return headers, key

    def _thinking_options(self):
        effort = self.reasoning_effort
        if effort is None:
            return {}
        if effort == "none":
            return {"thinking": {"type": "disabled"}}
        if effort not in {"low", "medium", "high", "xhigh", "max"}:
            raise ModelConfigurationError("Anthropic does not support this reasoning effort.")
        # Adaptive thinking starts with the Claude 4.6 generation. Keep legacy
        # models usable by omitting the option, and reject unsupported overrides.
        match = re.match(r"claude-(opus|sonnet)-(\d+)-(\d+)(?:-|$)", self.model_name)
        if match is None or (int(match[2]), int(match[3])) < (4, 6):
            raise ModelConfigurationError("This model does not support adaptive reasoning effort.")
        if effort == "xhigh" and (int(match[2]), int(match[3])) < (4, 7):
            raise ModelConfigurationError("This model does not support xhigh reasoning effort.")
        if effort == "max" and "opus" not in self.model_name:
            raise ModelConfigurationError("This model does not support max reasoning effort.")
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}

    @staticmethod
    def _blocks(value):
        if not isinstance(value, list) or len(value) > 256:
            raise _invalid()
        blocks = _state("anthropic_messages", {"content": value})["data"]["content"]
        for block in blocks:
            if not isinstance(block, dict):
                raise _invalid()
            kind = block.get("type")
            if kind == "text":
                valid = isinstance(block.get("text"), str)
            elif kind == "thinking":
                valid = isinstance(block.get("thinking"), str) and isinstance(block.get("signature"), str) and bool(block["signature"])
            elif kind == "redacted_thinking":
                valid = isinstance(block.get("data"), str) and bool(block["data"])
            elif kind == "tool_use":
                _call(block.get("id"), block.get("name"), block.get("input"))
                valid = True
            else:
                valid = False
            if not valid:
                raise _invalid()
        return blocks

    def _request(self, messages, tools, max_tokens, *, stream):
        history = checked_messages(messages)
        systems: list[str] = []
        converted: list[dict] = []
        for message in history:
            role = message["role"]
            if role == "system":
                systems.append(message["content"])
                continue
            if role == "tool":
                block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
                if converted and converted[-1]["role"] == "user" and converted[-1]["content"] and all(item.get("type") == "tool_result" for item in converted[-1]["content"]):
                    converted[-1]["content"].append(block)
                else:
                    converted.append({"role": "user", "content": [block]})
                continue
            content = [{"type": "text", "text": message["content"]}] if message.get("content") else []
            state = message.get("provider_state")
            calls = message.get("tool_calls", [])
            if role == "assistant" and state and state["protocol"] == self.protocol:
                data = state["data"]
                if not isinstance(data, dict) or set(data) != {"content"}:
                    raise ModelConfigurationError("Invalid Anthropic history state.")
                content = self._blocks(data["content"])
                native = [item for item in content if item["type"] == "tool_use"]
                _calls_match(calls, [(item["name"], item["input"]) for item in native])
                if [item["id"] for item in native] != [call["id"] for call in calls]:
                    raise ModelConfigurationError("Inconsistent Anthropic history tool IDs.")
            elif role == "assistant":
                content.extend({"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": decode_arguments(call["function"]["arguments"])} for call in calls)
            converted.append({"role": role, "content": content})
        if max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0):
            raise ModelConfigurationError("max_tokens must be a positive integer.")
        payload = {"model": self.model_name, "messages": converted, "max_tokens": max_tokens if max_tokens is not None else 4096, "stream": stream, **self._thinking_options()}
        if systems:
            payload["system"] = "\n\n".join(systems)
        functions = _tool_functions(tools)
        if functions:
            payload["tools"] = [{"name": function["name"], "description": function.get("description", ""), "input_schema": function.get("parameters", {"type": "object", "properties": {}})} for function in functions]
        return self._native_request(self.endpoint, payload, stream=stream)

    def _normalize(self, payload):
        if payload.get("type") == "error" or "error" in payload:
            raise ModelError("provider_error")
        if payload.get("role") != "assistant":
            raise _invalid()
        blocks = self._blocks(payload.get("content"))
        text = "".join(block["text"] for block in blocks if block["type"] == "text")
        calls = [_call(block["id"], block["name"], block["input"]) for block in blocks if block["type"] == "tool_use"]
        reason = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length", "refusal": "content_filter", "pause_turn": "aborted", "model_context_window_exceeded": "length"}.get(payload.get("stop_reason"))
        if reason is None:
            raise _invalid()
        return _normalized(text, calls, reason, payload.get("usage"), _state(self.protocol, {"content": blocks}))

    def stream(self, messages, tools=None, *, max_tokens=None):
        request, key = self._request(messages, tools, max_tokens, stream=True)
        response = self._open(request, key)
        message, active, buffers = None, set(), {}
        call_indices: dict[int, int] = {}
        stopped, reason_seen = False, False
        try:
            for event_name, event in self._sse(response):
                kind = event.get("type")
                if event_name and event_name != kind:
                    raise _invalid("invalid_stream_chunk")
                if kind == "error":
                    raise ModelError("provider_error")
                if kind == "ping":
                    continue
                if kind == "message_start":
                    if message is not None or not isinstance(event.get("message"), dict):
                        raise _invalid("invalid_stream_chunk")
                    message = copy.deepcopy(event["message"])
                    observer = getattr(self, "_usage_observer", None)
                    if callable(observer):
                        observer(message.get("usage"))
                    if message.get("role") != "assistant" or message.get("content") != []:
                        raise _invalid("invalid_stream_chunk")
                    continue
                if message is None or stopped:
                    raise _invalid("invalid_stream_chunk")
                if kind == "content_block_start":
                    index, block = event.get("index"), event.get("content_block")
                    if reason_seen or type(index) is not int or index != len(message["content"]) or index >= 256 or not isinstance(block, dict):
                        raise _invalid("invalid_stream_chunk")
                    block = copy.deepcopy(block)
                    message["content"].append(block)
                    active.add(index)
                    if block.get("type") == "tool_use":
                        _call(block.get("id"), block.get("name"), block.get("input"))
                        call_indices[index] = len(call_indices)
                        buffers[index] = ""
                        yield {"type": "tool_call_delta", "index": call_indices[index], "id": block["id"], "function": {"name": block["name"], "arguments": ""}}
                    elif block.get("type") == "text":
                        if not isinstance(block.get("text"), str):
                            raise _invalid("invalid_stream_chunk")
                        if block["text"]:
                            yield {"type": "delta", "text": block["text"]}
                    elif block.get("type") not in {"thinking", "redacted_thinking"}:
                        raise _invalid("invalid_stream_chunk")
                elif kind == "content_block_delta":
                    index, delta = event.get("index"), event.get("delta")
                    if type(index) is not int or index not in active or not isinstance(delta, dict):
                        raise _invalid("invalid_stream_chunk")
                    block, delta_kind = message["content"][index], delta.get("type")
                    if delta_kind == "text_delta" and block.get("type") == "text" and isinstance(delta.get("text"), str):
                        block["text"] += delta["text"]
                        if delta["text"]:
                            yield {"type": "delta", "text": delta["text"]}
                    elif delta_kind == "input_json_delta" and block.get("type") == "tool_use" and isinstance(delta.get("partial_json"), str):
                        buffers[index] += delta["partial_json"]
                        if len(buffers[index]) > 16000:
                            raise _invalid("invalid_stream_chunk")
                        yield {"type": "tool_call_delta", "index": call_indices[index], "function": {"arguments": delta["partial_json"]}}
                    elif delta_kind in {"thinking_delta", "signature_delta"} and block.get("type") == "thinking":
                        field = "thinking" if delta_kind == "thinking_delta" else "signature"
                        if not isinstance(delta.get(field), str) or not isinstance(block.get(field), str):
                            raise _invalid("invalid_stream_chunk")
                        block[field] += delta[field]
                    elif delta_kind == "citations_delta" and block.get("type") == "text" and isinstance(delta.get("citation"), dict):
                        block.setdefault("citations", []).append(copy.deepcopy(delta["citation"]))
                    else:
                        raise _invalid("invalid_stream_chunk")
                elif kind == "content_block_stop":
                    index = event.get("index")
                    if type(index) is not int or index not in active:
                        raise _invalid("invalid_stream_chunk")
                    active.remove(index)
                    if index in buffers:
                        try:
                            message["content"][index]["input"] = decode_arguments(buffers[index]) if buffers[index] else message["content"][index]["input"]
                        except ProtocolError:
                            raise _invalid("invalid_stream_chunk") from None
                        if not buffers[index]:
                            yield {"type": "tool_call_delta", "index": call_indices[index], "function": {"arguments": _dump(message["content"][index]["input"])}}
                    self._blocks([message["content"][index]])
                elif kind == "message_delta":
                    if active or reason_seen or not isinstance(event.get("delta"), dict):
                        raise _invalid("invalid_stream_chunk")
                    reason_seen = True
                    message["stop_reason"] = event["delta"].get("stop_reason")
                    if "usage" in event:
                        if not isinstance(event["usage"], dict):
                            raise _invalid("invalid_stream_chunk")
                        message["usage"] = {**message.get("usage", {}), **event["usage"]}
                        observer = getattr(self, "_usage_observer", None)
                        if callable(observer):
                            observer(message["usage"])
                elif kind == "message_stop":
                    if active or not reason_seen:
                        raise _invalid("invalid_stream_chunk")
                    stopped = True
                    normalized = parse_response(self._normalize(message))
                    yield {"type": "done", "finish_reason": normalized["finish_reason"], "usage": normalized["usage"], "provider_state": normalized["message"]["provider_state"]}
                    return
                else:
                    raise _invalid("invalid_stream_chunk")
            raise ModelError("stream_interrupted")
        finally:
            response.close()


class GeminiModel(_NativeModel):
    protocol = "gemini"

    def __init__(self, endpoint, model_name, **options):
        super().__init__(endpoint, model_name, **options)
        parsed = urlsplit(self.endpoint)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ModelConfigurationError("The Gemini endpoint must be an API root URL without query parameters.")
        self.endpoint = self.endpoint.rstrip("/")
        self._thinking_options()

    def _headers(self, *, stream):
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        key = self._key()
        if key:
            headers["x-goog-api-key"] = key
        return headers, key

    def _thinking_options(self):
        effort = self.reasoning_effort
        if effort is None:
            return {}
        name = self.model_name
        if re.match(r"gemini-2\.5-(?:pro|flash)(?:-|$)", name):
            pro = name.startswith("gemini-2.5-pro")
            if effort == "none":
                if pro:
                    raise ModelConfigurationError("Gemini 2.5 Pro does not support disabling thinking.")
                value = 0
            elif effort in {"low", "medium", "high"}:
                value = {"low": 1024, "medium": 8192, "high": 32768 if pro else 24576}[effort]
            else:
                raise ModelConfigurationError("Gemini 2.5 does not support this reasoning effort.")
            return {"thinkingBudget": value}
        supported = ("gemini-4-argon", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.1-pro", "gemini-3.1-flash-lite", "gemini-3-flash", "gemini-3-pro")
        if not any(name == prefix or name.startswith(prefix + "-") for prefix in supported):
            raise ModelConfigurationError("Explicit reasoning effort is not yet supported for this model; select default.")
        allowed = {"low", "medium", "high"}
        if any(name.startswith(prefix) for prefix in ("gemini-3-flash", "gemini-3.1-flash-lite", "gemini-3.5-", "gemini-3.6-")):
            allowed.add("minimal")
        if name.startswith("gemini-3-pro"):
            allowed = {"low", "high"}
        if name.startswith("gemini-3.1-flash-lite-image"):
            allowed = {"minimal", "high"}
        if effort not in allowed:
            raise ModelConfigurationError("This Gemini model does not support this reasoning effort.")
        return {"thinkingLevel": effort}

    @staticmethod
    def _parts(value):
        if not isinstance(value, list) or len(value) > 256:
            raise _invalid()
        parts = _state("gemini", {"parts": value})["data"]["parts"]
        for part in parts:
            if not isinstance(part, dict) or ("thought" in part and type(part["thought"]) is not bool) or ("thoughtSignature" in part and not isinstance(part["thoughtSignature"], str)):
                raise _invalid()
            if "functionCall" in part:
                function = part["functionCall"]
                if "text" in part or part.get("thought") or not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"].strip() or not isinstance(function.get("args", {}), dict) or ("id" in function and (not isinstance(function["id"], str) or not _CALL_ID.fullmatch(function["id"]))):
                    raise _invalid()
            elif "text" in part:
                if not isinstance(part["text"], str):
                    raise _invalid()
            elif not part.get("thoughtSignature"):
                raise _invalid()
        return parts

    def _request(self, messages, tools, max_tokens, *, stream):
        history = checked_messages(messages)
        systems: list[dict[str, str]] = []
        contents: list[dict] = []
        bindings: dict[str, tuple[str, str | None]] = {}
        for message in history:
            role = message["role"]
            if role == "system":
                systems.append({"text": message["content"]})
                continue
            if role == "tool":
                name, native_id = bindings[message["tool_call_id"]]
                try:
                    value = _loads(message["content"], "invalid_json_response", object_only=False)
                except ModelError:
                    value = message["content"]
                if not isinstance(value, dict):
                    value = {"result": value}
                result = {"name": name, "response": value}
                if native_id is not None:
                    result["id"] = native_id
                part = {"functionResponse": result}
                if contents and contents[-1]["role"] == "user" and all("functionResponse" in item for item in contents[-1]["parts"]):
                    contents[-1]["parts"].append(part)
                else:
                    contents.append({"role": "user", "parts": [part]})
                continue
            parts = [{"text": message["content"]}] if message.get("content") else []
            calls = message.get("tool_calls", [])
            state = message.get("provider_state")
            if role == "assistant" and state and state["protocol"] == self.protocol:
                data = state["data"]
                if not isinstance(data, dict) or set(data) != {"parts"}:
                    raise ModelConfigurationError("Invalid Gemini history state.")
                parts = self._parts(data["parts"])
                native = [item["functionCall"] for item in parts if "functionCall" in item]
                _calls_match(calls, [(item["name"], item.get("args", {})) for item in native])
                bindings.update({call["id"]: (function["name"], function.get("id")) for call, function in zip(calls, native)})
            elif role == "assistant":
                for call in calls:
                    function = {"name": call["function"]["name"], "args": decode_arguments(call["function"]["arguments"])}
                    parts.append({"functionCall": function})
                    bindings[call["id"]] = (function["name"], None)
            contents.append({"role": "model" if role == "assistant" else "user", "parts": parts})
        payload: dict[str, object] = {"contents": contents}
        if systems:
            payload["systemInstruction"] = {"parts": systems}
        functions = _tool_functions(tools)
        if functions:
            payload["tools"] = [{"functionDeclarations": [{"name": function["name"], "description": function.get("description", ""), "parametersJsonSchema": function.get("parameters", {"type": "object", "properties": {}})} for function in functions]}]
        generation = {}
        thinking = self._thinking_options()
        if thinking:
            generation["thinkingConfig"] = thinking
        if max_tokens is not None:
            if type(max_tokens) is not int or max_tokens <= 0:
                raise ModelConfigurationError("max_tokens must be a positive integer.")
            generation["maxOutputTokens"] = max_tokens
        if generation:
            payload["generationConfig"] = generation
        operation = "streamGenerateContent?alt=sse" if stream else "generateContent"
        url = f"{self.endpoint}/models/{quote(self.model_name, safe='')}:{operation}"
        return self._native_request(url, payload, stream=stream)

    def _candidate(self, payload, *, partial=False):
        if "error" in payload:
            if not isinstance(payload["error"], dict):
                raise _invalid()
            raise ModelError("configuration_error" if payload["error"].get("status") == "INVALID_ARGUMENT" else "provider_error")
        if "promptFeedback" in payload and not isinstance(payload["promptFeedback"], dict):
            raise _invalid()
        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or len(candidates) != 1 or not isinstance(candidates[0], dict):
            if payload.get("promptFeedback", {}).get("blockReason"):
                raise ModelError("provider_error")
            raise _invalid()
        candidate = candidates[0]
        if candidate.get("index", 0) != 0:
            raise _invalid()
        content = candidate.get("content", {})
        if not isinstance(content, dict) or content.get("role", "model") != "model":
            raise _invalid()
        parts = self._parts(content.get("parts", []))
        if not partial and not candidate.get("finishReason"):
            raise _invalid()
        return candidate, parts

    def _normalize(self, payload, *, call_ids=None):
        candidate, parts = self._candidate(payload)
        text = "".join(part["text"] for part in parts if "text" in part and not part.get("thought"))
        calls: list[dict] = []
        for part in parts:
            if "functionCall" in part:
                function = part["functionCall"]
                identifier = call_ids[len(calls)] if call_ids is not None else function.get("id", "gemini_" + uuid4().hex)
                calls.append(_call(identifier, function["name"], function.get("args", {})))
        reason = {"STOP": "tool_calls" if calls else "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter", "BLOCKLIST": "content_filter", "PROHIBITED_CONTENT": "content_filter", "SPII": "content_filter", "IMAGE_SAFETY": "content_filter", "MALFORMED_FUNCTION_CALL": "aborted", "UNEXPECTED_TOOL_CALL": "aborted", "OTHER": "aborted"}.get(candidate.get("finishReason"))
        if reason is None:
            raise _invalid()
        return _normalized(text, calls, reason, payload.get("usageMetadata"), _state(self.protocol, {"parts": parts}))

    def stream(self, messages, tools=None, *, max_tokens=None):
        request, key = self._request(messages, tools, max_tokens, stream=True)
        response = self._open(request, key)
        parts = []
        call_ids: list[str] = []
        reason, usage = None, None
        try:
            for event_name, chunk in self._sse(response):
                if chunk.get("candidates") == [] and isinstance(chunk.get("usageMetadata"), dict) and not (set(chunk) - {"candidates", "usageMetadata", "modelVersion", "responseId"}):
                    usage = chunk["usageMetadata"]
                    observer = getattr(self, "_usage_observer", None)
                    if callable(observer):
                        observer(usage)
                    continue
                if reason is not None:
                    raise _invalid("invalid_stream_chunk")
                candidate, incoming = self._candidate(chunk, partial=True)
                parts.extend(incoming)
                if len(parts) > 256:
                    raise ModelError("response_too_large")
                for part in incoming:
                    if "functionCall" in part:
                        function = part["functionCall"]
                        identifier = function.get("id", "gemini_" + uuid4().hex)
                        call = _call(identifier, function["name"], function.get("args", {}))
                        index = len(call_ids)
                        call_ids.append(identifier)
                        yield {"type": "tool_call_delta", "index": index, "id": identifier, "function": call["function"]}
                    elif part.get("text") and not part.get("thought"):
                        yield {"type": "delta", "text": part["text"]}
                if chunk.get("usageMetadata") is not None:
                    usage = chunk["usageMetadata"]
                    observer = getattr(self, "_usage_observer", None)
                    if callable(observer):
                        observer(usage)
                if candidate.get("finishReason") is not None:
                    reason = candidate["finishReason"]
            if reason is None:
                raise ModelError("stream_interrupted")
            final = {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": reason}], "usageMetadata": usage}
            normalized = parse_response(self._normalize(final, call_ids=call_ids))
            yield {"type": "done", "finish_reason": normalized["finish_reason"], "usage": normalized["usage"], "provider_state": normalized["message"]["provider_state"]}
        finally:
            response.close()


__all__ = ["AnthropicMessagesModel", "GeminiModel"]
