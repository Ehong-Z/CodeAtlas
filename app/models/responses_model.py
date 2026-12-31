"""Stateless OpenAI Responses transport using the shared safe HTTP boundary."""

import copy
import json
from typing import cast
from urllib import request as urllib_request

from app.models.messages import ProtocolError, checked_messages, checked_provider_state, parse_response
from app.models.model import ModelConfigurationError, ModelError, ModelProtocolError, OpenAICompatibleModel


_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_EVENT_BYTES = 512 * 1024


def _invalid():
    raise ModelProtocolError("invalid_model_response")


def _json(text, code):
    def invalid_constant(value):
        raise ValueError()
    try:
        return json.loads(text, parse_constant=invalid_constant)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ModelError(code) from None


def _output_message(output):
    if not isinstance(output, list):
        _invalid()
    text, calls = [], []
    for item in output:
        if not isinstance(item, dict):
            _invalid()
        kind = item.get("type")
        if kind == "message":
            if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
                _invalid()
            for part in item["content"]:
                if not isinstance(part, dict):
                    _invalid()
                field = "text" if part.get("type") == "output_text" else "refusal" if part.get("type") == "refusal" else None
                if field is None or not isinstance(part.get(field), str):
                    _invalid()
                text.append(part[field])
        elif kind == "function_call":
            calls.append({"id": item.get("call_id"), "type": "function", "function": {"name": item.get("name"), "arguments": item.get("arguments")}})
        elif kind == "reasoning":
            if "encrypted_content" in item and item["encrypted_content"] is not None and not isinstance(item["encrypted_content"], str):
                _invalid()
            if "summary" in item and not isinstance(item["summary"], list):
                _invalid()
        else:
            _invalid()
    message: dict[str, object] = {"role": "assistant", "content": "".join(text) or None}
    if calls:
        message["tool_calls"] = calls
    return message


def _normalize(payload):
    if not isinstance(payload, dict):
        _invalid()
    status = payload.get("status")
    if status in {"failed", "cancelled"} or payload.get("error"):
        raise ModelError("provider_error")
    if status not in {"completed", "incomplete"}:
        _invalid()
    output = payload.get("output")
    message = _output_message(output)
    calls = message.get("tool_calls")
    if calls and status != "completed":
        _invalid()
    reason = "tool_calls" if calls else "stop"
    if status == "incomplete":
        details = payload.get("incomplete_details")
        if not isinstance(details, dict) or details.get("reason") not in {"max_output_tokens", "content_filter"}:
            _invalid()
        reason = "length" if details["reason"] == "max_output_tokens" else "content_filter"
    try:
        message["provider_state"] = checked_provider_state({"protocol": "openai_responses", "data": {"output": output}})
    except ProtocolError:
        raise ModelProtocolError("invalid_model_response") from None
    usage = payload.get("usage")
    if usage is not None:
        if not isinstance(usage, dict) or any(type(usage.get(key)) is not int or usage[key] < 0 for key in ("input_tokens", "output_tokens", "total_tokens")):
            _invalid()
        usage = {"prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"], "total_tokens": usage["total_tokens"], "prompt_tokens_details": usage.get("input_tokens_details", {})}
    normalized = {"choices": [{"message": message, "finish_reason": reason}], "usage": usage}
    try:
        parse_response(normalized)
    except ProtocolError:
        raise ModelProtocolError("invalid_model_response") from None
    return normalized


class OpenAIResponsesModel(OpenAICompatibleModel):
    """Normalize Responses text/function calls while retaining opaque output items."""

    def _request(self, messages, tools, max_tokens, *, stream):
        checked = checked_messages(messages)
        items = []
        for message in checked:
            role = message["role"]
            state = message.get("provider_state")
            if role == "assistant" and state is not None and state["protocol"] == "openai_responses":
                data = state["data"]
                if not isinstance(data, dict) or set(data) != {"output"}:
                    raise ProtocolError("Invalid Responses history state.")
                replay = _output_message(data["output"])
                if replay.get("tool_calls", []) != message.get("tool_calls", []):
                    raise ProtocolError("Inconsistent Responses history tool state.")
                items.extend(copy.deepcopy(data["output"]))
                continue
            if role == "tool":
                items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": message["content"]})
                continue
            if message.get("content"):
                part = {"type": "output_text", "text": message["content"], "annotations": []} if role == "assistant" else {"type": "input_text", "text": message["content"]}
                items.append({"type": "message", "role": role, "content": [part]})
            for call in message.get("tool_calls", []):
                items.append({"type": "function_call", "call_id": call["id"], "name": call["function"]["name"], "arguments": call["function"]["arguments"]})
        payload = {"model": self.model_name, "input": items, "store": False, "stream": stream, "include": ["reasoning.encrypted_content"]}
        if self.reasoning_effort is not None:
            payload["reasoning"] = {"effort": self.reasoning_effort}
        if tools is not None:
            if not isinstance(tools, list):
                raise ModelConfigurationError("Tool definitions must be an array.")
            normalized = []
            for tool in tools:
                if not isinstance(tool, dict) or tool.get("type", "function") != "function":
                    raise ModelConfigurationError("Only function tools are supported.")
                function = tool.get("function", tool)
                if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"].strip() or not isinstance(function.get("parameters"), dict):
                    raise ModelConfigurationError("Invalid function tool definition.")
                normalized.append({"type": "function", **{name: copy.deepcopy(function[name]) for name in ("name", "description", "parameters", "strict") if name in function}})
            payload["tools"] = normalized
        if max_tokens is not None:
            if type(max_tokens) is not int or max_tokens <= 0:
                raise ModelConfigurationError("max_tokens must be a positive integer.")
            payload["max_output_tokens"] = max_tokens
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ModelConfigurationError("Model request arguments are not valid JSON.") from None
        headers, api_key = self._headers(stream=stream)
        return urllib_request.Request(self.endpoint, data=body, headers=headers, method="POST"), api_key

    def complete(self, messages, tools=None, *, max_tokens=None):
        request, api_key = self._request(messages, tools, max_tokens, stream=False)
        response = self._open(request, api_key)
        try:
            try:
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
            except (TimeoutError, OSError) as error:
                raise ModelError("timeout" if isinstance(error, TimeoutError) else "network_error") from None
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise ModelError("response_too_large")
            return _normalize(_json(raw, "invalid_json_response"))
        finally:
            response.close()

    @staticmethod
    def _events(response):
        data: list[str] = []
        event_bytes, total = 0, 0
        while True:
            try:
                line = response.readline(_MAX_EVENT_BYTES + 1)
            except (TimeoutError, OSError) as error:
                raise ModelError("timeout" if isinstance(error, TimeoutError) else "stream_interrupted") from None
            if not line:
                if data:
                    yield _json("\n".join(data), "invalid_stream_chunk")
                return
            total += len(line)
            if len(line) > _MAX_EVENT_BYTES or total > _MAX_RESPONSE_BYTES:
                raise ModelError("response_too_large")
            try:
                text = line if isinstance(line, str) else line.decode("utf-8")
            except UnicodeError:
                raise ModelError("invalid_stream_chunk") from None
            text = text.rstrip("\r\n")
            if not text:
                if data:
                    yield _json("\n".join(data), "invalid_stream_chunk")
                    data, event_bytes = [], 0
            elif text.startswith("data:"):
                fragment = text[5:].lstrip(" ")
                event_bytes += len(line)
                if event_bytes > _MAX_EVENT_BYTES:
                    raise ModelError("response_too_large")
                data.append(fragment)

    def stream(self, messages, tools=None, *, max_tokens=None):
        request, api_key = self._request(messages, tools, max_tokens, stream=True)
        response = self._open(request, api_key)
        text = ""
        calls: dict[int, dict] = {}

        def reconcile_call(item, output_index):
            if type(output_index) is not int or output_index < 0:
                raise ModelError("invalid_stream_chunk")
            normalized = _output_message([item]).get("tool_calls")
            if not normalized:
                raise ModelError("invalid_stream_chunk")
            call = normalized[0]
            arguments = call["function"]["arguments"]
            if not isinstance(arguments, str) or len(arguments) > 16000:
                raise ModelError("invalid_stream_chunk")
            if output_index not in calls:
                calls[output_index] = {"index": len(calls), "item_id": item.get("id"), "call": copy.deepcopy(call)}
                yield {**call, "type": "tool_call_delta", "index": calls[output_index]["index"]}
                return
            previous = calls[output_index]
            old = previous["call"]
            if old["id"] != call["id"] or old["function"]["name"] != call["function"]["name"] or not arguments.startswith(old["function"]["arguments"]):
                raise ModelError("invalid_stream_chunk")
            suffix = arguments[len(old["function"]["arguments"]):]
            if suffix:
                old["function"]["arguments"] = arguments
                yield {"type": "tool_call_delta", "index": previous["index"], "function": {"arguments": suffix}}

        try:
            for event in self._events(response):
                if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                    raise ModelError("invalid_stream_chunk")
                kind = event["type"]
                if kind in {"error", "response.failed", "response.cancelled"}:
                    raise ModelError("provider_error")
                if kind in {"response.output_text.delta", "response.refusal.delta"}:
                    delta = event.get("delta")
                    if not isinstance(delta, str):
                        raise ModelError("invalid_stream_chunk")
                    text += delta
                    if delta:
                        yield {"type": "delta", "text": delta}
                elif kind in {"response.output_item.added", "response.output_item.done"}:
                    item = event.get("item")
                    if not isinstance(item, dict):
                        raise ModelError("invalid_stream_chunk")
                    if item.get("type") == "function_call":
                        yield from reconcile_call(item, event.get("output_index"))
                elif kind == "response.function_call_arguments.delta":
                    index, delta = event.get("output_index"), event.get("delta")
                    if type(index) is not int or index not in calls or not isinstance(delta, str) or event.get("item_id") != calls[index]["item_id"]:
                        raise ModelError("invalid_stream_chunk")
                    call = calls[index]
                    call["call"]["function"]["arguments"] += delta
                    if len(call["call"]["function"]["arguments"]) > 16000:
                        raise ModelError("invalid_stream_chunk")
                    yield {"type": "tool_call_delta", "index": call["index"], "function": {"arguments": delta}}
                elif kind in {"response.completed", "response.incomplete"}:
                    payload = event.get("response")
                    observer = getattr(self, "_usage_observer", None)
                    if callable(observer) and isinstance(payload, dict):
                        observer(payload.get("usage"))
                    normalized = _normalize(payload)
                    payload = cast(dict, payload)
                    message = normalized["choices"][0]["message"]
                    final_text = message.get("content") or ""
                    if not final_text.startswith(text):
                        raise ModelError("invalid_stream_chunk")
                    if len(final_text) > len(text):
                        yield {"type": "delta", "text": final_text[len(text):]}
                    final_calls = message.get("tool_calls", [])
                    if any(entry["call"]["id"] not in {call["id"] for call in final_calls} for entry in calls.values()):
                        raise ModelError("invalid_stream_chunk")
                    for index, item in enumerate(payload["output"]):
                        if item.get("type") == "function_call":
                            existing = next((key for key, entry in calls.items() if entry["call"]["id"] == item.get("call_id")), index)
                            yield from reconcile_call(item, existing)
                    yield {"type": "done", "finish_reason": normalized["choices"][0]["finish_reason"], "usage": normalized["usage"], "provider_state": message["provider_state"]}
                    return
            raise ModelError("stream_interrupted")
        finally:
            response.close()


__all__ = ["OpenAIResponsesModel"]
