from app.tools.controlled import ControlledToolRegistry


class ChatToolRegistry(ControlledToolRegistry):
    def resolve_approval(self, operation_id, approval_handler):
        unavailable = None

        def confirm(preview):
            nonlocal unavailable
            decision = approval_handler(preview)
            if decision is True:
                check = self.gate.backend.check()
                if check.get("status") != "ready":
                    unavailable = {"status": "unavailable", "operation_id": operation_id, "error": {"code": "isolation_unavailable"}}
                    return False
            return decision

        result = super().resolve_approval(operation_id, confirm)
        return unavailable or result
