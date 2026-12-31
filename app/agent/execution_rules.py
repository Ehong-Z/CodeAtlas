"""Execution evidence and repair rules shared by task and chat loops."""

from dataclasses import dataclass


@dataclass
class RepairState:
    pending: bool = False
    attempts: int = 0

    def exhausted(self, tool_name, maximum):
        return tool_name == "propose_patch" and self.pending and self.attempts >= maximum

    def observe(self, tool_name, result, *, error_field_absent=False):
        status = result.get("status")
        if tool_name == "propose_patch" and status == "succeeded" and self.pending:
            self.attempts += 1
        if tool_name != "run_tests":
            return False
        exit_code = result.get("exit_code")
        evidence = type(exit_code) is int and result.get("cleanup_confirmed") is True
        if status == "succeeded" and evidence and exit_code == 0 and type(result.get("tests_run")) is int and result["tests_run"] > 0 and ("error" not in result if error_field_absent else not result.get("error")):
            self.pending = False
        if status == "failed":
            reported_test_failure = (
                result.get("error") == {"code": "test_failed"}
                and type(result.get("tests_run")) is int and result["tests_run"] > 0
            )
            if evidence and exit_code != 0 and (not result.get("error") or reported_test_failure):
                self.pending = True
            else:
                return True
        return False


def controlled_stop(result, *, chat):
    status = result.get("status")
    shared = {"denied", "unknown", "unavailable", "repair_exhausted", "error"}
    if status not in shared | ({"awaiting_approval", "cancelled", "budget_exhausted"} if chat else {"timeout"}):
        return None, None
    if chat:
        status = {"unavailable": "backend_unavailable", "error": "failed"}.get(status, status)
    return status, result.get("error", {}).get("code")
