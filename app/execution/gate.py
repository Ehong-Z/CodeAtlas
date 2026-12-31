from copy import deepcopy
import difflib
import hashlib
import json
import threading

from app.core.workspace_lock import workspace_writer, workspace_serialized
from app.core.workspace_recovery import WorkspaceRecoveryRegistry
from app.execution.backend import ExecutionBackend, ExecutionContext, execution_context
from app.execution.snapshot import MAX_SELECTED_PATHS, capture_snapshot
from app.agent.checkpoint import build_checkpoint
from app.agent.persistence import PersistenceError
from app.policy.approvals import ApprovalConflict, ApprovalSession
from app.policy.authorization import ExecutionPolicy
from app.tools.patches import apply_prepared_patch, prepare_patch


class ExecutionGate:
    def __init__(self, context, backend, *, clock=None, cancelled=None, deadline=None, store=None, retain_completion_evidence=False):
        if not isinstance(backend, ExecutionBackend):
            raise TypeError("backend must implement ExecutionBackend.")
        self.policy = ExecutionPolicy(context)
        self.workspace = context.workspace
        self.recovery_registry = WorkspaceRecoveryRegistry(context.workspace)
        if hasattr(backend, "validate_workspace"):
            backend.validate_workspace(context.workspace)
        self.backend = backend
        self.cancelled = cancelled or (lambda: False)
        self.deadline = deadline
        self.approvals = ApprovalSession(actor=context.actor, run_id=context.run_id, workspace=context.workspace, policy_version=context.policy_version, clock=clock)
        self._requests = {}
        self._manifests = {}
        self._denied = set()
        self._patches = {}
        self._history = []
        self._inherited_history = []
        self._originals = {}
        self._run_started = False
        self._lock = threading.RLock()
        self.store = store
        self._retain_completion_evidence = retain_completion_evidence
        self._persistence_broken = False
        if self.store is not None:
            self.store.create_session(session_id=self.approvals.session_id, run_id=context.run_id, workspace=context.workspace, policy_version=context.policy_version)

    def freeze(self):
        with self._lock:
            self._persistence_broken = True

    def _check_persistence(self):
        if self._persistence_broken:
            raise PersistenceError("The current execution gate is frozen; reconcile operation receipts.")

    def _checkpoint(self, snapshot=None, *, snapshot_status=None, selected_paths=None):
        context = self.policy.context
        return build_checkpoint(context.workspace, context.policy_version, snapshot=snapshot, snapshot_status=snapshot_status, selected_paths=selected_paths)

    def _persist(self, operation, *, expected_status, snapshot=None, checkpoint=None, receipt=None, event_type, completion_evidence=None):
        self._check_persistence()
        if self.store is None:
            return
        try:
            checkpoint = checkpoint if checkpoint is not None else self._checkpoint(snapshot)
            options = {"completion_evidence": completion_evidence} if completion_evidence is not None else {}
            self.store.transition_operation(self.approvals.session_id, operation, checkpoint=checkpoint, receipt=receipt, expected_status=expected_status, event_type=event_type, **options)
        except Exception as error:
            self.freeze()
            raise PersistenceError("Operation state could not be persisted; the current execution gate is frozen.") from error

    def _post_checkpoint(self, action, request):
        paths = [change["path"] for change in request["changes"]] if action == "apply_patch" else request.get("paths", [])
        if action == "run_command":
            return self._checkpoint(snapshot_status="unavailable")
        try:
            current = capture_snapshot(self.policy.context.workspace, paths, cancelled=self.cancelled, deadline=self.deadline)
            return self._checkpoint(current, selected_paths=paths)
        except (OSError, ValueError):
            return self._checkpoint(snapshot_status="unavailable", selected_paths=paths)

    def checkpoint(self, *, budgets=None):
        with self._lock:
            paths: set[str] = set()
            for request in self._requests.values():
                if "changes" in request:
                    paths.update(change["path"] for change in request["changes"])
                else:
                    paths.update(request.get("paths", []))
            snapshot = None
            status = None
            selected_paths = sorted(paths) if paths and len(paths) <= MAX_SELECTED_PATHS else None
            if paths and selected_paths is not None:
                try:
                    snapshot = capture_snapshot(self.policy.context.workspace, selected_paths, cancelled=self.cancelled, deadline=self.deadline)
                except (OSError, ValueError):
                    status = "unavailable"
            elif paths:
                status = "unavailable"
            return build_checkpoint(self.policy.context.workspace, self.policy.context.policy_version, snapshot=snapshot, snapshot_status=status, budgets=budgets, selected_paths=selected_paths)

    @workspace_writer
    def begin_run(self):
        with self._lock:
            self._check_persistence()
            if self._run_started or self._history:
                raise ValueError("The execution gate has already been used for a run; old evidence cannot be reused for a new task.")
            self._run_started = True

    @workspace_writer
    def propose_tests(self, arguments):
        with self._lock:
            self._check_persistence()
            if self.store is not None:
                self.store.check_new_work()
            decision = self.policy.decide("run_tests")
            if decision["status"] != "approval_required":
                return {"status": "denied", "error": {"code": decision["code"]}}
            if len(self._requests) >= 16:
                return {"status": "budget_exhausted", "error": {"code": "operation_budget_exhausted"}}
            request = self.policy.normalize_tests(arguments)
            snapshot = capture_snapshot(self.policy.context.workspace, request["paths"], cancelled=self.cancelled, deadline=self.deadline)
            parameters = {"request": request, "backend": self.backend.identity()}
            signature = self._signature(parameters, snapshot.fingerprint)
            if signature in self._denied:
                return {"status": "denied", "error": {"code": "previously_denied"}}
            operation = self.approvals.propose("run_tests", parameters, target_snapshot=snapshot.fingerprint)
            operation_id = operation["operation_id"]
            self._requests[operation_id] = deepcopy(request)
            self._manifests[operation_id] = snapshot.manifest()
            self._persist(operation, expected_status=None, snapshot=snapshot, event_type="operation_proposed")
            return {"status": "awaiting_approval", "operation_id": operation_id, "session_id": self.approvals.session_id, "snapshot_sha256": snapshot.fingerprint, "files": len(snapshot.manifest()["files"]), "requires": "trusted_local_preview_and_confirmation"}

    @workspace_writer
    def propose_command(self, arguments):
        with self._lock:
            self._check_persistence()
            if self.store is not None:
                self.store.check_new_work()
            decision = self.policy.decide("run_command")
            if decision["status"] != "approval_required":
                return {"status": "denied", "error": {"code": decision["code"]}}
            if len(self._requests) >= 16:
                return {"status": "budget_exhausted", "error": {"code": "operation_budget_exhausted"}}
            if self.backend.identity().get("name") != "local":
                return {"status": "unavailable", "error": {"code": "local_execution_disabled"}}
            request = self.policy.normalize_command(arguments)
            parameters = {"request": request, "backend": self.backend.identity()}
            target = self._signature(parameters, None)
            if self._signature(parameters, target) in self._denied:
                return {"status": "denied", "error": {"code": "previously_denied"}}
            operation = self.approvals.propose("run_command", parameters, target_snapshot=target)
            self._requests[operation["operation_id"]] = request
            self._persist(operation, expected_status=None, event_type="operation_proposed")
            return {"status": "awaiting_approval", "operation_id": operation["operation_id"], "session_id": self.approvals.session_id, "requires": "trusted_local_preview_and_confirmation"}

    @workspace_writer
    def preview(self, operation_id, *, emit):
        def display(operation):
            if operation["action"] == "apply_patch":
                emit({"policy_decision": self.policy.decide(operation["action"]), "operation": operation, "diff": self._patches[operation_id].diff, "effects": {"workspace_modified": True, "execution": False, "deletions": False}})
            elif operation["action"] == "run_command":
                emit({"policy_decision": self.policy.decide(operation["action"]), "operation": operation, "command": deepcopy(operation["arguments"]), "effects": {"workspace_modified": True, "execution": "local_user_command", "network": "inherited", "permissions": "Current user permissions; may modify files outside the workspace; not a sandbox"}})
            else:
                emit({"policy_decision": self.policy.decide(operation["action"]), "operation": operation, "manifest": deepcopy(self._manifests[operation_id]), "effects": {"workspace_modified": False, "host_mounts": False, "network": "none", "execution": "untrusted_python_tests_in_container"}})

        with self._lock:
            self._check_persistence()
            snapshot, _ = self._current(operation_id)
            operation = self.approvals.preview(operation_id, emit=display)
            self._persist(operation, expected_status="proposed", snapshot=snapshot, event_type="operation_previewed")
            return operation

    @workspace_writer
    def propose_patch(self, arguments):
        with self._lock:
            self._check_persistence()
            if self.store is not None:
                self.store.check_new_work()
            decision = self.policy.decide("apply_patch")
            if decision["status"] != "approval_required":
                return {"status": "denied", "error": {"code": decision["code"]}}
            if len(self._requests) >= 16:
                return {"status": "budget_exhausted", "error": {"code": "operation_budget_exhausted"}}
            plan = prepare_patch(self.policy.context.workspace, arguments, cancelled=self.cancelled, deadline=self.deadline)
            parameters = {"request": plan.request()}
            if self._signature(parameters, plan.snapshot_sha256) in self._denied:
                return {"status": "denied", "error": {"code": "previously_denied"}}
            operation = self.approvals.propose("apply_patch", parameters, target_snapshot=plan.snapshot_sha256)
            operation_id = operation["operation_id"]
            self._requests[operation_id] = plan.request()
            self._patches[operation_id] = plan
            if self.store is not None:
                self._persist(operation, expected_status=None, snapshot=plan.verify(cancelled=self.cancelled, deadline=self.deadline), event_type="operation_proposed")
            return {"status": "awaiting_approval", "operation_id": operation_id, "session_id": self.approvals.session_id, "action": "apply_patch", "snapshot_sha256": plan.snapshot_sha256, "requires": "trusted_local_preview_and_confirmation"}

    def _current(self, operation_id):
        self._check_persistence()
        operation = self.approvals.inspect(operation_id)
        if operation["status"] not in {"proposed", "approved"}:
            raise ApprovalConflict("The operation is already processed and cannot be confirmed or executed again.")
        if operation_id not in self._requests:
            raise ApprovalConflict("The operation does not belong to this execution gate.")
        context = self.policy.context
        if any(operation[name] != getattr(context, name) for name in ("actor", "run_id", "workspace", "policy_version")):
            raise ApprovalConflict("Execution gate authorization changed.")
        if self.policy.decide(operation["action"])["status"] != "approval_required":
            raise ApprovalConflict("The current gate has no execution permission.")
        if operation["action"] == "apply_patch":
            plan = self._patches[operation_id]
            if self._requests[operation_id] != plan.request() or operation["arguments"] != {"request": plan.request()}:
                raise ApprovalConflict("Patch arguments changed.")
            return plan.verify(cancelled=self.cancelled, deadline=self.deadline), {"request": plan.request()}
        if operation["action"] == "run_command":
            request = self.policy.normalize_command(deepcopy(self._requests[operation_id]))
            parameters = {"request": request, "backend": self.backend.identity()}
            if parameters != operation["arguments"]:
                raise ApprovalConflict("The command or shell changed; fresh approval is required.")
            return None, parameters
        request = self.policy.normalize_tests(deepcopy(self._requests[operation_id]))
        parameters = {"request": request, "backend": self.backend.identity()}
        if json.dumps(parameters, sort_keys=True, allow_nan=False) != json.dumps(operation["arguments"], sort_keys=True, allow_nan=False):
            raise ApprovalConflict("Execution arguments or isolation configuration changed.")
        snapshot = capture_snapshot(context.workspace, request["paths"], cancelled=self.cancelled, deadline=self.deadline)
        if snapshot.fingerprint != operation["target_snapshot"]:
            raise ApprovalConflict("The workspace changed; a new preview and approval are required.")
        return snapshot, parameters

    @workspace_writer
    def confirm(self, operation_id):
        with self._lock:
            snapshot, _ = self._current(operation_id)
            operation = self.approvals.confirm(operation_id, target_snapshot=self.approvals.inspect(operation_id)["target_snapshot"])
            self._persist(operation, expected_status="proposed", snapshot=snapshot, event_type="operation_approved")
            return operation

    @workspace_writer
    def deny(self, operation_id):
        with self._lock:
            self._check_persistence()
            prior = self.approvals.inspect(operation_id)["status"]
            operation = self.approvals.cancel(operation_id)
            self._persist(operation, expected_status=prior, event_type="operation_cancelled")
            self._denied.add(self._signature(operation["arguments"], operation["target_snapshot"]))
            return operation

    @staticmethod
    def _signature(arguments, fingerprint):
        return hashlib.sha256(json.dumps({"arguments": arguments, "snapshot": fingerprint}, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()

    @workspace_serialized
    def execute(self, operation_id):
        with self._lock:
            snapshot, parameters = self._current(operation_id)
            if self.store is not None:
                self.store.check_new_work()
            self.recovery_registry.ensure_clear()
            self.recovery_registry.check_new_work()
            current_operation = self.approvals.inspect(operation_id)
            fingerprint = current_operation["target_snapshot"]
            action = current_operation["action"]
            operation = self.approvals.consume(operation_id, action=action, arguments=parameters, target_snapshot=fingerprint)
            try:
                self.recovery_registry.record_intent(operation_id, state_dir=getattr(self.store, "state_directory", None), session_id=self.approvals.session_id, backend_identity={"action": action, "backend": self.backend.identity() if action in {"run_tests", "run_command"} else {"name": "host_patch"}}, store=self.store)
            except Exception as error:
                self.freeze()
                raise PersistenceError("Execution intent could not be reliably committed; the current gate is frozen.") from error
            self._persist(operation, expected_status="approved", snapshot=snapshot, event_type="operation_executing")
            try:
                context = ExecutionContext(
                    owner=hashlib.sha256(self.recovery_registry.workspace.encode()).hexdigest(),
                    operation_id=operation_id,
                    session_id=self.approvals.session_id,
                    record_resource=lambda resource: self.recovery_registry.record_resource(operation_id, resource),
                )
                with execution_context(context):
                    if action == "apply_patch":
                        for path, original in self._patches[operation_id].originals:
                            self._originals.setdefault(path, original)
                        result = apply_prepared_patch(self._patches[operation_id], cancelled=self.cancelled, deadline=self.deadline)
                    elif action == "run_command":
                        result = self.backend.run_command(self.workspace, deepcopy(parameters["request"]), cancelled=self.cancelled, deadline=self.deadline)
                    else:
                        result = self.backend.run_tests(snapshot, deepcopy(parameters["request"]), cancelled=self.cancelled, deadline=self.deadline)
                if not isinstance(result, dict) or result.get("status") not in {"succeeded", "failed", "cancelled", "unknown", "unavailable"}:
                    raise ValueError("Invalid execution backend result.")
                if action in {"run_tests", "run_command"} and result["status"] != "unavailable" and result.get("cleanup_confirmed") is not True:
                    result = {**result, "status": "unknown"}
                encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
                terminal = result["status"] if result["status"] != "unavailable" else "failed"
                receipt = {"status": result["status"], "result_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(), "result_chars": len(encoded), "snapshot_sha256": fingerprint, "cleanup_confirmed": result.get("cleanup_confirmed", False)}
                for key in ("exit_code", "tests_run", "runtime", "diagnosis", "metrics"):
                    if key in result:
                        receipt[key] = deepcopy(result[key])
            except BaseException:
                result = {"status": "unknown", "error": {"code": "execution_outcome_unknown"}}
                terminal = "unknown"
                receipt = {"status": "unknown", "snapshot_sha256": fingerprint, "cleanup_confirmed": False}
            try:
                if self.store is not None:
                    checkpoint = self._post_checkpoint(action, parameters["request"])
                    evidence = {"operation_id": operation_id, "action": action, "request": deepcopy(parameters["request"]),
                                "result_json": json.dumps(result, ensure_ascii=False, allow_nan=False), "backend": self.backend.identity() if action in {"run_tests", "run_command"} else None,
                                "originals": {path: original.decode("utf-8") for path, original in self._patches[operation_id].originals} if action == "apply_patch" else {}} if self._retain_completion_evidence else None
                    self._persist({**operation, "status": terminal}, expected_status="executing", checkpoint=checkpoint, receipt=receipt, event_type="operation_finished", completion_evidence=evidence)
                else:
                    self.recovery_registry.commit_memory_receipt(operation_id, receipt)
                if terminal == "unknown":
                    self.freeze()
                    result = {**result, "requires_reconciliation": True}
                else:
                    self.recovery_registry.record_receipt(operation_id, receipt_reference={"result_sha256": receipt.get("result_sha256")}, store=self.store)
            except Exception:
                self.freeze()
                result = {"status": "unknown", "error": {"code": "persistence_error"}, "requires_reconciliation": True}
                terminal = "unknown"
                receipt = {"status": "unknown", "snapshot_sha256": fingerprint, "cleanup_confirmed": False}
            self.approvals.complete(operation_id, status=terminal, receipt=receipt)
            returned = {**result, "operation_id": operation["operation_id"], "session_id": operation["session_id"], "snapshot_sha256": fingerprint}
            self._history.append({"action": action, "request": deepcopy(parameters["request"]), "result": deepcopy(returned), "backend": self.backend.identity() if action in {"run_tests", "run_command"} else None})
            return returned

    def evidence(self):
        with self._lock:
            return deepcopy(self._inherited_history + self._history)

    def restore_evidence(self, sessions):
        """Restore receipts from the caller's linked chat sessions, never approvals."""
        with self._lock:
            if self._run_started or self._history or self._inherited_history:
                raise PersistenceError("Completion evidence can be restored only into a fresh execution gate.")
            history: list[dict] = []
            originals: dict[str, bytes] = {}
            seen: set[str] = set()
            try:
                for records in sessions:
                    session = records["session"]
                    context = self.policy.context
                    if session["workspace"] != context.workspace or session["policy_version"] != context.policy_version:
                        raise ValueError("Historical evidence workspace or policy mismatch.")
                    operations = {item["operation_id"]: item for item in records["operations"]}
                    receipts = {item["operation_id"]: item for item in records["receipts"]}
                    for item in session.get("completion_evidence", []):
                        identifier, action = item["operation_id"], item["action"]
                        if identifier in seen or len(history) >= 256:
                            raise ValueError("Historical evidence is duplicated or exceeds the budget.")
                        seen.add(identifier)
                        operation, receipt = operations[identifier], receipts[identifier]
                        if operation["session_id"] != session["session_id"] or receipt["session_id"] != session["session_id"]:
                            raise ValueError("Historical operation session mismatch.")
                        if action not in {"apply_patch", "run_tests", "run_command"} or operation["action"] != action:
                            raise ValueError("Historical action mismatch.")
                        if self.policy.decide(action)["status"] != "approval_required":
                            raise ValueError("The current policy does not permit the historical action.")
                        parameters = {"request": item["request"]}
                        if action != "apply_patch":
                            parameters["backend"] = item["backend"]
                        encoded = json.dumps(parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
                        if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != operation["arguments_sha256"]:
                            raise ValueError("Historical argument hash mismatch.")
                        raw = item["result_json"]
                        if hashlib.sha256(raw.encode("utf-8")).hexdigest() != receipt.get("result_sha256"):
                            raise ValueError("Historical receipt hash mismatch.")
                        result = json.loads(raw)
                        terminal = "failed" if result["status"] == "unavailable" else result["status"]
                        if terminal not in {"succeeded", "failed", "cancelled"} or terminal != operation["status"] or result["status"] != receipt["status"]:
                            raise ValueError("The historical operation has no definitive receipt.")
                        if receipt["snapshot_sha256"] != operation["target_snapshot_sha256"]:
                            raise ValueError("Historical target snapshot mismatch.")
                        if action == "apply_patch":
                            changes = item["request"]["changes"]
                            if set(item["originals"]) != {change["path"] for change in changes}:
                                raise ValueError("Historical original files are incomplete.")
                            for change in changes:
                                original = item["originals"][change["path"]].encode("utf-8")
                                if hashlib.sha256(original).hexdigest() != change["base_sha256"]:
                                    raise ValueError("Historical original file hash mismatch.")
                                originals.setdefault(change["path"], original)
                        result.update(operation_id=identifier, session_id=session["session_id"], snapshot_sha256=receipt["snapshot_sha256"])
                        history.append({"action": action, "request": deepcopy(item["request"]), "result": result, "backend": deepcopy(item["backend"])})
                    executed = {event.get("operation_id") for event in records["events"] if event.get("status") == "executing"}
                    missing = {identifier for identifier in set(receipts) - seen
                               if not (operations[identifier]["status"] == receipts[identifier].get("status") == "cancelled" and identifier not in executed)}
                    if missing:
                        # Legacy receipts cannot prove source changes or supersede earlier tests.
                        history.append({"action": "historical_evidence_unavailable", "result": {"status": "unknown"}})
            except (KeyError, TypeError, ValueError, AttributeError) as error:
                raise PersistenceError("Historical completion evidence could not be verified; no execution permissions or side effects were restored.") from error
            self._inherited_history = history
            self._originals = originals

    def change_summary(self):
        with self._lock:
            return self._change_summary()

    def _change_summary(self):
        expected = {}
        for record in self._inherited_history + self._history:
            if record["action"] == "apply_patch":
                for change in record["request"]["changes"]:
                    if change["path"] in record["result"].get("changed_files", []):
                        expected[change["path"]] = change["content"].encode("utf-8")
        differences = []
        changed = []
        conflicts = []
        for path in sorted(expected):
            snapshot = capture_snapshot(self.policy.context.workspace, [path], cancelled=self.cancelled, deadline=self.deadline)
            current = snapshot._files[0][1]
            if current != expected[path]:
                conflicts.append(path)
            original = self._originals[path]
            if original == current:
                continue
            changed.append(path)
            delta = difflib.unified_diff(original.decode("utf-8").splitlines(keepends=True), current.decode("utf-8").splitlines(keepends=True), fromfile=f"a/{path}", tofile=f"b/{path}")
            for line in delta:
                differences.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
            if sum(len(item) for item in differences) > 128 * 1024:
                raise ValueError("The cumulative diff for this turn exceeds the budget.")
        return {"changed_files": changed, "diff": "".join(differences), "conflicts": conflicts}

    def close(self):
        with self._lock:
            self.approvals.close()
