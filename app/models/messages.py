import copy
import json
import math
import re


class ProtocolError(ValueError):
    pass


FINISH_REASONS = frozenset({"stop", "length", "tool_calls", "content_filter", "insufficient_system_resource", "aborted"})
PROVIDER_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic_messages", "gemini"})
MAX_PROVIDER_STATE_BYTES = 256 * 1024


def checked_provider_state(value):
    """Copy bounded provider-only JSON without interpreting opaque signed data."""
    if type(value) is not dict or set(value) != {"protocol", "data"} or type(value["protocol"]) is not str or value["protocol"] not in PROVIDER_PROTOCOLS:
        raise ProtocolError("Invalid provider state format.")
    remaining = 65536

    def check(item, depth=0):
        nonlocal remaining
        remaining -= 1
        if depth > 16 or remaining < 0:
            raise ProtocolError("Provider state exceeds the budget.")
        kind = type(item)
        if item is None or kind in (str, bool, int):
            return
        if kind is float and math.isfinite(item):
            return
        if kind is list:
            for child in item:
                check(child, depth + 1)
            return
        if kind is dict and all(type(key) is str for key in item):
            for child in item.values():
                check(child, depth + 1)
            return
        raise ProtocolError("Provider state must be valid JSON.")

    check(value)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ProtocolError("Provider state must be valid JSON.") from None
    if len(encoded) > MAX_PROVIDER_STATE_BYTES:
        raise ProtocolError("Provider state exceeds the budget.")
    return json.loads(encoded)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ProtocolError("JSON arguments contain duplicate fields.")
        result[key] = value
    return result


def _constant(value):
    raise ProtocolError("JSON does not allow non-finite numbers.")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolError("JSON does not allow non-finite numbers.")
    return number


def decode_arguments(text):
    if not isinstance(text, str) or len(text) > 16000:
        raise ProtocolError("Tool arguments must be a JSON string within the length limit.")
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_finite_float)
    except (TypeError, ValueError, RecursionError) as error:
        if isinstance(error, ProtocolError):
            raise
        raise ProtocolError("Tool arguments are not valid JSON.") from error
    if not isinstance(value, dict):
        raise ProtocolError("Tool arguments must be a JSON object.")
    return value


def _assistant(message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ProtocolError("The model must return an assistant message.")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ProtocolError("Invalid model message content format.")
    calls = message.get("tool_calls", [])
    if not isinstance(calls, list):
        raise ProtocolError("Tool calls must be an array.")
    checked = []
    seen = set()
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"id", "type", "function"} or call.get("type") != "function":
            raise ProtocolError("Only function tool calls are supported.")
        call_id = call.get("id")
        function = call.get("function")
        if not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call_id) or call_id in seen:
            raise ProtocolError("Tool call IDs are empty, invalid, or duplicated.")
        if not isinstance(function, dict) or set(function) != {"name", "arguments"} or not isinstance(function.get("name"), str) or not function["name"].strip():
            raise ProtocolError("A tool call is missing its name.")
        arguments = function.get("arguments")
        if not isinstance(arguments, str) or len(arguments) > 16000:
            raise ProtocolError("Tool arguments must be a JSON string within the length limit.")
        checked.append({"id": call_id, "type": "function", "function": {"name": function["name"], "arguments": arguments}})
        seen.add(call_id)
    if not checked and (not isinstance(content, str) or not content.strip()):
        raise ProtocolError("A nonempty answer is required when there are no tool calls.")
    normalized: dict[str, object] = {"role": "assistant", "content": content}
    if checked:
        normalized["tool_calls"] = checked
    if "provider_state" in message:
        normalized["provider_state"] = checked_provider_state(message["provider_state"])
    return normalized


def parse_response(data):
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or len(data["choices"]) != 1:
        raise ProtocolError("The model result must contain exactly one candidate.")
    choice = data["choices"][0]
    if not isinstance(choice, dict):
        raise ProtocolError("Invalid model candidate format.")
    message = _assistant(choice.get("message"))
    reason = choice.get("finish_reason")
    if not isinstance(reason, str) or reason not in FINISH_REASONS:
        raise ProtocolError("The model must return a finish reason.")
    has_calls = bool(message.get("tool_calls"))
    if has_calls != (reason == "tool_calls"):
        raise ProtocolError("Tool calls and finish reason are inconsistent.")
    usage = data.get("usage")
    if usage is not None:
        try:
            json.dumps(usage, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ProtocolError("Usage is not valid JSON data.") from error
    return {"message": message, "finish_reason": reason, "usage": copy.deepcopy(usage)}


def checked_messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ProtocolError("Message history must be a nonempty array.")
    checked = []
    pending: set[str] = set()
    seen = set()
    for message in messages:
        if not isinstance(message, dict):
            raise ProtocolError("Messages must be objects.")
        role = message.get("role")
        if role == "tool":
            if set(message) != {"role", "tool_call_id", "content"}:
                raise ProtocolError("Invalid tool result fields.")
            call_id = message["tool_call_id"]
            if not isinstance(call_id, str) or call_id not in pending or not isinstance(message["content"], str):
                raise ProtocolError("The tool result is not bound to a pending call.")
            pending.remove(call_id)
            checked.append(copy.deepcopy(message))
            continue
        if pending:
            raise ProtocolError("Return all tool results for this turn first.")
        if role == "assistant":
            normalized = _assistant(message)
            for call in normalized.get("tool_calls", []):
                if call["id"] in seen:
                    raise ProtocolError("Historical tool call IDs cannot be reused.")
                seen.add(call["id"])
                pending.add(call["id"])
            checked.append(normalized)
        elif role in ("system", "user"):
            if set(message) != {"role", "content"} or not isinstance(message["content"], str) or not message["content"].strip():
                raise ProtocolError("Invalid text message fields.")
            checked.append(copy.deepcopy(message))
        else:
            raise ProtocolError("Unsupported message role.")
    if pending:
        raise ProtocolError("Some tool calls still have no results.")
    return checked
