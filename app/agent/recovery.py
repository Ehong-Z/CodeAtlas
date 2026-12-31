from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path

from app.execution.snapshot import capture_snapshot, SnapshotError
from app.agent.checkpoint import build_checkpoint
from app.agent.persistence import PersistenceConflict
from app.core.workspace_lock import workspace_serialized
from app.core.workspace_recovery import WorkspaceRecoveryRegistry, WorkspaceRecoveryError, cleanup_confirmation


class RecoveryManager:
    """Read evidence and record conservative restart decisions.

    Resume and reconciliation never rebuild approval or invoke a backend.
    """

    def __init__(self, store):
        self.store = store

    def inspect(self, session_id):
        records = self.store.read_session(session_id)
        return {"status": "ok", "session_id": session_id, **records}

    @staticmethod
    def _cleanup_failure(session_id, operation_id, code, *, status="unknown"):
        return {"status": status, "session_id": session_id, "operation_id": operation_id, "requires_reconciliation": True, "replayed": False, "error": {"code": code}}

    @workspace_serialized
    def preview_cleanup(self, session_id, operation_id, backend):
        registry = WorkspaceRecoveryRegistry(self.store.workspace)
        intent = next((item for item in registry.pending() if item["operation_id"] == operation_id), None)
        audit = registry.abandonment(operation_id)
        if audit is not None:
            if audit["intent"]["session_id"] != session_id or (intent is not None and intent != audit["intent"]):
                return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict", status="conflict")
            result = {"status": "abandoned", "outcome": "unknown", "session_id": session_id, "operation_id": operation_id, "cleanup_confirmed": True, "requires_reconciliation": intent is not None, "replayed": False}
            if intent is not None:
                result["next_action"] = "reconcile"
            return result
        if intent is None or intent["session_id"] != session_id:
            return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict", status="conflict")
        if "resource" not in intent:
            return self._cleanup_failure(session_id, operation_id, "cleanup_identity_unavailable")
        if registry._receipt(intent, self.store) is not None:
            return self._cleanup_failure(session_id, operation_id, "authoritative_receipt_available", status="conflict")
        try:
            identity = {"action": intent["action"], "backend": backend.identity()}
            fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()
            if fingerprint != intent["backend_sha256"]:
                return self._cleanup_failure(session_id, operation_id, "cleanup_backend_changed", status="conflict")
            inspected = backend.inspect_resource(deepcopy(intent["resource"]))
            if not isinstance(inspected, dict) or inspected.get("status") not in {"present", "absent", "unavailable", "conflict"}:
                return self._cleanup_failure(session_id, operation_id, "cleanup_inspection_unavailable")
            if inspected["status"] not in {"present", "absent"}:
                status = "conflict" if inspected["status"] == "conflict" else "unknown"
                return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict" if status == "conflict" else "cleanup_inspection_unavailable", status=status)
            resource = deepcopy(inspected.get("resource", intent["resource"]))
            registry.validate_resource(intent, resource)
            if inspected["status"] == "absent" and resource["container_id"] is None:
                return self._cleanup_failure(session_id, operation_id, "resource_identity_unconfirmed")
            if inspected["status"] == "present" and resource["container_id"] is None:
                return self._cleanup_failure(session_id, operation_id, "cleanup_identity_unavailable")
            if intent["resource"]["container_id"] is None and resource["container_id"] is not None:
                registry.record_resource(operation_id, resource)
                intent = next(item for item in registry.pending() if item["operation_id"] == operation_id)
            return {"status": "cleanup_required", "session_id": session_id, "operation_id": operation_id, "resource": resource, "resource_status": inspected["status"], "confirmation": cleanup_confirmation(registry.workspace, intent, resource, inspected["status"]), "requires_confirmation": True, "requires_reconciliation": True, "replayed": False}
        except WorkspaceRecoveryError:
            return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict", status="conflict")
        except Exception:
            return self._cleanup_failure(session_id, operation_id, "cleanup_inspection_unavailable")

    def _mark_cleanup_unknown(self, intent):
        if intent["action"] == "backend_check" or intent["state_dir"] is None and "postgres_authority" not in intent:
            return
        if "postgres_authority" in intent:
            if not hasattr(self.store, "recovery_identity") or self.store.recovery_identity() != intent["postgres_authority"]:
                return
        else:
            if intent["state_dir"] != str(getattr(self.store, "state_directory", None)):
                return
            metadata = (Path(intent["state_dir"]) / "state.sqlite3").stat()
            if [metadata.st_dev, metadata.st_ino] != intent["database_identity"]:
                raise WorkspaceRecoveryError("Authoritative database identity changed.")
        records = self.store.read_session(intent["session_id"])
        operation = next((item for item in records["operations"] if item["operation_id"] == intent["operation_id"]), None)
        if operation is None or operation["action"] != intent["action"]:
            raise PersistenceConflict("The cleanup operation does not match the authoritative record.")
        if operation["status"] == "executing":
            checkpoint = self._current_checkpoint(records, operation)
            self.store.recover_operation(intent["session_id"], intent["operation_id"], status="unknown", checkpoint=checkpoint, receipt={"status": "unknown", "snapshot_sha256": checkpoint.get("snapshot_sha256")}, event_type="operation_finished")
        elif operation["status"] != "unknown":
            raise PersistenceConflict("An operation with a terminal state cannot be abandoned as an unknown outcome.")

    @workspace_serialized
    def cleanup_orphan(self, session_id, operation_id, backend, confirmation):
        registry = WorkspaceRecoveryRegistry(self.store.workspace)
        preview = self.preview_cleanup(session_id, operation_id, backend)
        if preview["status"] == "abandoned":
            return registry.finish_abandonment(operation_id)
        if preview["status"] != "cleanup_required":
            return preview
        if not isinstance(confirmation, str) or not hmac.compare_digest(confirmation, preview["confirmation"]):
            return self._cleanup_failure(session_id, operation_id, "cleanup_confirmation_changed", status="conflict")
        intent = next(item for item in registry.pending() if item["operation_id"] == operation_id)
        self._mark_cleanup_unknown(intent)
        try:
            result = backend.cleanup_resource(deepcopy(preview["resource"]))
        except Exception:
            return self._cleanup_failure(session_id, operation_id, "cleanup_unconfirmed")
        if not isinstance(result, dict) or result.get("status") not in {"cleaned", "absent"} or result.get("cleanup_confirmed") is not True:
            return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict" if isinstance(result, dict) and result.get("status") == "conflict" else "cleanup_unconfirmed", status="conflict" if isinstance(result, dict) and result.get("status") == "conflict" else "unknown")
        if preview["resource_status"] == "absent" and result["status"] != "absent":
            return self._cleanup_failure(session_id, operation_id, "cleanup_identity_conflict", status="conflict")
        return registry.record_abandonment(operation_id, resource=preview["resource"], resource_status=preview["resource_status"], confirmation=confirmation)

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

    @workspace_serialized
    def resume(self, session_id):
        records = self.store.read_session(session_id)
        registry = WorkspaceRecoveryRegistry(self.store.workspace)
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
                audit = registry.abandonment(operation["operation_id"])
                if audit is not None and audit["intent"]["session_id"] == session_id:
                    decisions[-1].update(requires_reconciliation=False, abandoned=True, cleanup_confirmed=True)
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
                audit = registry.abandonment(operation["operation_id"])
                if audit is not None and audit["intent"]["session_id"] == session_id:
                    decisions[-1].update(requires_reconciliation=False, abandoned=True, cleanup_confirmed=True)
                changed = True
        for intent in registry.pending():
            decision = next((item for item in decisions if item["operation_id"] == intent["operation_id"]), None)
            if decision is None:
                decisions.append({"operation_id": intent["operation_id"], "status": "unknown", "requires_reconciliation": True, "replayed": False})
            else:
                decision.update(status="unknown", requires_reconciliation=True)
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

    @workspace_serialized
    def reconcile(self, session_id, operation_id):
        registry = WorkspaceRecoveryRegistry(self.store.workspace)
        audit = registry.abandonment(operation_id)
        if audit is not None and audit["intent"]["session_id"] == session_id:
            self._mark_cleanup_unknown(audit["intent"])
            return registry.finish_abandonment(operation_id)
        shared = next((item for item in registry.pending() if item["operation_id"] == operation_id), None)
        if shared is not None and shared["session_id"] == session_id and ("postgres_authority" in shared or shared["state_dir"] != str(getattr(self.store, "state_directory", None))):
            try:
                return {**registry.reconcile(operation_id, store=self.store), "requires_reconciliation": False}
            except WorkspaceRecoveryError:
                return {"status": "unknown", "operation_id": operation_id, "requires_reconciliation": True, "replayed": False}
        records = self.store.read_session(session_id)
        operation = next((item for item in records["operations"] if item["operation_id"] == operation_id), None)
        if operation is None:
            raise PersistenceConflict("Audit operation not found.")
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
        if shared is not None:
            try:
                registry.reconcile(operation_id, store=self.store)
            except WorkspaceRecoveryError:
                return {"status": "unknown", "operation_id": operation_id, "workspace_check": workspace_check, "requires_reconciliation": True, "replayed": False}
        return {
            "status": operation["status"],
            "operation_id": operation_id,
            "workspace_check": workspace_check,
            "current_snapshot_sha256": current.get("snapshot_sha256"),
            "replayed": False,
            "requires_reconciliation": operation["status"] == "unknown",
        }
