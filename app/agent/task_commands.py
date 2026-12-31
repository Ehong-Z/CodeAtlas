"""User-only task commands shared by terminal frontends."""

import json
import queue
import threading
import time
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import asdict, replace
from copy import deepcopy
from uuid import uuid4

from app.agent.chat import ChatTurn, create_chat_gate
from app.agent.scheduler import TaskScheduler
from app.agent.tasks import TaskSpec, validate_tasks
from app.agent.task_metrics import batch_statistics
from app.models.redaction import redact_value
from app.tools.chat import ChatToolRegistry
from app.core.recovery_budget import RecoveryBudget


class TaskCommands:
    def __init__(self, runner, conversation, *, config, backend, model_factory,
                 approve, cancelled=None, on_state=None, recovery_budget=None):
        self.runner, self.conversation = runner, conversation
        self.config, self.backend = config, backend
        self.model_factory, self.approve = model_factory, approve
        host_cancelled = cancelled or (lambda: False)
        self._cancelled = threading.Event()
        self.cancelled = lambda: self._cancelled.is_set() or host_cancelled()
        self.on_state = on_state
        self._approval_lock = threading.Lock()
        self._task_stores = []
        self._foreground = None
        self._approval_samples = []
        self.recovery_budget = recovery_budget

    def accept_saved_delivery(self, task_id, *, source_payload, candidate_commit, snapshot_sha256, archive):
        """Accept a durable coding turn without replaying its expired approval."""
        from app.agent.worktree import verify_worktree
        from app.agent.records import _summary
        from app.core.workspace_lock import workspace_write_scope
        from app.execution.snapshot import capture_snapshot
        store = self.conversation.store
        if store is None or self.conversation.session_id is None:
            raise ValueError("Saved delivery acceptance requires a persisted session.")
        if not callable(archive) or not isinstance(source_payload, dict):
            raise ValueError("A trusted durable archive and source payload are required.")
        source_payload = deepcopy(source_payload)
        source_digest = _summary(source_payload)["sha256"]
        with workspace_write_scope(self.runner.workspace) as lease, lease._mutex:
            saved = store.read_session(self.conversation.session_id)
            original = saved["session"].get("task_batch")
            state = TaskScheduler.restore_state(original)
            if state != TaskScheduler.restore_state(self.runner.task_batch):
                raise ValueError("Task state changed; reload the session.")
            record = state["tasks"].get(task_id)
            if record is None or record["status"] != "interrupted":
                raise ValueError("Only interrupted coding deliveries may be accepted.")
            task = TaskSpec.restore(record["task"])
            if task.role.name != "code" or not task.write_paths or "run_tests" in task.role.tools:
                raise ValueError("Saved delivery acceptance is limited to coding tasks without tests.")
            if any(state["tasks"][name]["status"] != "completed" for name in task.depends_on):
                raise ValueError("Coding dependencies are not completed.")
            matches = [event for event in saved["events"]
                       if event.get("payload_sha256") == source_digest]
            if len(matches) != 1:
                raise ValueError("A unique durable delivery preview is required.")
            if source_payload.get("type") != "task_approval_requested":
                raise ValueError("Source must be a delivery approval request.")
            source = source_payload["preview"]
            source_operation_id = source["operation"]["operation_id"]
            if source["operation"].get("action") != "accept_task_result" or source.get("task") != task.export():
                raise ValueError("Saved delivery task binding mismatch.")
            turn = ChatTurn(**source["evidence"])
            if turn.status not in {"completed", "incomplete"} or turn.error_code is not None:
                raise ValueError("Failed or pending turns cannot be accepted as saved deliveries.")
            bound = replace(task, candidate_commit=candidate_commit)
            entry = self.runner.plan.versions[-1]
            if (task.plan_version, task.plan_digest) != (entry["version"], entry["digest"]):
                raise ValueError("Saved delivery plan binding mismatch.")
            with workspace_write_scope(task.workspace) as task_lease, task_lease._mutex:
                def verify():
                    current = store.read_session(self.conversation.session_id)["session"]
                    if current.get("task_batch") != original or current.get("plan") != saved["session"].get("plan"):
                        raise ValueError("Saved session changed during acceptance.")
                    verify_worktree(bound, self.runner.workspace, clean=True, allowed_changes=task.write_paths)
                    if capture_snapshot(task.workspace, list(task.read_paths)).fingerprint != snapshot_sha256:
                        raise ValueError("Saved delivery snapshot changed.")

                verify()
                started = time.monotonic()
                if not self._approve({"operation": {"action": "accept_saved_coding_delivery"},
                                      "source_operation_id": source_operation_id, "task": bound.export(),
                                      "evidence": source["evidence"], "snapshot_sha256": snapshot_sha256,
                                      "original_record": original["tasks"][task_id],
                                      "notice": "Accept coding delivery only; preserve the original turn and unknown costs. No model, test, or execution authorization is restored."}):
                    raise ValueError("Saved delivery not approved.")
                if time.monotonic() - started >= 300:
                    raise ValueError("Saved delivery approval expired.")
                verify()
                accepted = TaskScheduler._result(task, "completed", turn)
                accepted.update(candidate_commit=candidate_commit, snapshot_sha256=snapshot_sha256)
                state["tasks"][task_id] = accepted
                TaskScheduler.restore_state(state, interrupted=False)
                archive_record = {"source_event_id": matches[0]["event_id"],
                    "source_payload_sha256": source_digest, "source_payload": source_payload,
                    "original_record": original["tasks"][task_id], "accepted_record": accepted}
                if archive(deepcopy(archive_record)) is not True:
                    raise ValueError("Durable original evidence archive was not confirmed.")
                verify()
                self.conversation.append_event({"type": "saved_coding_delivery_accepted",
                    "source_operation_id": source_operation_id, "original_record": original["tasks"][task_id],
                    "accepted_record": accepted})
                self._save(state)
                self.runner.task_batch = state
                return deepcopy(accepted)

    def prepare_recovery(self, source_task_id):
        """Create independent evidence, never reuse a source execution grant."""
        from app.agent.conversation import ChatConversation
        from app.agent.plan import PlanState
        from app.agent.recovery_attempt import RecoveryAttempt
        from app.agent.worktree import verify_worktree
        from app.execution.snapshot import capture_snapshot
        if self.conversation.store is None or self.conversation.session_id is None:
            raise ValueError("Recovery attempts require a persisted session.")
        persisted = self.conversation.store.read_session(self.conversation.session_id)["session"]
        if persisted.get("task_batch") != self.runner.task_batch:
            # Restoring converts running into interrupted, but never edits stored evidence.
            if TaskScheduler.restore_state(persisted.get("task_batch")) != self.runner.task_batch:
                raise ValueError("The source batch changed; reload the session.")
        state = TaskScheduler.restore_state(persisted.get("task_batch"))
        if source_task_id not in state["tasks"]:
            raise ValueError("Source task not found.")
        record = state["tasks"][source_task_id]
        identifier = str(uuid4())
        attempt = RecoveryAttempt.prepare(record, source_session_id=self.conversation.session_id,
                                          attempt_session_id=identifier)
        task = TaskSpec.restore(record["task"])
        verify_worktree(task, self.runner.workspace, clean=True)
        if capture_snapshot(task.workspace, list(task.read_paths)).fingerprint != attempt.source_snapshot_sha256:
            raise ValueError("The source path snapshot changed.")
        source_plan = PlanState(persisted.get("plan"))
        if not source_plan.versions or (task.plan_version, task.plan_digest) != (
                source_plan.versions[-1]["version"], source_plan.versions[-1]["digest"]):
            raise ValueError("Source plan binding mismatch.")
        document = deepcopy(source_plan.versions[-1]["document"])
        document.update(goal=task.goal, paths=list(task.read_paths),
                        capabilities=["run_tests"] if "run_tests" in task.role.tools else [],
                        acceptance=list(task.acceptance), budget=asdict(task.role.budget))
        # Include provenance in the plan digest visible to the approving human.
        document["risks"] = [f"New read-only attempt for {attempt.source_session_id}/{task.task_id}; "
                             "original usage is unknown and its reservation is retained."]
        new = ChatConversation(store=self.conversation.store, workspace=self.conversation.workspace)
        # SessionRecord owns identity creation; bind metadata only to that identity.
        attempt = replace(attempt, attempt_id=new.session_id)
        new.plan.publish(json.dumps(document), reason="explicit read-only recovery attempt",
                         workspace=self.runner.workspace, spec=self.runner.spec)
        entry = new.plan.versions[-1]
        fresh = replace(task, task_id=str(uuid4()), parent_task_id=new.session_id,
                        depends_on=(), candidate_from=None, plan_version=entry["version"],
                        plan_digest=entry["digest"])
        new.recovery_attempt = attempt.export()
        new.save_task_batch({"contract": "codeatlas-task-batch/v1", "tasks": {
            fresh.task_id: TaskScheduler._result(fresh, "pending")}})
        return {"session_id": new.session_id, "recovery_attempt": attempt.export(),
                "plan": new.plan.export(), "notice": "The new session requires fresh approval of the plan, tests, and results; the original task and reservations remain unchanged."}

    def _verify_recovery(self):
        from app.agent.recovery_attempt import RecoveryAttempt
        from app.agent.worktree import verify_worktree
        from app.execution.snapshot import capture_snapshot
        attempt = RecoveryAttempt.restore(self.conversation.recovery_attempt)
        if attempt.attempt_id != self.conversation.session_id or self.conversation.store is None:
            raise ValueError("Invalid recovery attempt identity.")
        source = self.conversation.store.read_session(attempt.source_session_id)["session"]
        state = TaskScheduler.restore_state(source.get("task_batch"))
        record = state["tasks"].get(attempt.source_task_id)
        checked = RecoveryAttempt.prepare(record, source_session_id=attempt.source_session_id,
                                          attempt_session_id=attempt.attempt_id)
        if checked != attempt:
            raise ValueError("Source evidence changed.")
        original = TaskSpec.restore(record["task"])
        current = TaskScheduler.restore_state(self.runner.task_batch)
        if len(current["tasks"]) != 1:
            raise ValueError("A recovery attempt may contain only one task.")
        task = TaskSpec.restore(next(iter(current["tasks"].values()))["task"])
        expected = replace(original, task_id=task.task_id, parent_task_id=attempt.attempt_id,
                           depends_on=(), candidate_from=None, plan_version=task.plan_version,
                           plan_digest=task.plan_digest)
        if task != expected or task.task_id == original.task_id:
            raise ValueError("Recovery task scope or identity changed.")
        verify_worktree(task, self.runner.workspace, clean=True)
        if capture_snapshot(task.workspace, list(task.read_paths)).fingerprint != attempt.source_snapshot_sha256:
            raise ValueError("Recovery path snapshot changed.")
        return attempt, task

    def _authorize_recovery(self, payload):
        attempt, task = self._verify_recovery()
        if self.conversation.store.read_session(attempt.attempt_id)["session"].get("recovery_claimed"):
            raise ValueError("The recovery attempt is consumed; retain the evidence and prepare a new attempt.")
        self.runner.plan.approved_document("execute " + payload, workspace=self.runner.workspace, spec=self.runner.spec)
        if not callable(self.recovery_budget):
            raise ValueError("The host has not provided shared budget authorization and an additional reservation; recovery execution is denied.")
        budget_preview = self.recovery_budget.preview(attempt.export(), task.export()) if isinstance(self.recovery_budget, RecoveryBudget) else None
        started = time.monotonic()
        if not self._approve({"operation": {"action": "authorize_recovery_attempt"},
                              "recovery_attempt": attempt.export(),
                              "plan": self.runner.plan.export(), "task": task.export(),
                              "budget": budget_preview,
                              "notice": "The additional budget counts toward the shared limit; the original reservation for unknown usage is retained."}):
            raise ValueError("Recovery attempt not approved.")
        if time.monotonic() - started >= 300:
            raise ValueError("Recovery authorization expired.")
        self._verify_recovery()
        self.runner.plan.approved_document("execute " + payload, workspace=self.runner.workspace, spec=self.runner.spec)
        # Trusted host must atomically reserve the full new budget, retain unknown
        # source reservations, and reject a previously consumed attempt identity.
        if self.recovery_budget(attempt.export(), task.export()) is not True:
            raise ValueError("Additional shared budget reservation failed.")
        self._verify_recovery()
        self.runner.plan.approved_document("execute " + payload, workspace=self.runner.workspace, spec=self.runner.spec)
        claimed = self.conversation.store.claim_recovery_attempt(attempt.attempt_id)
        self.conversation.revision = claimed["revision"]

    def _confirm(self, preview):
        if self._foreground is None:
            return self.approve(preview)
        done = threading.Event()
        request = {"preview": preview, "decision": None, "done": done}
        self._foreground.put(("approval", request))
        while not done.wait(.1):
            if self.cancelled():
                return None
        return request["decision"]

    def _dispatch(self, **options):
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        result: Future[object] = Future()
        self._foreground = events
        self._cancelled.clear()

        def run():
            try:
                result.set_result(self.runner.run_tasks(None, on_state=lambda state: events.put(("state", state)), **options))
            except BaseException as error:
                result.set_exception(error)

        worker = threading.Thread(target=copy_context().run, args=(run,), name="codeatlas-task-host")
        worker.start()
        try:
            while not result.done() or not events.empty():
                try:
                    kind, value = events.get(timeout=.1)
                except queue.Empty:
                    continue
                if kind == "state":
                    if self.on_state is not None:
                        self.on_state(value)
                else:
                    try:
                        if not self.cancelled():
                            value["decision"] = self.approve(value["preview"])
                    finally:
                        value["done"].set()
            return result.result()
        finally:
            self._cancelled.set()
            worker.join()
            self._foreground = None

    def _approve(self, preview):
        with self._approval_lock:
            if self.cancelled():
                return False
            preview = redact_value(preview)
            operation = preview.setdefault("operation", {})
            operation.setdefault("operation_id", str(uuid4()))
            operation.setdefault("workspace", preview.get("workspace", str(self.runner.workspace)))
            operation.setdefault("action", preview.get("action", "task_operation"))
            self.conversation.append_event({"type": "task_approval_requested", "preview": preview,
                                            "telemetry_version": 1, "operation_id": operation["operation_id"]})
            started = time.monotonic()
            decision = self._confirm(preview)
            elapsed = round((time.monotonic() - started) * 1000, 3)
            self._approval_samples.append(elapsed)
            self.conversation.append_event({"type": "task_approval_decided",
                                            "telemetry_version": 1,
                                            "approval_wait_ms": elapsed,
                                            "operation_id": operation["operation_id"],
                                            "decision": "approved" if decision is True else "pending" if decision is None else "denied"})
            return decision is True and not self.cancelled()

    def _accept(self, task, evidence, action):
        return self._approve({"operation": {"action": action, "workspace": task.workspace},
                              "task": task.export(), "evidence": evidence,
                              "effects": {"workspace_modified": False},
                              "notice": "Manually verify acceptance criteria, model conclusions, and test receipts; model text is not evidence of success."})

    def _registry(self, task):
        store = None
        if self.conversation.store is not None:
            store = self.conversation.task_operation_store(task.workspace)
            self._task_stores.append(store)
        gate = create_chat_gate(task.workspace, self.backend, actor="local-cli-user",
                                run_id=str(uuid4()), store=store,
                                cancelled=self.cancelled)
        try:
            if store is not None:
                self.conversation.link_task_operation_session(store, gate.approvals.session_id)
            return ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars,
                                    enabled_tools=self.config.enabled_tools)
        except BaseException:
            gate.close()
            raise

    def _model(self, name):
        if self.conversation.recovery_attempt is not None:
            attempt, task = self._verify_recovery()
        if name != self.config.model_name:
            raise ValueError("Subtasks may use only the configured model; switching models requires a new plan and tasks.")
        model = self.model_factory()
        if self.conversation.recovery_attempt is not None and isinstance(self.recovery_budget, RecoveryBudget):
            return self.recovery_budget.wrap(model, attempt.export(), task.export())
        return model

    def _save(self, state):
        self.conversation.save_task_batch(state)
        if self.on_state is not None:
            self.on_state(state)

    def handle(self, prompt):
        command, _, argument = prompt.strip().partition(" ")
        if command != "/tasks":
            return None
        action, _, payload = argument.strip().partition(" ")
        try:
            if action == "recover" and payload and len(payload.split()) == 1:
                return ChatTurn(status="incomplete", answer=json.dumps(self.prepare_recovery(payload), ensure_ascii=False, indent=2))
            if action in {"", "show"} and not payload:
                return self._report()
            if action == "stats":
                state = TaskScheduler.restore_state(self.runner.task_batch)
                statistics = batch_statistics(state, json.loads(payload) if payload else None)
                waits = self._approval_samples
                if self.conversation.store is not None:
                    events = self.conversation.store.read_session(self.conversation.session_id)["events"]
                    waits = [event["approval_wait_ms"] for event in events
                             if event.get("type") == "task_approval_decided" and "approval_wait_ms" in event]
                statistics["host_approvals"] = {"recorded_decisions": len(waits), "wait_ms": sum(waits)}
                if self.conversation.recovery_attempt is not None:
                    attempt = self.conversation.recovery_attempt
                    source = self.conversation.store.read_session(attempt["source_session_id"])["session"]
                    source_state = TaskScheduler.restore_state(source["task_batch"])
                    statistics["recovery_attempt"] = deepcopy(attempt)
                    statistics["source_statistics"] = batch_statistics(source_state, json.loads(payload) if payload else None)
                    statistics["notice"] = "Statistics cover only the new attempt; source usage is listed separately without summing or releasing reservations for unknown costs."
                return ChatTurn(status="completed", answer=json.dumps(statistics, ensure_ascii=False, indent=2))
            if action == "create" and payload:
                self._create(payload)
                return self._report()
            if action == "cancel" and not payload:
                state = TaskScheduler.restore_state(self.runner.task_batch)
                for record in state["tasks"].values():
                    if record["status"] == "pending":
                        record["status"] = "cancelled"
                self._save(state)
                self.runner.task_batch = state
                return self._report()
            if action in {"run", "resume"} and payload:
                state = TaskScheduler.restore_state(self.runner.task_batch)
                tasks = [TaskSpec.restore(record["task"]) for record in state["tasks"].values()]
                if not tasks:
                    raise ValueError("No subtasks.")
                if action == "run" and any(record["status"] != "pending" for record in state["tasks"].values()):
                    raise ValueError("Execution records already exist; use /tasks resume without rerunning started tasks.")
                if any(task.role.model != self.config.model_name for task in tasks):
                    raise ValueError("The task model does not match the current configuration.")
                if self.conversation.recovery_attempt is not None:
                    if any(record["status"] != "pending" for record in state["tasks"].values()):
                        raise ValueError("The recovery attempt has started; retain the evidence and prepare a separate new attempt.")
                    self._authorize_recovery(payload)
                self._dispatch(resume=True, parent_task_id=tasks[0].parent_task_id,
                    execute_command="execute " + payload, model_factory=self._model,
                    registry_factory=self._registry,
                    accept_result=lambda task, turn: self._accept(task, asdict(turn), "accept_task_result"),
                    accept_recovered=lambda task, record: self._accept(task, record, "accept_recovered_task"),
                    approval_handler=lambda task, preview: self._approve({**preview, "task_id": task.task_id}),
                    candidate_approval=self._approve, cancelled=self.cancelled)
                result = self._report()
                if result.status != "completed":
                    result.error_code = "tasks_not_completed"
                return result
            raise ValueError("Usage: /tasks show | stats [pricing JSON] | create <TaskSpec JSON array> | recover <source task ID> | run <version> <digest> | resume <version> <digest> | cancel")
        except (ValueError, OSError, TypeError) as error:
            return ChatTurn(status="incomplete", answer=str(error), error_code="invalid_tasks")
        finally:
            for store in self._task_stores:
                store.close()
            self._task_stores.clear()

    def _create(self, payload):
        if self.runner.task_batch is not None:
            raise ValueError("This session already has a batch; retain the evidence and start a new session for the next batch.")
        if len(payload) > 2 * 1024 * 1024:
            raise ValueError("Task description size limit exceeded.")
        values = json.loads(payload)
        if not isinstance(values, list) or not 1 <= len(values) <= 32:
            raise ValueError("Tasks must be a JSON array containing 1-32 items.")
        tasks = [TaskSpec.restore(value) for value in values]
        if not self.runner.plan.versions or self.runner.plan.phase not in {"awaiting_approval", "review"}:
            raise ValueError("Publish a complete plan with /plan first.")
        if any(task.role.model != self.config.model_name for task in tasks):
            raise ValueError("The task model does not match the current configuration.")
        gate = create_chat_gate(self.runner.workspace, self.backend, actor="local-cli-user",
                                run_id=str(uuid4()), cancelled=self.cancelled)
        try:
            registry = ChatToolRegistry(gate, enabled_tools=self.config.enabled_tools)
            validate_tasks(tasks, parent_task_id=tasks[0].parent_task_id,
                           plan_entry=self.runner.plan.versions[-1], workspace=self.runner.workspace,
                           host_budget=self.runner.spec, manifests=registry.manifests())
        finally:
            gate.close()
        state = {"contract": "codeatlas-task-batch/v1", "tasks": {
            task.task_id: TaskScheduler._result(task, "pending") for task in tasks}}
        self._save(state)
        self.runner.task_batch = state

    def _report(self):
        state = self.runner.task_batch
        if state is None:
            return ChatTurn(status="incomplete", answer="No subtasks yet. Use /tasks create <TaskSpec JSON array>.")
        state = TaskScheduler.restore_state(state)
        statuses = [record["status"] for record in state["tasks"].values()]
        report = dict(state)
        if self.conversation.recovery_attempt is not None:
            report["recovery_attempt"] = deepcopy(self.conversation.recovery_attempt)
        if self.conversation.store is not None:
            records = self.conversation.store.read_session(self.conversation.session_id)
            report["operation_sessions"] = [{**event["task_operation"],
                "state_directory": str(self.conversation.task_operation_directory(event["task_operation"]["workspace"]))}
                for event in records["events"] if "task_operation" in event]
        return ChatTurn(status="completed" if statuses and all(value == "completed" for value in statuses) else "incomplete",
                        answer=json.dumps(redact_value(report), ensure_ascii=False, indent=2))
