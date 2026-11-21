"""Validate in-memory model settings without contacting a provider."""

from dataclasses import replace
import os

from app.core.config import ConfigurationError, environment_value
from app.core.model_endpoints import normalize_model_endpoint
from app.runtime.model import ModelConfigurationError
from app.runtime.model_factory import model_adapter_type
from app.runtime.redaction import redact_value, redaction_secrets


_FIELDS = frozenset({"model_endpoint", "model_protocol", "model_name", "model_reasoning_effort", "api_key", "clear_api_key"})


class ModelSettingsError(ValueError):
    code = "invalid_model_settings"
    status_code = 400

    def __init__(self):
        super().__init__("模型配置无效，请检查接口地址、API 协议、模型名称和推理强度。")


def validate_endpoint(value, protocol="openai_chat"):
    try:
        return normalize_model_endpoint(value, protocol)
    except (ValueError, UnicodeError):
        raise ModelSettingsError() from None


def prepare_model_settings(config, api_key, payload, *, validate_options=True):
    if not isinstance(payload, dict) or set(payload) - _FIELDS:
        raise ModelSettingsError()
    changes = {}
    protocol = payload.get("model_protocol", config.model_protocol)
    changes["model_protocol"] = protocol
    if "model_endpoint" in payload:
        changes["model_endpoint"] = validate_endpoint(payload["model_endpoint"], protocol)
    elif config.model_endpoint and protocol != config.model_protocol:
        changes["model_endpoint"] = validate_endpoint(config.model_endpoint, protocol)
    if "model_name" in payload:
        name = payload["model_name"]
        if not isinstance(name, str) or not 1 <= len(name) <= 256 or not name.strip() or any(ord(character) < 32 or ord(character) == 127 for character in name):
            raise ModelSettingsError()
        changes["model_name"] = name.strip()
    if "model_reasoning_effort" in payload:
        effort = payload["model_reasoning_effort"]
        if effort is not None and not isinstance(effort, str):
            raise ModelSettingsError()
        changes["model_reasoning_effort"] = effort or None
    if "clear_api_key" in payload and type(payload["clear_api_key"]) is not bool:
        raise ModelSettingsError()
    if "api_key" in payload:
        key = payload["api_key"]
        if not isinstance(key, str) or len(key) > 4096 or (key and (not key.strip() or any(ord(character) < 33 or ord(character) > 126 for character in key))):
            raise ModelSettingsError()
    try:
        candidate = replace(config, **changes)
        if validate_options and candidate.model_endpoint and candidate.model_protocol in {"anthropic_messages", "gemini"} and candidate.model_reasoning_effort is not None:
            # Constructors validate native reasoning options without opening a
            # connection. Reject impossible combinations before committing.
            model_adapter_type(candidate.model_protocol)(candidate.model_endpoint, candidate.model_name, reasoning_effort=candidate.model_reasoning_effort, api_key="")
    except (ConfigurationError, ModelConfigurationError, TypeError, ValueError):
        raise ModelSettingsError() from None
    if payload.get("clear_api_key"):
        candidate_key = ""
    elif "api_key" in payload:
        candidate_key = payload["api_key"]
    elif not same_model_identity(config, candidate):
        candidate_key = ""
    else:
        candidate_key = api_key
    return candidate, candidate_key


def same_model_identity(left, right):
    if left.model_protocol != right.model_protocol or not left.model_endpoint or not right.model_endpoint:
        return False
    try:
        return validate_endpoint(left.model_endpoint, left.model_protocol) == validate_endpoint(right.model_endpoint, right.model_protocol)
    except ModelSettingsError:
        return False


def model_settings_snapshot(config, api_key):
    # Initial environment configuration remains supported, but an unsafe legacy
    # endpoint must never expose URL credentials or query values to the browser.
    try:
        endpoint = validate_endpoint(config.model_endpoint, config.model_protocol) if config.model_endpoint else ""
    except ModelSettingsError:
        endpoint = ""
    if api_key is None:
        configured_key = bool(environment_value(os.environ, "CODEATLAS_MODEL_API_KEY"))
        source = "environment" if configured_key else "none"
    else:
        configured_key = bool(api_key)
        source = "memory" if configured_key else "none"
    with redaction_secrets(api_key):
        return redact_value({
            "model_endpoint": endpoint,
            "model_protocol": config.model_protocol,
            "model_name": config.model_name,
            "model_reasoning_effort": config.model_reasoning_effort,
            "api_key_configured": configured_key,
            "api_key_source": source,
            "credential_storage": "memory",
            "model_configured": bool(endpoint),
        })
