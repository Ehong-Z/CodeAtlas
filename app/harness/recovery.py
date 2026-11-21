from app.execution.snapshot import capture_snapshot, SnapshotError
from app.harness.checkpoint import build_checkpoint
from app.harness.persistence import PersistenceConflict


class RecoveryManager:
    """Read evidence and record conservative restart decisions.

    Recovery never rebuilds an ApprovalSession and never invokes a backend.
    """

    def __init__(self, store):
        self.store = store

    def inspect(self, session_id):
        records = self.store.read_session(session_id)
        return {"status": "ok", "session_id": session_id, **records}

    @staticmethod
    def _checkpoint_for(records, operation_id):
        events = [event for event in records["events"] if event.get("operation_id") == operation_id]
        if not events:
            return records["checkpoints"][-1] if records["checkpoints"] else None
        event_ids = {event["event_id"] for event in events}
        for checkpoint in reversed(records["checkpoints"]):
            if checkpoint.get("event_id") in event_ids:
                return checkpoint
        return records["checkpoints"][-1] if records["checkpoints"] else None

    @staticmethod
    def _matches_snapshot(previous, current):
        if not previous or not current:
            return False
        if previous.get("snapshot_status") != "captured" or current.get("snapshot_status") != "captured":
            return False
        if previous.get("snapshot_sha256") != current.get("snapshot_sha256"):
            return False
        return (previous.get("git_head_status"), previous.get("git_head")) == (current.get("git_head_status"), current.get("git_head"))

    @staticmethod
    def _capture_paths(checkpoint):
        if not checkpoint or "selected_paths" not in checkpoint:
            return None
        selected = checkpoint.get("selected_paths")
        if not isinstance(selected, list) or not selected or any(not isinstance(path, str) or not path for path in selected):
            return None
        return list(selected)

    @classmethod
    def _latest_scope_checkpoint(cls, records, operation_id):
        baseline = cls._checkpoint_for(records, operation_id)
        if not baseline or "selected_paths" not in baseline:
            return baseline
        scope = baseline.get("selected_paths")
        if not isinstance(scope, list) or not scope:
            return baseline
        for checkpoint in reversed(records["checkpoints"]):
            if checkpoint.get("selected_paths") == scope and checkpoint.get("snapshot_status") == "captured":
                return checkpoint
        return baseline

    def _current_checkpoint(self, records, operation):
        checkpoint = self._checkpoint_for(records, operation["operation_id"])
        paths = self._capture_paths(checkpoint)
        try:
            if paths is None or not paths:
                kwargs = {} if paths is None else {"selected_paths": paths}
                return build_checkpoint(records["session"]["workspace"], records["session"]["policy_version"], snapshot_status="unavailable", **kwargs)
            snapshot = capture_snapshot(records["session"]["workspace"], paths)
            return build_checkpoint(records["session"]["workspace"], records["session"]["policy_version"], snapshot=snapshot, selected_paths=paths)
        except (OSError, ValueError, SnapshotError):
            kwargs = {"selected_paths": paths} if paths else {}
            try:
                return build_checkpoint(records["session"]["workspace"], records["session"]["policy_version"], snapshot_status="unavailable", **kwargs)
            except ValueError:
                return build_checkpoint(records["session"]["workspace"], records["session"]["policy_version"], snapshot_status="unavailable")

    @staticmethod
    def _workspace_check(previous, current):
        if not previous or previous.get("snapshot_status") != "captured" or current.get("snapshot_status") != "captured":
            return "unavailable"
        if previous.get("git_head_status") == "unavailable" or current.get("git_head_status") == "unavailable":
            return "unavailable"
        return "unchanged" if RecoveryManager._matches_snapshot(previous, current) else "changed"

    def resume(self, session_id):
        records = self.store.read_session(session_id)
        decisions = []
        changed = False
        conflict = False
        for operation in records["operations"]:
            status = operation["status"]
            if status in {"succeeded", "failed", "cancelled"}:
                previous = self._latest_scope_checkpoint(records, operation["operation_id"])
                current = self._current_checkpoint(records, operation)
                workspace_check = self._workspace_check(previous, current)
                decisions.append({"operation_id": operation["operation_id"], "status": status, "workspace_check": workspace_check, "replayed": False})
                if workspace_check == "changed":
                    changed = True
                    conflict = True
                continue
            if status == "unknown":
                previous = self._checkpoint_for(records, operation["operation_id"])
                current = self._current_checkpoint(records, operation)
                decisions.append({
                    "operation_id": operation["operation_id"],
                    "status": "unknown",
                    "workspace_check": self._workspace_check(previous, current),
                    "requires_reconciliation": True,
                    "replayed": False,
                    "current_snapshot_sha256": current.get("snapshot_sha256"),
                })
                if decisions[-1]["workspace_check"] == "changed":
                    conflict = True
                continue
            checkpoint = self._checkpoint_for(records, operation["operation_id"])
            current = self._current_checkpoint(records, operation)
            matches = self._matches_snapshot(checkpoint, current)
            workspace_check = self._workspace_check(checkpoint, current)
            if workspace_check == "changed":
                conflict = True
            if status in {"proposed", "approved"}:
                reason = "workspace_changed" if not matches else "approval_expired" if status == "approved" else "recovery_requires_reapproval"
                recovered = self.store.recover_operation(
                    session_id,
                    operation["operation_id"],
                    status="cancelled",
                    checkpoint=current,
                    receipt={"status": "cancelled", "snapshot_sha256": current.get("snapshot_sha256")},
                    expected_status=status,
                    event_type="operation_cancelled",
                )
                decisions.append({"operation_id": recovered["operation_id"], "status": "denied", "workspace_check": workspace_check, "error": {"code": reason}, "replayed": False})
                changed = True
            elif status == "executing":
                recovered = self.store.recover_operation(
                    session_id,
                    operation["operation_id"],
                    status="unknown",
                    checkpoint=current,
                    receipt={"status": "unknown", "snapshot_sha256": current.get("snapshot_sha256")},
                    event_type="operation_finished",
                )
                decisions.append({"operation_id": recovered["operation_id"], "status": "unknown", "workspace_check": workspace_check, "requires_reconciliation": True, "replayed": False})
                changed = True
        reconciliation_items = [item for item in decisions if item.get("requires_reconciliation")]
        if conflict:
            overall_status = "conflict"
        elif reconciliation_items and all(item.get("status") == "unknown" for item in reconciliation_items):
            overall_status = "unknown"
        else:
            overall_status = "reconciled" if changed else "ok"
        return {
            "status": overall_status,
            "session_id": session_id,
            "operations": decisions,
            "replayed": False,
            "requires_reconciliation": any(item.get("requires_reconciliation") for item in decisions),
        }

    def reconcile(self, session_id, operation_id):
        records = self.store.read_session(session_id)
        operation = next((item for item in records["operations"] if item["operation_id"] == operation_id), None)
        if operation is None:
            raise PersistenceConflict("审计操作不存在。")
        if operation["status"] == "executing":
            checkpoint = self._current_checkpoint(records, operation)
            recovered = self.store.recover_operation(
                session_id,
                operation_id,
                status="unknown",
                checkpoint=checkpoint,
                receipt={"status": "unknown", "snapshot_sha256": checkpoint.get("snapshot_sha256")},
                event_type="operation_finished",
            )
            previous = self._checkpoint_for(records, operation_id)
            return {
                "status": "unknown",
                "operation_id": recovered["operation_id"],
                "workspace_check": self._workspace_check(previous, checkpoint),
                "current_snapshot_sha256": checkpoint.get("snapshot_sha256"),
                "requires_reconciliation": True,
                "replayed": False,
            }
        previous = self._checkpoint_for(records, operation_id)
        current = self._current_checkpoint(records, operation)
        workspace_check = self._workspace_check(previous, current)
        return {
            "status": operation["status"],
            "operation_id": operation_id,
            "workspace_check": workspace_check,
            "current_snapshot_sha256": current.get("snapshot_sha256"),
            "replayed": False,
            "requires_reconciliation": operation["status"] == "unknown",
        }
