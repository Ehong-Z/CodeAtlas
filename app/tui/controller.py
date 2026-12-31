"""Single-owner runtime bridge. No printing, terminal access or implicit approval."""
import copy
import queue
import threading
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4

from app.core.model_settings import same_model_identity
from app.core.recovery_budget import recovery_budget_for
from contextlib import ExitStack
from app.core.workspace_lock import workspace_write_scope
from app.agent.persistence import PersistenceError
from app.agent.recovery import RecoveryManager
from app.agent.spec import AgentSpec
from app.agent.chat import ChatRunner, create_chat_gate
from app.agent.conversation import ChatConversation
from app.agent.memory import MemoryStore, memory_command
from app.agent.skills import skills_command
from app.models.redaction import redact_value, redaction_secrets
from app.tools.chat import ChatToolRegistry
from app.tui.inspection import InspectionService
from app.tui.text import safe_text
from app.agent.usage import ObservedModel, checked_observation
from app.tui.task_evidence import observe_changes, change_report, test_report


class TuiController:
    def __init__(self, workspace, config, backend, *, store=None, model_factory=None, notify=None, model_settings=None):
        self.workspace, self.config, self.backend = workspace, config, backend
        self.store, self.model_factory, self.notify = store, model_factory, notify
        self.model_settings = model_settings
        self.events: queue.Queue[dict[str, object]] = queue.Queue()
        self.jobs: queue.Queue[tuple[str, str | tuple[str, ...] | None]] = queue.Queue()
        self.active, self.cancelled, self.stopped = threading.Event(), threading.Event(), threading.Event()
        self._closing = threading.Event()
        self._condition = threading.Condition()
        self._preview, self._decision = None, None
        self._denial_reason = ""
        self._thread = None
        self._conversation: ChatConversation | None = None
        self._runner: ChatRunner | None = None
        self._blocked = False
        self._block_reason = ""
        self._last_status = "incomplete"
        self._operation_session_id = None
        self._active_kind = ""
        self._active_tasks = False
        self._task_id = None
        self._changes_before = None
        self._completion_report = None
        self._usage_records = []
        self._pending: list[dict[str, str]] = []
        self._queue_paused = ""
        self.inspection = InspectionService(workspace, config=config, store=store, backend=backend, cancelled=self.cancelled.is_set)

    def _emit(self, event):
        with redaction_secrets(*(self.model_settings.secrets if self.model_settings is not None else ())):
            self.events.put(copy.deepcopy(redact_value(event)))
        if self.notify:
            self.notify()

    def configure_model(self, config, model_factory):
        with self._condition:
            if self.active.is_set() or self._preview is not None or self._closing.is_set():
                raise ValueError("Cannot switch model during execution.")
            if self._conversation is not None and (not same_model_identity(self.config, config) or self.config.model_name != config.model_name):
                for message in self._conversation.messages:
                    message.pop("provider_state", None)
            self.config, self.model_factory = config, model_factory
            self.inspection.config = config
            self._runner = None

    def update_model(self, payload):
        with self._condition:
            if self.model_settings is None or self.active.is_set() or self._preview is not None or self._closing.is_set():
                raise ValueError("Cannot switch model during execution.")
            message = self.model_settings.update(payload)
            self.configure_model(self.model_settings.config, self.model_settings.build_model)
            return message

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="codeatlas-runtime", daemon=False)
            self._thread.start()

    def drain(self):
        result = []
        while True:
            try:
                result.append(self.events.get_nowait())
            except queue.Empty:
                return result

    def _enqueue(self, kind, value=None):
        with self._condition:
            if self.active.is_set() or self._closing.is_set() or self.stopped.is_set():
                return False
            if kind in {"new", "resume"} and self._pending:
                self._emit({"type": "notice", "message": "Send or remove pending messages in /queue first."})
                return False
            self.active.set()
            self._active_kind = kind
            if kind == "ask":
                self._queue_paused = ""
            self.cancelled.clear()
            self.jobs.put((kind, value))
            return True

    def submit(self, prompt):
        with self._condition:
            if isinstance(prompt, str) and prompt.strip() == "/tasks cancel" and self.active.is_set() and self._active_tasks:
                self.cancel()
                return True
            if not isinstance(prompt, str) or not prompt.strip() or self._blocked or self._closing.is_set() or self.stopped.is_set():
                return False
            prompt = prompt.strip()
            if self.active.is_set() or self._pending:
                if prompt.startswith("/") or self.active.is_set() and self._active_kind != "ask":
                    return False
                if len(self._pending) >= 20 or sum(len(item["text"]) for item in self._pending) + len(prompt) > 64000:
                    self._emit({"type": "notice", "message": "Queue full: max 20 messages / 64,000 chars; draft preserved."})
                    return False
                self._pending.append({"id": str(uuid4()), "text": prompt})
                self._emit_queue()
                return True
            return self._enqueue("ask", prompt)

    def queued_messages(self):
        with self._condition:
            return copy.deepcopy(self._pending)

    def _emit_queue(self):
        self._emit({"type": "queue_updated", "messages": self._pending, "paused": self._queue_paused})

    def take_queued(self, identifier):
        with self._condition:
            for index, item in enumerate(self._pending):
                if item["id"] == identifier:
                    self._pending.pop(index)
                    self._emit_queue()
                    return item["text"]
            return None

    def continue_queue(self):
        with self._condition:
            if not self._pending or self._blocked or self.active.is_set() or self._preview is not None or self._closing.is_set() or self.stopped.is_set():
                return False
            message = self._pending[0]
            if not self._enqueue("ask", (message["id"],)):
                return False
            self._queue_paused = ""
            self._emit_queue()
            return True

    def request_view(self, name, argument=""):
        return self._enqueue("inspect", (name, argument))

    def new_session(self):
        with self._condition:
            return False if self._blocked and self._block_reason not in {"history_budget_exhausted", "cleanup_completed"} else self._enqueue("new")

    def resume(self, session_id):
        with self._condition:
            if self._blocked and self._last_status == "unknown":
                return False
            if self._blocked and self._last_status == "conflict" and session_id != getattr(self._conversation, "session_id", None):
                return False
            return self._enqueue("resume", session_id)

    def reconcile(self, session_id, operation_id):
        return self._enqueue("reconcile", (session_id, operation_id))

    def cleanup_container(self, session_id, operation_id, confirmation=""):
        return self._enqueue("cleanup_container", (session_id, operation_id, confirmation))

    def _cleanup_container(self, session_id, operation_id, confirmation):
        if self.store is None:
            raise ValueError("Container cleanup requires the original operation state directory.")
        manager = RecoveryManager(self.store)
        result = manager.cleanup_orphan(session_id, operation_id, self.backend, confirmation) if confirmation else manager.preview_cleanup(session_id, operation_id, self.backend)
        self._emit({"type": "view_loaded", "key": f"container-cleanup:{session_id} {operation_id}", "data": {**result, "session_id": session_id, "operation_id": operation_id}})
        self._retain_unknown_after_cleanup(result)

    def _retain_unknown_after_cleanup(self, result):
        if result.get("status") == "abandoned" and result.get("cleanup_confirmed") is True and result.get("requires_reconciliation") is False:
            self._blocked = True
            self._block_reason = "cleanup_completed"
            self._last_status = "unknown"
            self._emit({"type": "notice", "message": "Container cleanup confirmed; original outcome unknown. /new starts a session; new operations need approval."})

    def apply_conflict_draft(self, path, side):
        return False if self._blocked else self._enqueue("conflict_draft", (path, side))

    def answer_approval(self, text):
        with self._condition:
            if self._preview is None or self._decision is not None:
                return False
            identifier = self._preview.get("operation", {}).get("operation_id")
            if not identifier or text != f"approve {identifier}":
                return False
            self._decision = True
            self._condition.notify_all()
            return True

    def deny_approval(self, reason=""):
        with self._condition:
            if self._preview is None or self._decision is not None or not isinstance(reason, str) or len(reason) > 2000:
                return False
            with redaction_secrets(*(self.model_settings.secrets if self.model_settings is not None else ())):
                self._denial_reason = safe_text(reason).strip()
            self._decision = False
            self._condition.notify_all()
            return True

    def cancel(self):
        with self._condition:
            self.cancelled.set()
            self._queue_paused = "Task cancelled; Ctrl+R to explicitly continue"
            self._emit_queue()
            self._condition.notify_all()

    def shutdown(self, *, wait=False):
        with self._condition:
            self._closing.set()
            self.cancel()
            self.jobs.put(("stop", None))
        if wait and self._thread:
            self._thread.join()

    def _approval(self, preview):
        with self._condition:
            self._preview, self._decision = copy.deepcopy(preview), None
            self._denial_reason = ""
            self._emit({"type": "approval", "preview": preview})
            try:
                while self._decision is None and not self.cancelled.is_set() and not self._closing.is_set():
                    self._condition.wait(.1)
                if self.cancelled.is_set() or self._closing.is_set():
                    raise EOFError("cancelled")
                response = {"type": "approval_response", "operation_id": preview.get("operation", {}).get("operation_id"),
                            "decision": "approved" if self._decision is True else "denied", "reason": self._denial_reason}
                self._emit(response)
                return self._decision
            finally:
                self._preview = None
                self._emit({"type": "approval_closed"})

    def _initialize(self, session_id=None):
        conversation = ChatConversation(store=self.store, workspace=self.workspace, session_id=session_id)
        events, status, last_run, operation_session_id = [], "incomplete", None, None
        if session_id and self.store:
            status = self.store.task_state(session_id)["status"]
            if status == "running":
                status = "incomplete"
            events = self.store.read_events(session_id, limit=1000)["events"]
            finished = self.store.read_events(session_id, limit=1, event_type="run_finished")["events"]
            last_run = finished[-1] if finished else None
            linked = self.store.read_events(session_id, limit=1, event_type="operation_changed")["events"]
            operation_session_id = linked[-1].get("operation_session_id") if linked else None
        self._conversation, self._runner = conversation, None
        self._task_id, self._completion_report, self._changes_before = None, None, None
        self._usage_records = []
        self._last_status, self._operation_session_id = status, operation_session_id
        self._blocked = status in {"unknown", "conflict"}
        self._block_reason = status if self._blocked else ""
        self._emit({"type": "conversation", "session_id": conversation.session_id, "turns": conversation.turns, "messages": conversation.messages,
            "status": status, "last_run": last_run, "operation_session_id": operation_session_id,
            "git_status": self.inspection.git_status(), "session_status": "saved" if self.store is not None else "memory", "backend_status": self.inspection.backend_status(check=self.backend.identity().get("name") == "local")})
        for event in events:
            if event.get("type") not in {"model_delta", "run_finished"}:
                self._emit(event)
        self._emit({"type": "task_batch_changed", "batch": conversation.task_batch})

    def _runner_for_turn(self):
        conversation = cast(ChatConversation, self._conversation)
        if self._runner is None:
            if self.model_factory is None:
                raise ValueError("model_not_configured")
            model = self._observe_model(self.model_factory())
            def on_event(event):
                if event.get("status") in {"unknown", "conflict"}:
                    self._last_status = event["status"]
                conversation.append_event(event)
                self._emit(event)
            self._runner = ChatRunner(model=model, workspace=self.workspace,
                spec=AgentSpec.from_config(self.config),
                on_event=on_event, on_detail=self._emit, approval_handler=self._approval, memory=MemoryStore(self.workspace),
                plan_state=getattr(conversation, "plan", None),
                task_batch=conversation.task_batch, on_task_change=conversation.save_task_batch)
            runner = self._runner
            runner.observe_task_model = self._observe_model
            runner.on_plan_change = lambda: conversation.save(messages=runner.messages, turns=conversation.turns)
            self._runner.restore_history(conversation.messages)
        return self._runner

    def _observe_model(self, model, task=None):
        conversation = cast(ChatConversation, self._conversation)
        identity = {"task_id": self._task_id or "unknown", "agent": task.task_id if task is not None else "main",
                    "model": task.role.model if task is not None else self.config.model_name,
                    "protocol": self.config.model_protocol}
        def emit(event):
            with redaction_secrets(*(self.model_settings.secrets if self.model_settings is not None else ())):
                event = redact_value(event)
            conversation.append_event(event)
            self._usage_records.append(event["usage_observation"])
            self._usage_records = self._usage_records[-2000:]
            self._emit(event)
        return ObservedModel(model, emit, lambda: {**identity, "task_id": self._task_id or "unknown"})

    def _gate(self):
        return create_chat_gate(self.workspace, self.backend, actor="local-cli-user",
                                run_id=str(uuid4()), cancelled=self.cancelled.is_set, store=self.store)

    def _ask(self, prompt):
        self._task_id = str(uuid4())
        self._changes_before = observe_changes(self.inspection)
        self._completion_report = None
        self._emit({"type": "turn_started", "prompt": prompt, "task_id": self._task_id})
        memory_result = skills_command(self.workspace, prompt)
        if memory_result is None:
            memory_result = memory_command(self.workspace, prompt)
        if memory_result is not None:
            self._emit({"type": "turn_completed", "status": "completed", "answer": memory_result,
                        "turns": self._conversation.turns if self._conversation else 0,
                        "session_id": self._conversation.session_id if self._conversation else None})
            return True
        runner = self._runner_for_turn()
        conversation = cast(ChatConversation, self._conversation)
        if prompt.strip().split(maxsplit=1)[0] == "/tasks":
            from app.agent.task_commands import TaskCommands
            self._active_tasks = True
            try:
                turn = TaskCommands(runner, conversation, config=self.config, backend=self.backend,
                    recovery_budget=recovery_budget_for(self.config, conversation),
                    model_factory=self.model_factory, approve=self._approval,
                    cancelled=self.cancelled.is_set,
                    on_state=lambda state: self._emit({"type": "task_batch_changed", "batch": state})).handle(prompt)
            finally:
                self._active_tasks = False
            self._last_status = turn.status
            conversation.save(messages=runner.messages, turns=conversation.turns + 1, status=turn.status)
            self._emit({"type": "turn_completed", "status": turn.status, "answer": turn.answer,
                        "error_code": turn.error_code, "turns": conversation.turns,
                        "session_id": conversation.session_id})
            return turn.error_code is None
        # Save the submitted prompt before making a model request. Runner owns a
        # separate history and appends the same prompt exactly once in ask().
        conversation.save(messages=[*runner.messages, {"role": "user", "content": prompt}], turns=conversation.turns)
        gate = self._gate()
        self._operation_session_id = gate.approvals.session_id
        try:
            conversation.restore_execution_evidence(gate)
            conversation.link_operation_session(gate.approvals.session_id)
            from app.tools.artifacts import ArtifactStore
            with ArtifactStore(self.workspace, gate.policy.context.run_id) as artifacts:
                runner.tool_registry = ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars, artifact_store=artifacts, denial_reason=lambda: self._denial_reason, enabled_tools=self.config.enabled_tools)
                turn = runner.ask(prompt, cancelled=self.cancelled.is_set)
        finally:
            gate.close()
        self._blocked = turn.status in {"unknown", "conflict"}
        self._completion_report = turn.completion_report
        self._last_status = turn.status
        self._block_reason = turn.status if self._blocked else ""
        turns = conversation.turns + 1
        try:
            conversation.save(messages=runner.messages, turns=turns, status=turn.status)
        finally:
            # A failed final write must not hide an already observed execution
            # outcome or the operation session needed to reconcile it.
            self._emit({"type": "turn_completed", "status": turn.status, "error_code": turn.error_code,
                "answer": turn.answer, "turns": turns, "session_id": conversation.session_id,
                "completion_report": turn.completion_report, "operation_session_id": gate.approvals.session_id})
        return turn.status in {"completed", "incomplete"} and not turn.error_code

    def _inspect(self, name, argument):
        key = name + (":" + argument if argument else "")
        if name == "usage":
            import json
            from app.agent.usage import estimate
            pricing = json.loads(argument) if argument else None
            if pricing is not None:
                if not isinstance(pricing, dict) or not isinstance(pricing.get("model"), str) or not isinstance(pricing.get("protocol"), str):
                    raise ValueError("Price JSON requires exact model and protocol")
                estimate({"input_tokens": None}, {key: value for key, value in pricing.items() if key not in {"model", "protocol"}})
            data = {**self._usage_history(), "task_id": self._task_id, "pricing": pricing}
        elif name == "changes":
            data = change_report(self._changes_before, observe_changes(self.inspection), self._completion_report)
        elif name == "tests":
            data = test_report(self.workspace, self._completion_report, cancelled=self.cancelled.is_set)
        elif name == "sessions":
            data = self.inspection.sessions()
        elif name in {"session", "reconciliation"}:
            data = self.inspection.session(argument)
        elif name == "files":
            data = self.inspection.directory(argument or ".")
        elif name == "file":
            data = self.inspection.file(argument)
        elif name == "git":
            section, _, path = (argument or "status").partition(" ")
            if section == "status":
                data = self.inspection.git_status()
            elif section == "diff":
                data = self.inspection.git_diff()
            elif section == "history":
                data = self.inspection.git_history()
            elif section == "conflicts":
                data = self.inspection.conflicts(path or None)
            else:
                raise ValueError("Git: status / diff / history / conflicts [path]")
        elif name == "status":
            data = self.inspection.backend_status(check=argument == "check")
        elif name == "architecture":
            data = self.inspection.import_graph(argument or ".")
        elif name == "activity":
            data = self._activity()
        else:
            raise ValueError("Unknown read-only view")
        self._emit({"type": "view_loaded", "key": key, "data": data})

    def _usage_history(self):
        records = list(self._usage_records)
        truncated = len(records) >= 2000
        if self.store is None:
            return {"records": records, "truncated": True}
        page = self.store.list_sessions_page(limit=200)
        truncated |= page["truncated"]
        remaining = 4000
        for session in page["sessions"]:
            if self.cancelled.is_set() or remaining <= 0:
                truncated = True
                break
            if session.get("policy_version") != "phase6a-v1":
                continue
            events = self.store.read_events(session["session_id"], limit=min(remaining, 1000), event_type="custom")
            truncated |= events["truncated"]
            remaining -= len(events["events"])
            for event in events["events"]:
                if "usage_observation" in event:
                    try:
                        records.append(checked_observation(event["usage_observation"]))
                    except ValueError:
                        truncated = True
        return {"records": records, "truncated": truncated}

    def _activity(self):
        if self.store is None:
            return {"status": "unavailable", "reason": "Persistence disabled; no history", "events": []}
        events: list[dict[str, object]] = []
        seen, truncated = set(), False
        remaining = 1000
        if self.cancelled.is_set():
            return {"status": "cancelled", "events": [], "truncated": True}
        page = self.store.list_sessions_page(limit=200)
        sessions = page["sessions"]
        truncated = page["truncated"]
        for session in sessions:
            if self.cancelled.is_set():
                return {"status": "cancelled", "events": events, "truncated": True}
            if session.get("policy_version") != "phase6a-v1":
                continue
            if remaining <= 0:
                truncated = True
                break
            records = self.store.read_events(session["session_id"], limit=remaining, event_type="run_finished")
            truncated = truncated or records["truncated"]
            remaining -= len(records["events"])
            for event in records["events"]:
                if self.cancelled.is_set():
                    return {"status": "cancelled", "events": events, "truncated": True}
                identifier = event.get("turn_id") or event["event_id"]
                if identifier not in seen:
                    seen.add(identifier)
                    events.append({"turn_id": event.get("turn_id"), "event_id": event["event_id"],
                        "timestamp": datetime.fromtimestamp(event["created_at"], timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                        "status": event.get("status")})
        return {"status": "ok", "events": events, "truncated": truncated, "coverage": "recorded_tasks_only"}

    def _draft(self, path, side):
        conversation = cast(ChatConversation, self._conversation)
        if getattr(getattr(conversation, "plan", None), "phase", "off") != "off":
            self._emit({"type": "turn_completed", "status": "denied", "answer": "In plan mode, propose patches through an approved version; exit plan mode before preparing conflict drafts."})
            return
        draft = self.inspection.conflict_draft(path, side)
        self._emit({"type": "view_loaded", "key": "conflict-draft", "data": draft})
        if draft.get("status") != "draft":
            return
        gate = self._gate()
        self._operation_session_id = gate.approvals.session_id
        try:
            conversation.restore_execution_evidence(gate)
            conversation.link_operation_session(gate.approvals.session_id)
            registry = ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars, denial_reason=lambda: self._denial_reason, enabled_tools=self.config.enabled_tools)
            proposal = registry.execute("propose_patch", draft["patch"])
            try:
                result = registry.resolve_approval(proposal["operation_id"], self._approval) if proposal.get("status") == "awaiting_approval" else proposal
            except (EOFError, KeyboardInterrupt):
                result = {"status": "cancelled", "error": {"code": "cancelled"}}
            self._blocked = result.get("status") in {"unknown", "conflict"}
            self._last_status = "incomplete" if result.get("status") == "succeeded" else result.get("status", "unknown")
            self._block_reason = self._last_status if self._blocked else ""
            self._emit({"type": "view_loaded", "key": "conflict-draft", "data": {**draft, "operation_result": result}})
            try:
                conversation.save(messages=conversation.messages, turns=conversation.turns, status=self._last_status)
            finally:
                self._emit({"type": "operation_completed", "status": self._last_status, "error_code": result.get("error", {}).get("code"),
                    "operation_session_id": self._operation_session_id})
        finally:
            gate.close()

    def _loop(self):
        ownership = ExitStack()
        try:
            ownership.enter_context(workspace_write_scope(self.workspace))
            self._initialize()
            while not self._closing.is_set():
                kind, value = self.jobs.get()
                if kind == "stop":
                    break
                successful = False
                try:
                    if kind == "ask":
                        if isinstance(value, tuple):
                            with self._condition:
                                if self.cancelled.is_set() or self._closing.is_set():
                                    continue
                                prompt = self.take_queued(value[0])
                                if prompt is None:
                                    successful = True
                                    continue
                                value = prompt
                        with redaction_secrets(*(self.model_settings.secrets if self.model_settings is not None else ())):
                            successful = self._ask(value)
                    elif kind == "new":
                        self._initialize()
                    elif kind == "resume":
                        self._initialize(value)
                    elif kind == "inspect":
                        self._inspect(*cast(tuple[str, ...], value))
                    elif kind == "conflict_draft":
                        self._draft(*cast(tuple[str, ...], value))
                    elif kind == "reconcile":
                        if self.store is None:
                            raise ValueError("Persistence disabled")
                        result = RecoveryManager(self.store).reconcile(*cast(tuple[str, ...], value))
                        session_id = cast(tuple[str, ...], value)[0]
                        self._emit({"type": "view_loaded", "key": "reconciliation-result:" + session_id, "data": result})
                        self._retain_unknown_after_cleanup(result)
                    elif kind == "cleanup_container":
                        self._cleanup_container(*cast(tuple[str, ...], value))
                except (Exception, KeyboardInterrupt) as error:
                    self._operation_session_id = getattr(error, "operation_session_id", None) or self._operation_session_id
                    code = getattr(error, "code", "persistence_error" if isinstance(error, PersistenceError) else "model_not_configured" if isinstance(error, ValueError) and kind == "ask" else "runtime_error")
                    status = self._last_status if self._last_status in {"unknown", "conflict"} else "unknown" if code == "operation_outcome_unknown" else "conflict" if code == "workspace_changed" else "cancelled" if isinstance(error, (EOFError, KeyboardInterrupt)) else "error"
                    if status in {"unknown", "conflict"} or isinstance(error, PersistenceError) and kind in {"ask", "conflict_draft"}:
                        self._blocked = True
                        self._block_reason = status if status in {"unknown", "conflict"} else code
                    if status in {"unknown", "conflict"}:
                        self._last_status = status
                    self._emit({"type": "worker_error", "status": status, "error_code": code, "message": safe_text(error),
                        "operation_session_id": self._operation_session_id})
                finally:
                    with self._condition:
                        self.active.clear()
                        self._active_kind = ""
                        if kind == "ask":
                            if not successful and not self._queue_paused:
                                self._queue_paused = "Task did not finish or save failed; resolve then Ctrl+R to continue"
                            if self._pending and successful and not self.cancelled.is_set() and not self._queue_paused:
                                self.continue_queue()
                            else:
                                self._emit_queue()
                    if self.notify:
                        self.notify()
        except Exception as error:
            self._emit({"type": "worker_error", "error_code": getattr(error, "code", "initialization_failed"), "message": safe_text(error)})
        finally:
            ownership.close()
            with self._condition:
                self.active.clear()
                self._active_kind = ""
                self.stopped.set()
            if self.notify:
                self.notify()
