"""Plain startup labels shared by the terminal and read-only design snapshots."""

from app.tui.text import safe_text


def startup_labels(*, model_name=None, model_configured=False, model_status=None,
                   session_status=None, backend=None):
    """Describe observations without promoting configuration into a health check."""
    model_states = {"running": "请求中", "success": "已响应", "error": "请求失败", "failed": "请求失败",
                    "cancelled": "请求已取消", "unknown": "结果未知"}
    if model_status in model_states:
        model = model_states[model_status]
        if model_name:
            model = safe_text(model_name) + " · " + model
    elif model_configured:
        model = (safe_text(model_name) + " · " if model_name else "") + "未检测"
    else:
        model = "未配置"
    session = {"not_started": "未启动", "initializing": "初始化中", "memory": "内存模式",
               "saved": "已保存", "error": "初始化失败", "save_failed": "保存失败"}.get(session_status, "未检测")
    backend = backend if isinstance(backend, dict) else {}
    identity = backend.get("identity") or backend.get("backend") or {}
    identity = identity if isinstance(identity, dict) else {}
    name = identity.get("name")
    if name == "unavailable":
        execution = "不可用 · 未配置"
    elif backend.get("checked") is not True:
        execution = "未检测"
    else:
        status = backend.get("status")
        if status == "ready" and backend.get("execution_enabled") is True:
            execution = "可用"
        else:
            execution = {"unavailable": "不可用", "failed": "不可用", "cancelled": "检测已取消",
                         "unknown": "结果待核对"}.get(status, "状态未知")
        error = backend.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        reason = {"docker_not_installed": "未安装", "isolation_unavailable": "未配置",
                  "backend_unavailable": "未配置", "backend_check_failed": "检测失败"}.get(code or "")
        if reason:
            execution += " · " + reason
        if name:
            execution = ("Docker" if name == "docker-linux-v1" else safe_text(name)) + " · " + execution
    return {"model": model, "session": session, "execution": execution}
