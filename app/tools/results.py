from copy import deepcopy
import json

from app.tools.artifacts import ArtifactError, safe_json


_STATUSES = frozenset({"ok", "success", "succeeded", "failed", "error", "denied", "cancelled", "timeout", "unknown", "unavailable", "awaiting_approval", "budget_exhausted", "repair_exhausted", "conflict", "deferred", "incomplete", "truncated", "partial"})
_CONTROL_FIELDS = ("status", "operation_id", "exit_code", "tests_run", "cleanup_confirmed", "error")


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _bounded(value, limit, artifacts):
    if _size(value) <= limit:
        return deepcopy(value)
    control = {key: deepcopy(value[key]) for key in _CONTROL_FIELDS if key in value}
    if isinstance(control.get("error"), dict):
        control["error"] = {key: item for key, item in control["error"].items() if key == "code"}
    control["truncated"] = True
    if artifacts and _size({**control, "artifacts": artifacts}) <= limit:
        control["artifacts"] = deepcopy(artifacts)
    for key, item in value.items():
        if key in control or key in _CONTROL_FIELDS:
            continue
        if _size({**control, key: item}) <= limit:
            control[key] = deepcopy(item)
        elif isinstance(item, str):
            remaining = max(0, limit - _size({**control, key: ""}))
            while remaining > 0:
                candidate = item[:remaining]
                if _size({**control, key: candidate}) <= limit:
                    control[key] = candidate
                    break
                remaining //= 2
    return control


def _validate_control(value):
    for field in ("operation_id",):
        if field in value and (not isinstance(value[field], str) or not 1 <= len(value[field]) <= 128):
            raise ArtifactError("invalid_tool_result")
    for field in ("exit_code", "tests_run"):
        if field in value and value[field] is not None and (type(value[field]) is not int or not -(2**31) <= value[field] < 2**31 or field == "tests_run" and value[field] < 0):
            raise ArtifactError("invalid_tool_result")
    if "cleanup_confirmed" in value and type(value["cleanup_confirmed"]) is not bool:
        raise ArtifactError("invalid_tool_result")
    if "error" in value:
        error = value["error"]
        if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not 1 <= len(error["code"]) <= 128:
            raise ArtifactError("invalid_tool_result")


def project_tool_result(result, *, max_model_chars=12000, max_detail_chars=12000, artifact_store=None):
    """Project one result; tiny budgets retain the minimum control envelope."""
    for limit in (max_model_chars, max_detail_chars):
        if type(limit) is not int or not 1 <= limit <= 1000000:
            raise ValueError("invalid_tool_result_limit")
    artifact_error = None
    try:
        if not isinstance(result, dict) or result.get("status") not in _STATUSES:
            raise ArtifactError("invalid_tool_result")
        _validate_control(result)
        try:
            value = json.loads(safe_json(result))
        except ArtifactError as error:
            if error.code != "artifact_budget_exhausted":
                raise
            control = {key: result[key] for key in _CONTROL_FIELDS if key in result}
            if "error" in control:
                control["error"] = {"code": control["error"]["code"]}
            value = json.loads(safe_json(control))
            value["truncated"] = True
            artifact_error = error.code
        if not isinstance(value, dict) or value.get("status") not in _STATUSES:
            raise ArtifactError("invalid_tool_result")
    except (ArtifactError, TypeError, ValueError):
        value = {"status": "error", "error": {"code": "invalid_tool_result"}}
    artifacts = []
    if artifact_store is not None and artifact_error is None and _size(value) > min(max_model_chars, max_detail_chars):
        try:
            artifacts.append(artifact_store.put(value))
        except ArtifactError as error:
            artifact_error = error.code
    projection = {
        "model": _bounded(value, max_model_chars, artifacts),
        "detail": _bounded(value, max_detail_chars, artifacts),
        "structured": _bounded(value, max_detail_chars, artifacts),
        "artifacts": artifacts,
    }
    if artifact_error:
        projection["artifact_error"] = artifact_error
    return projection
