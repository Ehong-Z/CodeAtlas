from copy import deepcopy
import hashlib
import json
import math
from threading import RLock
from time import monotonic
from uuid import uuid4

from app.policy.paths import resolve_workspace_root


MAX_TTL_SECONDS = 3600
MAX_ARGUMENT_CHARS = 256 * 1024
MAX_RECEIPT_CHARS = 256 * 1024


class ApprovalConflict(RuntimeError):
    pass


class ApprovalSession:
    def __init__(self, *, actor, run_id, workspace, policy_version, clock=monotonic):
        if not all(isinstance(value, str) and value.strip() for value in (actor, run_id, workspace, policy_version)):
            raise ValueError("Approval session fields must not be empty.")
        self.actor = actor
        self.run_id = run_id
        self.workspace = str(resolve_workspace_root(workspace))
        self.policy_version = policy_version
        self.clock = clock or monotonic
        if not callable(self.clock):
            raise ValueError("The approval clock must be callable.")
        self.session_id = str(uuid4())
        self._identity = {name: getattr(self, name) for name in ("actor", "run_id", "workspace", "policy_version", "session_id")}
        self._active = True
        self._operations = {}
        self._previews = {}
        self._approved = {}
        self._lock = RLock()

    def _check_active(self):
        if not self._active:
            raise ApprovalConflict("The approval session has ended.")
        if any(getattr(self, name) != value for name, value in self._identity.items()):
            raise ApprovalConflict("Approval session binding changed; create a new session.")

    def _now(self):
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now):
            raise ApprovalConflict("Invalid approval clock.")
        return now

    def _check_expiry(self, operation):
        elapsed = self._now() - operation["created_at"]
        if elapsed < 0 or elapsed >= operation["ttl_seconds"]:
            raise ApprovalConflict("Approval expired or the clock moved backward.")

    @staticmethod
    def _validate_json(value, *, depth=0):
        if depth > 32:
            raise ValueError("JSON nesting depth limit exceeded.")
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise ValueError("JSON object keys must be strings.")
            for item in value.values():
                ApprovalSession._validate_json(item, depth=depth + 1)
        elif isinstance(value, list):
            for item in value:
                ApprovalSession._validate_json(item, depth=depth + 1)
        elif value is not None and type(value) not in (str, int, float, bool):
            raise ValueError("Arguments contain non-JSON values.")

    @staticmethod
    def _checked_json(value, *, maximum, label):
        if not isinstance(value, dict):
            raise ValueError(f"{label} must be a valid JSON object.")
        try:
            ApprovalSession._validate_json(value)
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(f"{label} must be valid JSON.") from error
        if len(encoded) > maximum:
            raise ValueError(f"{label} exceeds the size limit.")
        return encoded

    @staticmethod
    def _fingerprint(operation):
        encoded = json.dumps(operation, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def propose(self, action, arguments, *, target_snapshot=None, ttl_seconds=300):
        with self._lock:
            self._check_active()
            if not isinstance(action, str) or not action.strip() or len(action) > 128 or not isinstance(arguments, dict):
                raise ValueError("Invalid approval proposal.")
            if target_snapshot is not None and (not isinstance(target_snapshot, str) or len(target_snapshot) > 1024):
                raise ValueError("Invalid target snapshot.")
            arguments = deepcopy(arguments)
            self._checked_json(arguments, maximum=MAX_ARGUMENT_CHARS, label="Approval arguments")
            if type(ttl_seconds) not in (int, float) or not math.isfinite(ttl_seconds) or not 0 < ttl_seconds <= MAX_TTL_SECONDS:
                raise ValueError("Invalid approval validity period.")
            operation = {
                "operation_id": str(uuid4()), **self._identity,
                "action": action, "arguments": arguments, "target_snapshot": target_snapshot,
                "created_at": self._now(), "ttl_seconds": ttl_seconds, "status": "proposed",
            }
            self._operations[operation["operation_id"]] = operation
            return deepcopy(operation)

    def _get(self, operation_id):
        self._check_active()
        if not isinstance(operation_id, str):
            raise ApprovalConflict("Invalid operation ID.")
        operation = self._operations.get(operation_id)
        if operation is None:
            raise ApprovalConflict("The operation does not exist or does not belong to the current session.")
        if any(operation.get(name) != value for name, value in self._identity.items()):
            raise ApprovalConflict("Operation binding does not match the current session.")
        return operation

    def preview(self, operation_id, *, emit):
        with self._lock:
            operation = self._get(operation_id)
            if operation["status"] != "proposed":
                raise ApprovalConflict("The operation is already processed and cannot be previewed.")
            self._check_expiry(operation)
            fingerprint = self._fingerprint(operation)
            emit(deepcopy(operation))
            self._check_active()
            if self._fingerprint(operation) != fingerprint:
                raise ApprovalConflict("The operation changed during preview.")
            self._previews[operation_id] = fingerprint
            return deepcopy(operation)

    def confirm(self, operation_id, *, target_snapshot=None):
        with self._lock:
            operation = self._get(operation_id)
            if operation["status"] != "proposed":
                raise ApprovalConflict("The operation is already processed and cannot be confirmed.")
            if self._previews.get(operation_id) != self._fingerprint(operation):
                raise ApprovalConflict("The operation was not successfully previewed in the current session and is not approved.")
            if target_snapshot != operation["target_snapshot"]:
                raise ApprovalConflict("The target snapshot changed; the previous approval is invalid.")
            self._check_expiry(operation)
            operation["status"] = "approved"
            self._approved[operation_id] = self._fingerprint(operation)
            return deepcopy(operation)

    def consume(self, operation_id, *, target_snapshot=None, action, arguments):
        with self._lock:
            operation = self._get(operation_id)
            if operation["status"] != "approved":
                raise ApprovalConflict("The operation is not approved or has already executed.")
            if self._approved.get(operation_id) != self._fingerprint(operation):
                raise ApprovalConflict("The operation changed; the previous approval is invalid.")
            self._check_expiry(operation)
            if target_snapshot != operation["target_snapshot"] or action != operation["action"]:
                raise ApprovalConflict("The operation target or action changed; the previous approval is invalid.")
            try:
                encoded = self._checked_json(arguments, maximum=MAX_ARGUMENT_CHARS, label="Execution arguments")
            except ValueError as error:
                raise ApprovalConflict("Invalid execution arguments; execution is not authorized.") from error
            if encoded != self._checked_json(operation["arguments"], maximum=MAX_ARGUMENT_CHARS, label="Approval arguments"):
                raise ApprovalConflict("Operation arguments changed; the previous approval is invalid.")
            operation["status"] = "executing"
            self._approved.pop(operation_id, None)
            self._previews.pop(operation_id, None)
            return deepcopy(operation)

    def complete(self, operation_id, *, status, receipt):
        with self._lock:
            operation = self._get(operation_id)
            if operation["status"] != "executing":
                raise ApprovalConflict("The operation is not executing or already has a recorded result.")
            if status not in {"succeeded", "failed", "cancelled", "unknown"}:
                raise ValueError("Invalid execution terminal state.")
            receipt = deepcopy(receipt)
            self._checked_json(receipt, maximum=MAX_RECEIPT_CHARS, label="Execution receipt")
            operation["status"] = status
            operation["receipt"] = receipt
            return deepcopy(operation)

    def inspect(self, operation_id):
        with self._lock:
            return deepcopy(self._get(operation_id))

    def cancel(self, operation_id):
        with self._lock:
            operation = self._get(operation_id)
            if operation["status"] not in {"proposed", "approved"}:
                raise ApprovalConflict("The operation is already processed and cannot be cancelled.")
            operation["status"] = "cancelled"
            self._previews.pop(operation_id, None)
            self._approved.pop(operation_id, None)
            return deepcopy(operation)

    def close(self):
        with self._lock:
            self._active = False
            self._previews.clear()
            self._approved.clear()
