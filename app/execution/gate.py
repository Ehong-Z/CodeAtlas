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
    def __init__(self, context, backend, *, clock=None, cancelled=None, deadline=None, store=None):
        if not isinstance(backend, ExecutionBackend):
            raise TypeError("backend 必须实现 ExecutionBackend。")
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
        self._originals = {}
        self._run_started = False
        self._lock = threading.RLock()
        self.store = store
        self._persistence_broken = False
        if self.store is not None:
            self.store.create_session(session_id=self.approvals.session_id, run_id=context.run_id, workspace=context.workspace, policy_version=context.policy_version)

    def freeze(self):
        with self._lock:
            self._persistence_broken = True

    def _check_persistence(self):
        if self._persistence_broken:
            raise PersistenceError("当前执行入口已冻结，请核对操作回执。")

    def _checkpoint(self, snapshot=None, *, snapshot_status=None, selected_paths=None):
        context = self.policy.context
        return build_checkpoint(context.workspace, context.policy_version, snapshot=snapshot, snapshot_status=snapshot_status, selected_paths=selected_paths)

    def _persist(self, operation, *, expected_status, snapshot=None, checkpoint=None, receipt=None, event_type):
        self._check_persistence()
        if self.store is None:
            return
        try:
            checkpoint = checkpoint if checkpoint is not None else self._checkpoint(snapshot)
            self.store.transition_operation(self.approvals.session_id, operation, checkpoint=checkpoint, receipt=receipt, expected_status=expected_status, event_type=event_type)
        except Exception as error:
            self.freeze()
            raise PersistenceError("操作状态未能持久化，当前执行入口已冻结。") from error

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
                raise ValueError("执行入口已用于一次 Run，不能将旧证据用于新任务。")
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
                emit({"operation": operation, "diff": self._patches[operation_id].diff, "effects": {"workspace_modified": True, "execution": False, "deletions": False}})
            elif operation["action"] == "run_command":
                emit({"operation": operation, "command": deepcopy(operation["arguments"]), "effects": {"workspace_modified": True, "execution": "local_user_command", "network": "inherited", "permissions": "当前用户权限，可修改工作区外文件；不是沙盒"}})
            else:
                emit({"operation": operation, "manifest": deepcopy(self._manifests[operation_id]), "effects": {"workspace_modified": False, "host_mounts": False, "network": "none", "execution": "untrusted_python_tests_in_container"}})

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
            raise ApprovalConflict("操作已经处理，不能再次确认或执行。")
        if operation_id not in self._requests:
            raise ApprovalConflict("操作不属于当前执行入口。")
        context = self.policy.context
        if any(operation[name] != getattr(context, name) for name in ("actor", "run_id", "workspace", "policy_version")):
            raise ApprovalConflict("执行入口授权已变化。")
        if self.policy.decide(operation["action"])["status"] != "approval_required":
            raise ApprovalConflict("当前入口没有执行权限。")
        if operation["action"] == "apply_patch":
            plan = self._patches[operation_id]
            if self._requests[operation_id] != plan.request() or operation["arguments"] != {"request": plan.request()}:
                raise ApprovalConflict("补丁参数已变化。")
            return plan.verify(cancelled=self.cancelled, deadline=self.deadline), {"request": plan.request()}
        if operation["action"] == "run_command":
            request = self.policy.normalize_command(deepcopy(self._requests[operation_id]))
            parameters = {"request": request, "backend": self.backend.identity()}
            if parameters != operation["arguments"]:
                raise ApprovalConflict("命令或 Shell 已变化，必须重新审批。")
            return None, parameters
        request = self.policy.normalize_tests(deepcopy(self._requests[operation_id]))
        parameters = {"request": request, "backend": self.backend.identity()}
        if json.dumps(parameters, sort_keys=True, allow_nan=False) != json.dumps(operation["arguments"], sort_keys=True, allow_nan=False):
            raise ApprovalConflict("执行参数或隔离配置已变化。")
        snapshot = capture_snapshot(context.workspace, request["paths"], cancelled=self.cancelled, deadline=self.deadline)
        if snapshot.fingerprint != operation["target_snapshot"]:
            raise ApprovalConflict("工作区已变化，必须重新预览与审批。")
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
                raise PersistenceError("执行意图未能可靠提交，当前入口已冻结。") from error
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
                    raise ValueError("执行后端结果无效。")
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
                    self._persist({**operation, "status": terminal}, expected_status="executing", checkpoint=checkpoint, receipt=receipt, event_type="operation_finished")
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
            return deepcopy(self._history)

    def change_summary(self):
        with self._lock:
            return self._change_summary()

    def _change_summary(self):
        expected = {}
        for record in self._history:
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
                raise ValueError("本轮累计 Diff 超过预算。")
        return {"changed_files": changed, "diff": "".join(differences), "conflicts": conflicts}

    def close(self):
        with self._lock:
            self.approvals.close()
