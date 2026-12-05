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
        raise ProtocolError("供应商状态格式无效。")
    remaining = 65536

    def check(item, depth=0):
        nonlocal remaining
        remaining -= 1
        if depth > 16 or remaining < 0:
            raise ProtocolError("供应商状态超出预算。")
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
        raise ProtocolError("供应商状态必须是有效JSON。")

    check(value)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ProtocolError("供应商状态必须是有效JSON。") from None
    if len(encoded) > MAX_PROVIDER_STATE_BYTES:
        raise ProtocolError("供应商状态超出预算。")
    return json.loads(encoded)


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ProtocolError("JSON参数包含重复字段。")
        result[key] = value
    return result


def _constant(value):
    raise ProtocolError("JSON不允许非有限数值。")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolError("JSON不允许非有限数值。")
    return number


def decode_arguments(text):
    if not isinstance(text, str) or len(text) > 16000:
        raise ProtocolError("工具参数必须是受限长度的JSON字符串。")
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_finite_float)
    except (TypeError, ValueError, RecursionError) as error:
        if isinstance(error, ProtocolError):
            raise
        raise ProtocolError("工具参数不是有效JSON。") from error
    if not isinstance(value, dict):
        raise ProtocolError("工具参数必须是JSON对象。")
    return value


def _assistant(message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ProtocolError("模型必须返回assistant消息。")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ProtocolError("模型消息正文格式无效。")
    calls = message.get("tool_calls", [])
    if not isinstance(calls, list):
        raise ProtocolError("工具调用必须是数组。")
    checked = []
    seen = set()
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"id", "type", "function"} or call.get("type") != "function":
            raise ProtocolError("仅支持function工具调用。")
        call_id = call.get("id")
        function = call.get("function")
        if not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", call_id) or call_id in seen:
            raise ProtocolError("工具调用编号为空、无效或重复。")
        if not isinstance(function, dict) or set(function) != {"name", "arguments"} or not isinstance(function.get("name"), str) or not function["name"].strip():
            raise ProtocolError("工具调用缺少名称。")
        arguments = function.get("arguments")
        if not isinstance(arguments, str) or len(arguments) > 16000:
            raise ProtocolError("工具参数必须是受限长度的JSON字符串。")
        checked.append({"id": call_id, "type": "function", "function": {"name": function["name"], "arguments": arguments}})
        seen.add(call_id)
    if not checked and (not isinstance(content, str) or not content.strip()):
        raise ProtocolError("没有工具调用时必须有非空回答。")
    normalized: dict[str, object] = {"role": "assistant", "content": content}
    if checked:
        normalized["tool_calls"] = checked
    if "provider_state" in message:
        normalized["provider_state"] = checked_provider_state(message["provider_state"])
    return normalized


def parse_response(data):
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or len(data["choices"]) != 1:
        raise ProtocolError("模型结果必须包含唯一候选。")
    choice = data["choices"][0]
    if not isinstance(choice, dict):
        raise ProtocolError("模型候选格式无效。")
    message = _assistant(choice.get("message"))
    reason = choice.get("finish_reason")
    if not isinstance(reason, str) or reason not in FINISH_REASONS:
        raise ProtocolError("模型必须返回结束原因。")
    has_calls = bool(message.get("tool_calls"))
    if has_calls != (reason == "tool_calls"):
        raise ProtocolError("工具调用与结束原因不一致。")
    usage = data.get("usage")
    if usage is not None:
        try:
            json.dumps(usage, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ProtocolError("用量不是有效JSON数据。") from error
    return {"message": message, "finish_reason": reason, "usage": copy.deepcopy(usage)}


def checked_messages(messages):
    if not isinstance(messages, list) or not messages:
        raise ProtocolError("消息历史必须是非空数组。")
    checked = []
    pending: set[str] = set()
    seen = set()
    for message in messages:
        if not isinstance(message, dict):
            raise ProtocolError("消息必须是对象。")
        role = message.get("role")
        if role == "tool":
            if set(message) != {"role", "tool_call_id", "content"}:
                raise ProtocolError("工具结果字段无效。")
            call_id = message["tool_call_id"]
            if not isinstance(call_id, str) or call_id not in pending or not isinstance(message["content"], str):
                raise ProtocolError("工具结果未绑定待处理调用。")
            pending.remove(call_id)
            checked.append(copy.deepcopy(message))
            continue
        if pending:
            raise ProtocolError("必须先回传本轮全部工具结果。")
        if role == "assistant":
            normalized = _assistant(message)
            for call in normalized.get("tool_calls", []):
                if call["id"] in seen:
                    raise ProtocolError("不能重用历史工具调用编号。")
                seen.add(call["id"])
                pending.add(call["id"])
            checked.append(normalized)
        elif role in ("system", "user"):
            if set(message) != {"role", "content"} or not isinstance(message["content"], str) or not message["content"].strip():
                raise ProtocolError("文本消息字段无效。")
            checked.append(copy.deepcopy(message))
        else:
            raise ProtocolError("不支持的消息角色。")
    if pending:
        raise ProtocolError("尚有工具调用没有结果。")
    return checked
