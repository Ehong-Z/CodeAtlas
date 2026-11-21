"""Explicit, bounded model-list requests. Never saves credentials or settings."""

import json
from urllib import request as urllib_request
from typing import TypeGuard

from app.core.model_endpoints import model_list_endpoint
from app.runtime.model import ModelError, OpenAICompatibleModel


MAX_LIST_BYTES = 1024 * 1024
MAX_MODELS = 200


class ModelDiscoveryError(ValueError):
    status_code = 502

    def __init__(self, code="invalid_model_list"):
        self.code = code
        messages = {
            "authentication_error": "模型列表认证失败，请检查 API Key；也可手动填写模型。",
            "rate_limited": "服务商限制了请求频率，请稍后重试或手动填写模型。",
            "timeout": "读取模型超时，可稍后重试或手动填写模型。",
            "network_error": "无法连接模型接口，请检查地址或手动填写模型。",
        }
        super().__init__(messages.get(code, "服务商未返回可用的模型列表，请手动填写模型。"))


def _label(value: object, maximum: int) -> TypeGuard[str]:
    return isinstance(value, str) and 1 <= len(value) <= maximum and value.strip() == value and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def discover_models(config, api_key, *, opener=None):
    # Reuse the adapters' redirect refusal and safe transport errors. This
    # operation only issues GET /models, never a generation request.
    adapter = OpenAICompatibleModel(config.model_endpoint, "model-list", timeout_seconds=min(config.model_timeout_seconds, 15), api_key=api_key, opener=opener)
    headers = {"Accept": "application/json"}
    if config.model_protocol == "anthropic_messages":
        headers["anthropic-version"] = "2023-06-01"
        if api_key:
            headers["x-api-key"] = api_key
    elif config.model_protocol == "gemini":
        if api_key:
            headers["x-goog-api-key"] = api_key
    elif api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib_request.Request(model_list_endpoint(config.model_endpoint, config.model_protocol), headers=headers, method="GET")
    response = None
    try:
        response = adapter._open(request, api_key)
        raw = response.read(MAX_LIST_BYTES + 1)
        if len(raw) > MAX_LIST_BYTES:
            raise ModelDiscoveryError("response_too_large")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ModelDiscoveryError()
        gemini = config.model_protocol == "gemini"
        entries = data.get("models" if gemini else "data")
        if not isinstance(entries, list):
            raise ModelDiscoveryError()
        models: list[dict[str, str]] = []
        seen: set[str] = set()
        truncated = bool(data.get("nextPageToken") if gemini else data.get("has_more"))
        for item in entries:
            if not isinstance(item, dict):
                raise ModelDiscoveryError()
            identifier = item.get("name" if gemini else "id")
            if not _label(identifier, 256):
                raise ModelDiscoveryError()
            if gemini:
                methods = item.get("supportedGenerationMethods")
                if methods is not None:
                    if not isinstance(methods, list) or any(not isinstance(method, str) for method in methods):
                        raise ModelDiscoveryError()
                    if "generateContent" not in methods:
                        continue
                if identifier.startswith("models/"):
                    identifier = identifier[len("models/"):]
            display = item.get("displayName" if gemini else "display_name")
            if display is not None and not _label(display, 256):
                raise ModelDiscoveryError()
            if not identifier or (api_key and (api_key in identifier or (display and api_key in display))):
                raise ModelDiscoveryError()
            if identifier in seen:
                continue
            seen.add(identifier)
            if len(models) >= MAX_MODELS:
                truncated = True
                continue
            models.append({"id": identifier, **({"name": display} if display else {})})
        return {"models": models, "truncated": truncated}
    except ModelError as error:
        raise ModelDiscoveryError(error.code) from None
    except TimeoutError:
        raise ModelDiscoveryError("timeout") from None
    except OSError:
        raise ModelDiscoveryError("network_error") from None
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        if isinstance(error, ModelDiscoveryError):
            raise
        raise ModelDiscoveryError() from None
    finally:
        if response is not None:
            response.close()
