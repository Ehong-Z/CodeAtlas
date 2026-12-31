"""Host-only bounded dispatch. ChatRunner retains the sole model/tool loop."""

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from copy import deepcopy
from dataclasses import replace
import json
import threading
from pathlib import Path

from app.agent.chat import ChatRunner, ChatTurn
from app.agent.plan import _digest
from app.agent.tasks import READ_TOOLS, TaskSpec, validate_tasks
from app.agent.task_metrics import turn_metrics, validate_metrics
from app.agent.worktree import verify_worktree
from app.core.workspace_lock import workspace_write_scope
from app.execution.snapshot import capture_snapshot
from app.models.redaction import redact_value
from app.policy.paths import resolve_workspace_path, resolve_workspace_root


def task_scope_check(task, *, verify):
    """Enforce every model-callable path; unknown tools fail closed."""
    root = resolve_workspace_root(task.workspace)

    def within(path, scopes):
        target = resolve_workspace_path(root, path)
        return any(target == scope or (scope.is_dir() and target.is_relative_to(scope))
                   for scope in (resolve_workspace_path(root, value) for value in scopes))

    def check(name, args):
        try:
            verify()
            if name not in task.role.tools:
                return False
            if name == "propose_patch":
                return all(within(item["path"], task.write_paths) for item in args["changes"])
            if name == "run_tests":
                return all(within(path, task.read_paths) for path in args["paths"]) and within(args.get("start_directory", "tests"), task.read_paths)
            if name in {"read_file", "list_files", "search_text", "rules"}:
                if name == "rules" and not within(".", task.read_paths):
                    return False
                return within(args.get("target" if name == "rules" else "path", "."), task.read_paths)
            if name in {"git_status", "git_diff"}:
                return within(".", task.read_paths)
            return False
        except (ValueError, OSError, KeyError, TypeError):
            return False
    return check


class TaskScheduler:
    """One approved batch; factories, acceptance and persistence are host callbacks.

    Factories must return fresh model/registry instances per task. Recovery can
    dispatch only tasks which were durably pending, after renewed approval.
    """

    def __init__(self, *, workspace, plan, host_budget, model_factory, registry_factory,
                 accept_result, approval_handler=None, on_state=None, cancelled=None,
                 checkpoint_candidate=None, prepare_candidate=None, observe_model=None):
        if any(not callable(item) for item in (model_factory, registry_factory, accept_result)):
            raise ValueError("scheduler requires trusted host factories and acceptance")
        if any(item is not None and not callable(item) for item in (approval_handler, on_state, cancelled, checkpoint_candidate, prepare_candidate)):
            raise ValueError("invalid scheduler callback")
        self.workspace = resolve_workspace_root(workspace)
        self.plan, self.host_budget = plan, host_budget
        self.model_factory, self.registry_factory = model_factory, registry_factory
        self.observe_model = observe_model
        self.accept_result, self.approval_handler, self.on_state = accept_result, approval_handler, on_state
        self.checkpoint_candidate, self.prepare_candidate = checkpoint_candidate, prepare_candidate
        self._cancelled = threading.Event()
        self._host_cancelled = cancelled or (lambda: False)
        self._used = False
        self._instances: list[object] = []
        self._lock = threading.RLock()
        self.records: dict[str, dict] = {}

    def cancel(self):
        self._cancelled.set()

    def _stopped(self):
        if self._host_cancelled():
            self.cancel()
        return self._cancelled.is_set()

    def export(self):
        with self._lock:
            return deepcopy({"contract": "codeatlas-task-batch/v1", "tasks": self.records})

    @staticmethod
    def restore_state(state, *, interrupted=True):
        """Restore evidence only; never restore execution or approval authority."""
        if not isinstance(state, dict) or set(state) != {"contract", "tasks"} or state["contract"] != "codeatlas-task-batch/v1":
            raise ValueError("invalid task batch state")
        tasks = state.get("tasks")
        if not isinstance(tasks, dict) or len(tasks) > 32:
            raise ValueError("invalid task batch tasks")
        restored = deepcopy(tasks)
        for identifier, record in restored.items():
            if not isinstance(record, dict) or not isinstance(record.get("status"), str) or record["status"] not in {
                "pending", "running", "completed", "failed", "cancelled", "blocked", "awaiting_approval", "interrupted"
            }:
                raise ValueError("invalid task batch record")
            task = TaskSpec.restore(record.get("task"))
            if "metrics" not in record:
                record["metrics"] = turn_metrics(unknown=record["status"] != "pending")
                if isinstance(record.get("usage"), dict):
                    record["metrics"]["model_calls"] = record["usage"].get("model_calls", 0)
            validate_metrics(record["metrics"])
            if task.task_id != identifier:
                raise ValueError("invalid persisted task identity")
            expected = set(TaskScheduler._result(task, "pending"))
            if set(record) != expected or record["result_contract"] != task.output_contract:
                raise ValueError("invalid task result contract")
            if any(record[name] is not None and not isinstance(record[name], str) for name in ("answer", "error_code", "turn_status")) or (record["completion_report"] is not None and not isinstance(record["completion_report"], dict)):
                raise ValueError("invalid task evidence")
            if type(record["usage_known"]) is not bool or not isinstance(record["usage"], dict) or set(record["usage"]) != {"model_calls", "tool_calls", "output_chars", "repair_attempts"}:
                raise ValueError("invalid task usage")
            if any(type(value) is not int or value < 0 for value in record["usage"].values()):
                raise ValueError("invalid task usage counters")
            if record["usage_known"] and record["metrics"]["model_calls"] != record["usage"]["model_calls"]:
                raise ValueError("task metrics differ from recorded model calls")
            candidate = record["candidate_commit"]
            if candidate is not None:
                replace(task, candidate_commit=candidate)
                if task.candidate_commit is not None and candidate != task.candidate_commit:
                    raise ValueError("task candidate evidence differs from binding")
            fingerprint = record["snapshot_sha256"]
            if fingerprint is not None and (not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(char not in "0123456789abcdef" for char in fingerprint)):
                raise ValueError("invalid task snapshot digest")
            if interrupted and record["status"] in {"running", "awaiting_approval", "interrupted"}:
                record["status"] = "interrupted"
                record["usage_known"] = False
                record["metrics"]["complete"] = False
            if record["status"] == "completed" and (fingerprint is None or not record["usage_known"]):
                raise ValueError("completed task lacks durable evidence")
            if record["status"] == "pending" and (any(record["usage"].values()) or not record["usage_known"]
                    or record["metrics"] != turn_metrics()
                    or any(record[name] is not None for name in ("candidate_commit", "snapshot_sha256", "turn_status", "answer", "error_code", "completion_report"))):
                raise ValueError("pending task contains execution evidence")
        if len(json.dumps(restored, ensure_ascii=False, allow_nan=False)) > 2 * 1024 * 1024:
            raise ValueError("task batch state too large")
        # SQLite's canonical JSON sorts mapping keys; dependency order is not
        # mapping order. Reconstruct it and reject missing edges and cycles.
        ordered: dict[str, dict] = {}
        while len(ordered) < len(restored):
            ready = [name for name, record in restored.items() if name not in ordered
                     and all(dependency in ordered for dependency in record["task"]["depends_on"])]
            if not ready:
                raise ValueError("invalid persisted task dependency")
            ordered.update((name, restored[name]) for name in ready)
        return {"contract": "codeatlas-task-batch/v1", "tasks": ordered}

    def _save(self):
        if self.on_state is not None:
            with self._lock:
                try:
                    self.on_state(self.export())
                except BaseException:
                    self.cancel()
                    raise

    def _verify(self, task):
        self._verify_plan(task)
        verify_worktree(task, self.workspace, cancelled=self._cancelled.is_set)

    def _verify_plan(self, task):
        if self._stopped() or self.plan.phase != "executing" or not self.plan.versions:
            raise ValueError("task cancelled or plan no longer executing")
        entry = self.plan.versions[-1]
        if (task.plan_version, task.plan_digest) != (entry["version"], entry["digest"]) or _digest(entry["document"]) != task.plan_digest:
            raise ValueError("task plan changed")

    def _run_one(self, task, registry):
        turn = None
        progress = ChatTurn(status="running")

        def measured(event):
            if event.get("type") not in {"model_started", "model_finished", "approval_decided"}:
                return
            progress.model_calls = max(progress.model_calls, event.get("model_call", 0), event.get("model_calls", 0))
            progress.events.append(event)
            with self._lock:
                self.records[task.task_id]["metrics"] = turn_metrics(progress, unknown=True)
                self._save()

        gate = getattr(registry, "gate", None)
        try:
            # Task-level locks supplement the gate's operation-level writer lock.
            with workspace_write_scope(task.workspace) as lease, lease._mutex:
                if task.candidate_from is not None and self.prepare_candidate is not None:
                    self._verify_plan(task)
                    self.prepare_candidate(task)
                self._verify(task)
                verify_worktree(task, self.workspace, clean=True, cancelled=self._cancelled.is_set)
                fingerprint = None if task.write_paths else capture_snapshot(task.workspace, list(task.read_paths)).fingerprint
                if fingerprint is not None:
                    with self._lock:
                        self.records[task.task_id]["snapshot_sha256"] = fingerprint
                        self.records[task.task_id]["candidate_commit"] = task.candidate_commit
                        self._save()

                def verify():
                    self._verify(task)
                    if fingerprint is not None and capture_snapshot(task.workspace, list(task.read_paths)).fingerprint != fingerprint:
                        raise ValueError("read-only candidate changed during task")

                model = self.model_factory(task.role.model)
                with self._lock:
                    if any(model is item for item in self._instances):
                        raise ValueError("model instance reused across tasks")
                    self._instances.append(model)
                if self.observe_model is not None:
                    model = self.observe_model(model, task)
                check = task_scope_check(task, verify=verify)

                def approve(preview):
                    verify()
                    decision = self.approval_handler(task, preview) if self.approval_handler else None
                    verify()
                    operation = preview["operation"]
                    tool = {"apply_patch": "propose_patch", "run_tests": "run_tests"}.get(operation["action"])
                    if not check(tool, operation["arguments"]["request"]):
                        raise ValueError("approval exceeds current task scope")
                    return decision

                # Skill catalogs are workspace-wide; task-scoped agents cannot load them.
                registry.skills = None
                runner = ChatRunner(model=model, workspace=task.workspace, spec=task.role.budget,
                                    tool_registry=registry, approval_handler=approve, on_event=measured)
                runner.messages.append({"role": "system", "content": "Task contract (no authority to expand scope):\n" + json.dumps(task.export(), ensure_ascii=False)})
                binding = registry.bind_cancellation(self._stopped)
                with binding, registry.restrict_tools(task.role.tools, check):
                    if gate is not None:
                        registry.begin_run()
                    # Prefix prevents a task goal being interpreted as a user slash command.
                    turn = runner.ask("Complete this scoped subtask:\n" + task.goal, cancelled=self._stopped,
                                      checkpoint=verify)
                verify()
                eligible = turn.status in {"completed", "incomplete"} and turn.error_code is None
                accepted = eligible and self.accept_result(task, turn) is True
                verify()
                status = "completed" if accepted else "awaiting_approval" if turn.status == "awaiting_approval" else "failed"
                result = self._result(task, status, turn)
                if accepted and task.write_paths and self.checkpoint_candidate is not None:
                    before = capture_snapshot(task.workspace, list(task.read_paths)).fingerprint
                    candidate = self.checkpoint_candidate(task, turn)
                    bound = replace(task, candidate_commit=candidate)
                    if candidate is None:
                        raise ValueError("checkpoint did not return a candidate commit")
                    self._verify(bound)
                    verify_worktree(bound, self.workspace, clean=True, allowed_changes=task.write_paths)
                    if capture_snapshot(task.workspace, list(task.read_paths)).fingerprint != before:
                        raise ValueError("checkpoint changed task files")
                    result["candidate_commit"] = candidate
                elif accepted and task.candidate_commit is not None:
                    result["candidate_commit"] = task.candidate_commit
                if accepted:
                    result["snapshot_sha256"] = capture_snapshot(task.workspace, list(task.read_paths)).fingerprint
                return result
        except Exception:
            result = self._result(task, "cancelled" if self._stopped() else "failed", turn,
                                  error="task_dispatch_failed")
            if turn is None:
                result["metrics"] = turn_metrics(progress, unknown=True)
            return result
        finally:
            if gate is not None:
                gate.close()

    @staticmethod
    def _result(task, status, turn=None, error=None):
        return redact_value({"task": task.export(), "status": status,
                             "result_contract": task.output_contract,
                             "turn_status": turn.status if turn else None,
                             "answer": turn.answer if turn else None,
                             "error_code": error or (turn.error_code if turn else None),
                             "completion_report": turn.completion_report if turn else None,
                             "candidate_commit": None,
                             "snapshot_sha256": None,
                             "metrics": turn_metrics(turn, unknown=turn is None and status != "pending"),
                             "usage": {name: getattr(turn, name) if turn else 0
                                       for name in ("model_calls", "tool_calls", "output_chars", "repair_attempts")},
                             "usage_known": turn is not None or status == "pending"})

    def resume(self, state, *, parent_task_id, execute_command, accept_recovered):
        """Renew plan approval and continue only durably unstarted tasks.

        Started tasks with no final record become interrupted; their side effects
        and reserved budgets are never replayed or refunded.
        """
        restored = self.restore_state(state)
        tasks = [TaskSpec.restore(record["task"]) for record in restored["tasks"].values()]
        if not callable(accept_recovered):
            raise ValueError("recovery requires trusted host evidence acceptance")
        return self.run(tasks, parent_task_id=parent_task_id, execute_command=execute_command,
                        _restored=restored, _accept_recovered=accept_recovered)

    def run(self, tasks, *, parent_task_id, execute_command, _restored=None, _accept_recovered=None):
        if self._used:
            raise ValueError("batch cannot be replayed; create and approve a new batch")
        self._used = True
        self.plan.approved_document(execute_command, workspace=self.workspace, spec=self.host_budget)
        entry = deepcopy(self.plan.versions[-1])
        validate_tasks(tasks, parent_task_id=parent_task_id, plan_entry=entry, workspace=self.workspace,
                       host_budget=self.host_budget,
                       manifests=[{"name": name, "allowed_in_subagent": True}
                                  for name in (*READ_TOOLS, "propose_patch", "run_tests")])
        registries = {}
        try:
            for task in tasks:
                if _restored is not None and _restored["tasks"][task.task_id]["status"] != "pending":
                    continue
                registry = self.registry_factory(task)
                if any(registry is item for item in self._instances):
                    raise ValueError("registry instance reused across tasks")
                self._instances.append(registry)
                registries[task.task_id] = registry
                if resolve_workspace_root(registry.workspace_root) != resolve_workspace_root(task.workspace):
                    raise ValueError("registry workspace differs from task")
                gate = getattr(registry, "gate", None)
                if gate is not None and resolve_workspace_root(gate.workspace) != resolve_workspace_root(task.workspace):
                    raise ValueError("gate workspace differs from task")
                current = {item["name"] for item in registry.manifests() if item["allowed_in_subagent"]}
                if set(task.role.tools) - current:
                    raise ValueError("task tool disabled or not approved for subagents")
            # Reserve the entire batch before dispatch. No retry resets these budgets.
            self.records = deepcopy(_restored["tasks"]) if _restored is not None else {task.task_id: self._result(task, "pending") for task in tasks}
            self.plan.phase = "executing"
            if _restored is not None:
                for task in tasks:
                    record = self.records[task.task_id]
                    if record["status"] != "completed":
                        continue
                    candidate = record["candidate_commit"]
                    bound = replace(task, candidate_commit=candidate) if candidate else task
                    try:
                        if any(self.records[name]["status"] != "completed" for name in task.depends_on):
                            raise ValueError("recovered dependency not accepted")
                        if task.candidate_from is not None and candidate != self.records[task.candidate_from]["candidate_commit"]:
                            raise ValueError("recovered candidate binding mismatch")
                        self._verify(bound)
                        verify_worktree(bound, self.workspace, clean=True)
                        if record["snapshot_sha256"] != capture_snapshot(task.workspace, list(task.read_paths)).fingerprint:
                            raise ValueError("recovered task snapshot changed")
                        if not record["usage_known"] or _accept_recovered is None or _accept_recovered(task, deepcopy(record)) is not True:
                            raise ValueError("recovered evidence rejected")
                        self._verify(bound)
                        verify_worktree(bound, self.workspace, clean=True)
                        if record["snapshot_sha256"] != capture_snapshot(task.workspace, list(task.read_paths)).fingerprint:
                            raise ValueError("recovered evidence changed during acceptance")
                    except Exception:
                        record["status"] = "failed"
                        record["error_code"] = "recovered_evidence_rejected"
            self._save()
            pending = [task for task in tasks if self.records[task.task_id]["status"] == "pending"]
            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="codeatlas-task")
            try:
                active: dict[Future, tuple[str, Path]] = {}
                while pending or active:
                    for task in list(pending):
                        dependencies = [self.records[name]["status"] for name in task.depends_on]
                        if self._stopped() or any(value in {"failed", "cancelled", "blocked", "awaiting_approval", "interrupted"} for value in dependencies):
                            self.records[task.task_id] = self._result(task, "cancelled" if self._stopped() else "blocked")
                            pending.remove(task)
                            self._save()
                        elif len(active) < 2 and all(value == "completed" for value in dependencies):
                            if task.candidate_from is not None:
                                candidate = self.records[task.candidate_from]["candidate_commit"]
                                if candidate is None or (task.candidate_commit is not None and task.candidate_commit != candidate):
                                    self.records[task.task_id] = self._result(task, "blocked", error="candidate_handoff_missing_or_mismatched")
                                    pending.remove(task)
                                    self._save()
                                    continue
                                task = replace(task, candidate_commit=candidate)
                            root = resolve_workspace_root(task.workspace)
                            if any(root.is_relative_to(other) or other.is_relative_to(root) for _, other in active.values()):
                                continue
                            self.records[task.task_id] = self._result(task, "running")
                            self._save()
                            active[pool.submit(copy_context().run, self._run_one, task, registries[task.task_id])] = (task.task_id, root)
                            pending = [item for item in pending if item.task_id != task.task_id]
                    if not active:
                        if pending:
                            raise ValueError("unschedulable task batch")
                        break
                    done, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        result = future.result()
                        identifier, _ = active[future]
                        self.records[identifier] = result
                        active.pop(future)
                        self._save()
            except BaseException:
                self.cancel()
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
        except BaseException:
            self.cancel()
            raise
        finally:
            for registry in registries.values():
                gate = getattr(registry, "gate", None)
                if gate is not None:
                    gate.close()
            if self.plan.phase == "executing":
                self.plan.phase = "review"
        self._save()
        return self.export()
