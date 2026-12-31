from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from uuid import uuid4

from app.core.workspace_lock import workspace_control_directory, workspace_identity, workspace_serialized
from app.policy.paths import _check_existing_components
from app.core.errors import PersistenceError


class WorkspaceRecoveryError(PersistenceError):
    code = "workspace_recovery_required"
    status_code = 409


def _identifier(value):
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value) is None:
        raise WorkspaceRecoveryError("Invalid recovery registration ID.")
    return value


def _decode_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise WorkspaceRecoveryError("Conflicting recovery registration fields.")
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=unique)


def _read_json(path):
    _check_existing_components(path)
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 1024 * 1024:
        raise WorkspaceRecoveryError("Invalid recovery registration file.")
    return _decode_json(path.read_text(encoding="utf-8"))


def _write_json(path, value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    if len(encoded) > 1024 * 1024:
        raise WorkspaceRecoveryError("Recovery registration capacity exceeded; execution denied.")
    _check_existing_components(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".commit-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if sys.platform != "win32":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def cleanup_confirmation(workspace, intent, resource, resource_status):
    return _fingerprint({"workspace": workspace, "intent": intent, "resource": resource, "resource_status": resource_status})


class WorkspaceRecoveryRegistry:
    def __init__(self, workspace):
        self.workspace = workspace_identity(workspace)

    def _path(self):
        return workspace_control_directory(self.workspace) / "recovery.json"

    def _validate_resource(self, intent, resource):
        if intent["action"] not in {"run_tests", "backend_check"} or not isinstance(resource, dict) or set(resource) != {"kind", "name", "container_id", "image", "labels"}:
            raise WorkspaceRecoveryError("Invalid recovery resource type or execution domain.")
        if resource["kind"] != "docker_container" or not isinstance(resource["name"], str) or re.fullmatch(r"codeatlas-(?:probe-)?[0-9a-f]{32}", resource["name"]) is None:
            raise WorkspaceRecoveryError("Invalid recovery container name.")
        if resource["container_id"] is not None and (not isinstance(resource["container_id"], str) or re.fullmatch(r"[0-9a-f]{64}", resource["container_id"]) is None):
            raise WorkspaceRecoveryError("Invalid recovery container ID.")
        if not isinstance(resource["image"], str) or re.fullmatch(r"sha256:[0-9a-f]{64}", resource["image"]) is None:
            raise WorkspaceRecoveryError("Invalid recovery container image.")
        labels = {"codeatlas.managed-by": "codeatlas", "codeatlas.owner": hashlib.sha256(self.workspace.encode()).hexdigest(), "codeatlas.operation": intent["operation_id"], "codeatlas.session": intent["session_id"]}
        if resource["labels"] != labels:
            raise WorkspaceRecoveryError("Invalid recovery container ownership.")

    def validate_resource(self, intent, resource):
        self._validate_resource(intent, resource)
        previous = intent.get("resource")
        if previous is None or any(previous[key] != resource[key] for key in ("kind", "name", "image", "labels")) or previous["container_id"] not in (None, resource["container_id"]):
            raise WorkspaceRecoveryError("Recovery resource identity changed.")

    def _validate_intent(self, key, intent):
        _identifier(key)
        fields = {"operation_id", "session_id", "state_dir", "database_identity", "backend_sha256", "action"}
        if not isinstance(intent, dict) or set(intent) - {"postgres_authority", "resource"} != fields or intent["operation_id"] != key:
            raise ValueError("intent")
        _identifier(intent["session_id"])
        if intent["action"] not in {"run_tests", "run_command", "apply_patch", "backend_check"}:
            raise ValueError("action")
        if intent["state_dir"] is not None and (not isinstance(intent["state_dir"], str) or not Path(intent["state_dir"]).is_absolute()):
            raise ValueError("state_dir")
        identity = intent["database_identity"]
        if identity is not None and (not isinstance(identity, list) or len(identity) != 2 or any(type(item) is not int or item < 0 for item in identity)):
            raise ValueError("database_identity")
        if not isinstance(intent["backend_sha256"], str) or re.fullmatch(r"[0-9a-f]{64}", intent["backend_sha256"]) is None:
            raise ValueError("backend_sha256")
        if "postgres_authority" in intent and (intent["state_dir"] is not None or identity is not None or not isinstance(intent["postgres_authority"], str) or re.fullmatch(r"[0-9a-f]{64}", intent["postgres_authority"]) is None):
            raise ValueError("postgres_authority")
        if "resource" in intent:
            self._validate_resource(intent, intent["resource"])

    def _read(self):
        path = self._path()
        try:
            lock = path.with_name("write.lock")
            with lock.open("rb") as stream:
                stream.seek(1)
                marker = stream.read(2)
            if marker not in {b"", b"C"}:
                raise WorkspaceRecoveryError("Invalid recovery registration initialization marker.")
            if not path.exists():
                if marker == b"C":
                    raise WorkspaceRecoveryError("The initialized recovery registration is missing; further execution is denied.")
                _write_json(path, {"version": 1, "workspace": self.workspace, "pending": {}})
            value = _read_json(path)
            if not isinstance(value, dict) or set(value) != {"version", "workspace", "pending"} or type(value["version"]) is not int or value["version"] != 1 or value["workspace"] != self.workspace or not isinstance(value["pending"], dict):
                raise ValueError("identity")
            for key, intent in value["pending"].items():
                self._validate_intent(key, intent)
            if marker == b"":
                # Byte zero remains the Windows lock; never replace this inode.
                with lock.open("r+b") as stream:
                    stream.seek(1)
                    stream.write(b"C")
                    stream.flush()
                    os.fsync(stream.fileno())
            return value
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise WorkspaceRecoveryError("The recovery registration cannot be read reliably; further execution is denied.") from error

    @workspace_serialized
    def pending(self):
        return deepcopy(list(self._read()["pending"].values()))

    @workspace_serialized
    def ensure_clear(self):
        if self.pending():
            raise WorkspaceRecoveryError("The workspace has operations with unknown outcomes; reconcile authoritative receipts first.")

    @workspace_serialized
    def record_intent(self, operation_id, *, state_dir, session_id, backend_identity, store=None):
        self.check_new_work()
        _identifier(operation_id)
        _identifier(session_id)
        if self.abandonment(operation_id) is not None:
            raise WorkspaceRecoveryError("The operation ID already has an abandonment audit record that cannot be overwritten.")
        data = self._read()
        if data["pending"]:
            raise WorkspaceRecoveryError("The workspace has an unfinished execution registration.")
        directory = None
        identity = None
        if state_dir is not None:
            directory = Path(state_dir).absolute()
            _check_existing_components(directory)
            if directory.is_relative_to(Path(self.workspace)):
                raise WorkspaceRecoveryError("The authoritative state directory must be outside the workspace.")
            database = directory / "state.sqlite3"
            if database.exists():
                metadata = database.stat()
                identity = [metadata.st_dev, metadata.st_ino]
        action = backend_identity.get("action", "run_tests")
        if action not in {"run_tests", "run_command", "apply_patch", "backend_check"}:
            raise WorkspaceRecoveryError("Invalid recovery registration execution domain.")
        fingerprint = hashlib.sha256(json.dumps(backend_identity, sort_keys=True, allow_nan=False).encode()).hexdigest()
        data["pending"][operation_id] = {"operation_id": operation_id, "session_id": session_id, "state_dir": str(directory) if directory is not None else None, "database_identity": identity, "backend_sha256": fingerprint, "action": action}
        if store is not None and hasattr(store, "recovery_identity"):
            if state_dir is not None:
                raise WorkspaceRecoveryError("PG authoritative records must not use SQLite paths.")
            data["pending"][operation_id]["postgres_authority"] = store.recovery_identity()
        _write_json(self._path(), data)

    @workspace_serialized
    def record_resource(self, operation_id, resource):
        if self.abandonment(operation_id) is not None:
            raise WorkspaceRecoveryError("Recovery resources with abandonment audit records cannot be modified.")
        data = self._read()
        intent = data["pending"].get(_identifier(operation_id))
        if intent is None:
            raise WorkspaceRecoveryError("The recovery resource has no corresponding execution registration.")
        self._validate_resource(intent, resource)
        if "resource" in intent:
            self.validate_resource(intent, resource)
        intent["resource"] = deepcopy(resource)
        _write_json(self._path(), data)

    def _abandonment_path(self, operation_id):
        name = hashlib.sha256(_identifier(operation_id).encode()).hexdigest()
        return self._path().with_name(f"abandonment-{name}.json")

    @workspace_serialized
    def abandonment(self, operation_id):
        path = self._abandonment_path(operation_id)
        if not path.exists():
            return None
        try:
            value = _read_json(path)
            fields = {"version", "workspace", "intent", "resource", "resource_status", "confirmation", "status", "outcome", "cleanup_confirmed"}
            if not isinstance(value, dict) or set(value) != fields or type(value["version"]) is not int or value["version"] != 1 or value["workspace"] != self.workspace or value["status"] != "abandoned" or value["outcome"] != "unknown" or value["cleanup_confirmed"] is not True or value["resource_status"] not in {"present", "absent"}:
                raise ValueError("abandonment")
            self._validate_intent(operation_id, value["intent"])
            self.validate_resource(value["intent"], value["resource"])
            if value["resource"]["container_id"] is None:
                raise ValueError("container_id")
            if value["confirmation"] != cleanup_confirmation(self.workspace, value["intent"], value["resource"], value["resource_status"]):
                raise ValueError("confirmation")
            return deepcopy(value)
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            raise WorkspaceRecoveryError("The audit record for abandoning an unknown outcome is invalid; further execution is denied.") from error

    @workspace_serialized
    def finish_abandonment(self, operation_id):
        audit = self.abandonment(operation_id)
        if audit is None:
            raise WorkspaceRecoveryError("No audit record found for abandoning the unknown outcome.")
        data = self._read()
        intent = data["pending"].get(operation_id)
        if intent is not None:
            if intent != audit["intent"]:
                raise WorkspaceRecoveryError("The abandonment record does not match the operation awaiting reconciliation.")
            del data["pending"][operation_id]
            _write_json(self._path(), data)
        return {"status": "abandoned", "outcome": "unknown", "operation_id": operation_id, "session_id": audit["intent"]["session_id"], "cleanup_confirmed": True, "requires_reconciliation": False, "replayed": False}

    @workspace_serialized
    def record_abandonment(self, operation_id, *, resource, resource_status, confirmation):
        intent = self._read()["pending"].get(operation_id)
        if intent is None:
            raise WorkspaceRecoveryError("No execution registration found to abandon.")
        self.validate_resource(intent, resource)
        if resource_status not in {"present", "absent"} or resource["container_id"] is None or confirmation != cleanup_confirmation(self.workspace, intent, resource, resource_status):
            raise WorkspaceRecoveryError("Resource cleanup confirmation does not match the execution registration.")
        audit = {"version": 1, "workspace": self.workspace, "intent": intent, "resource": resource, "resource_status": resource_status, "confirmation": confirmation, "status": "abandoned", "outcome": "unknown", "cleanup_confirmed": True}
        path = self._abandonment_path(operation_id)
        previous = self.abandonment(operation_id)
        if previous is not None and previous != audit:
            raise WorkspaceRecoveryError("The abandonment record already exists and cannot be overwritten.")
        if previous is None:
            _write_json(path, audit)
        return self.finish_abandonment(operation_id)

    def _memory_path(self, operation_id):
        # Hash IDs so valid audit identifiers such as ':' cannot form an ADS.
        name = hashlib.sha256(_identifier(operation_id).encode()).hexdigest()
        return self._path().with_name(f"receipt-{name}.json")

    @workspace_serialized
    def commit_memory_receipt(self, operation_id, receipt):
        intent = self._read()["pending"].get(operation_id)
        if intent is None or intent["state_dir"] is not None or "postgres_authority" in intent:
            raise WorkspaceRecoveryError("The in-memory receipt does not match the current registration.")
        value = {key: receipt[key] for key in ("status", "result_sha256", "cleanup_confirmed") if key in receipt}
        value.update(operation_id=operation_id, session_id=intent["session_id"], workspace=self.workspace)
        path = self._memory_path(operation_id)
        if path.exists():
            raise WorkspaceRecoveryError("The authoritative receipt already exists and cannot be overwritten.")
        _write_json(path, value)

    def _receipt(self, intent, store=None):
        try:
            if "postgres_authority" in intent:
                if store is None or not hasattr(store, "recovery_receipt"):
                    return None
                value = store.recovery_receipt(intent)
                if value is None:
                    return None
            elif intent["state_dir"] is None:
                value = _read_json(self._memory_path(intent["operation_id"]))
                if not isinstance(value, dict) or (value.get("operation_id"), value.get("session_id"), value.get("workspace")) != (intent["operation_id"], intent["session_id"], self.workspace):
                    return None
            else:
                path = Path(intent["state_dir"]) / "state.sqlite3"
                _check_existing_components(path)
                metadata = path.stat()
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or [metadata.st_dev, metadata.st_ino] != intent["database_identity"]:
                    return None
                connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                try:
                    row = connection.execute("SELECT r.data, o.status, o.action, s.workspace FROM receipts r JOIN operations o ON o.operation_id=r.operation_id AND o.session_id=r.session_id JOIN sessions s ON s.session_id=r.session_id WHERE r.operation_id=? AND r.session_id=?", (intent["operation_id"], intent["session_id"])).fetchone()
                finally:
                    connection.close()
                if row is None or os.path.normcase(row[3]) != self.workspace or row[2] != intent["action"]:
                    return None
                value = _decode_json(row[0])
                if not isinstance(value, dict):
                    return None
                if row[1] != value.get("status") and not (row[1] == "failed" and value.get("status") == "unavailable"):
                    return None
            if value.get("status") not in {"succeeded", "failed", "cancelled", "unavailable"}:
                return None
            if not isinstance(value.get("result_sha256"), str) or re.fullmatch(r"[0-9a-f]{64}", value["result_sha256"]) is None:
                return None
            if intent["action"] in {"run_tests", "run_command", "backend_check"} and value.get("status") != "unavailable" and value.get("cleanup_confirmed") is not True:
                return None
            return value
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, PersistenceError):
            return None

    @workspace_serialized
    def check_backend(self, backend):
        from app.execution.backend import ExecutionContext, execution_context
        self.check_new_work()
        self.ensure_clear()
        operation_id, session_id = str(uuid4()), str(uuid4())
        self.record_intent(operation_id, state_dir=None, session_id=session_id, backend_identity={"action": "backend_check", "backend": backend.identity()})
        try:
            context = ExecutionContext(owner=hashlib.sha256(self.workspace.encode()).hexdigest(), operation_id=operation_id, session_id=session_id, record_resource=lambda resource: self.record_resource(operation_id, resource))
            with execution_context(context):
                result = backend.check()
            if not isinstance(result, dict) or result.get("status") not in {"ready", "failed", "cancelled", "unavailable", "unknown"}:
                raise ValueError("Invalid backend probe result.")
            receipt = {"status": "succeeded" if result["status"] == "ready" else result["status"], "result_sha256": hashlib.sha256(json.dumps(result, sort_keys=True, allow_nan=False).encode()).hexdigest(), "cleanup_confirmed": result.get("cleanup_confirmed", False)}
            self.commit_memory_receipt(operation_id, receipt)
            self.record_receipt(operation_id, receipt_reference=receipt)
            return result
        except Exception:
            return {"status": "unknown", "execution_enabled": False, "requires_reconciliation": True, "operation_id": operation_id, "session_id": session_id, "error": {"code": "backend_check_outcome_unknown"}}

    def check_new_work(self):
        from app.core.storage_budget import RECOVERY_RESERVE_BYTES
        directory = self._path().parent
        try:
            budget = int(os.environ.get('CODEATLAS_STATE_MAX_BYTES', str(256 * 1024**2)))
            if not 1 <= budget <= 64 * 1024**3:
                raise ValueError('invalid_state_budget')
            total = 0
            for path in directory.rglob('*'):
                _check_existing_components(path)
                if path.is_file():
                    total += path.stat().st_size
            if total >= budget or shutil.disk_usage(directory).free < 1024**3 + RECOVERY_RESERVE_BYTES:
                raise ValueError('authority_budget_exhausted')
        except (OSError, ValueError) as error:
            raise WorkspaceRecoveryError('The authoritative record or disk budget is insufficient; new side effects are denied.') from error

    @workspace_serialized
    def record_receipt(self, operation_id, *, receipt_reference, store=None):
        data = self._read()
        intent = data["pending"].get(operation_id)
        if intent is None:
            raise WorkspaceRecoveryError("Execution registration not found.")
        receipt = self._receipt(intent, store)
        if receipt is None or not isinstance(receipt_reference, dict) or receipt_reference.get("result_sha256") != receipt["result_sha256"]:
            raise WorkspaceRecoveryError("The authoritative receipt is missing, unknown, or conflicting; reconciliation must continue.")
        del data["pending"][operation_id]
        _write_json(self._path(), data)

    @workspace_serialized
    def reconcile(self, operation_id, *, store=None):
        if self.abandonment(operation_id) is not None:
            return self.finish_abandonment(operation_id)
        intent = self._read()["pending"].get(operation_id)
        receipt = self._receipt(intent, store) if intent is not None else None
        if receipt is None:
            raise WorkspaceRecoveryError("No authoritative receipt is available for confirmation; no operation was replayed.")
        self.record_receipt(operation_id, receipt_reference={"result_sha256": receipt["result_sha256"]}, store=store)
        return {"status": "reconciled", "operation_id": operation_id, "replayed": False}
