from app.tools.controlled import ControlledToolRegistry


class ChatToolRegistry(ControlledToolRegistry):
    def __init__(self, *args, denial_reason=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.denial_reason = denial_reason

    def resolve_approval(self, operation_id, approval_handler):
        unavailable = None

        def confirm(preview):
            nonlocal unavailable
            decision = approval_handler(preview)
            if decision is True and not self.gate.cancelled() and preview["operation"]["action"] == "apply_patch":
                check = self.gate.recovery_registry.check_backend(self.gate.backend)
                if check.get("status") != "ready":
                    if check.get("status") == "unknown":
                        unavailable = {**check, "operation_id": operation_id}
                    else:
                        unavailable = {"status": "unavailable", "operation_id": operation_id, "error": {"code": "isolation_unavailable"}}
                    return False
            return decision

        result = super().resolve_approval(operation_id, confirm)
        if result.get("error", {}).get("code") == "approval_denied" and self.denial_reason is not None:
            reason = self.denial_reason()
            if reason:
                result["rejection_reason"] = reason
        if unavailable is not None and unavailable.get("status") == "unknown":
            self.gate.freeze()
        return unavailable or result
