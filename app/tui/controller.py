"""Single-owner runtime bridge. No printing, terminal access or implicit approval."""
import copy
import queue
import threading
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4

from app.execution.gate import ExecutionGate
from app.harness.persistence import PersistenceError
from app.harness.recovery import RecoveryManager
from app.harness.spec import AgentSpec
from app.policy.authorization import AuthorizationContext
from app.runtime.chat import ChatRunner
from app.runtime.conversation import ChatConversation
from app.runtime.redaction import redact_value
from app.tools.chat import ChatToolRegistry
from app.tui.inspection import InspectionService
from app.tui.text import safe_text


class TuiController:
    def __init__(self, workspace, config, backend, *, store=None, model_factory=None, notify=None):
        self.workspace, self.config, self.backend = workspace, config, backend
        self.store, self.model_factory, self.notify = store, model_factory, notify
        self.events: queue.Queue[dict[str, object]] = queue.Queue()
        self.jobs: queue.Queue[tuple[str, str | tuple[str, ...] | None]] = queue.Queue()
        self.active, self.cancelled, self.stopped = threading.Event(), threading.Event(), threading.Event()
        self._closing = threading.Event()
        self._condition = threading.Condition()
        self._preview, self._decision = None, None
        self._thread = None
        self._conversation: ChatConversation | None = None
        self._runner: ChatRunner | None = None
        self._blocked = False
        self._block_reason = ""
        self._last_status = "incomplete"
        self._operation_session_id = None
        self.inspection = InspectionService(workspace, config=config, store=store, backend=backend, cancelled=self.cancelled.is_set)

    def _emit(self, event):
        self.events.put(copy.deepcopy(redact_value(event)))
        if self.notify:
            self.notify()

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
            self.active.set()
            self.cancelled.clear()
            self.jobs.put((kind, value))
            return True

    def submit(self, prompt):
        if not isinstance(prompt, str) or not prompt.strip() or self._blocked:
            return False
        return self._enqueue("ask", prompt.strip())

    def request_view(self, name, argument=""):
        return self._enqueue("inspect", (name, argument))

    def new_session(self):
        return False if self._blocked and self._block_reason != "history_budget_exhausted" else self._enqueue("new")

    def resume(self, session_id):
        if self._blocked and self._last_status == "unknown":
            return False
        if self._blocked and self._last_status == "conflict" and session_id != getattr(self._conversation, "session_id", None):
            return False
        return self._enqueue("resume", session_id)

    def reconcile(self, session_id, operation_id):
        return self._enqueue("reconcile", (session_id, operation_id))

    def apply_conflict_draft(self, path, side):
        return False if self._blocked else self._enqueue("conflict_draft", (path, side))

    def answer_approval(self, text):
        with self._condition:
            if self._preview is None:
                return False
            identifier = self._preview.get("operation", {}).get("operation_id")
            if not identifier or text != f"approve {identifier}":
                return False
            self._decision = True
            self._condition.notify_all()
            return True

    def deny_approval(self):
        with self._condition:
            if self._preview is None:
                return False
            self._decision = False
            self._condition.notify_all()
            return True

    def cancel(self):
        self.cancelled.set()
        with self._condition:
            self._condition.notify_all()

    def shutdown(self, *, wait=False):
        self._closing.set()
        self.cancel()
        self.jobs.put(("stop", None))
        if wait and self._thread:
            self._thread.join()

    def _approval(self, preview):
        with self._condition:
            self._preview, self._decision = copy.deepcopy(preview), None
            self._emit({"type": "approval", "preview": preview})
            try:
                while self._decision is None and not self.cancelled.is_set() and not self._closing.is_set():
                    self._condition.wait(.1)
                if self.cancelled.is_set() or self._closing.is_set():
                    raise EOFError("cancelled")
                return self._decision
            finally:
                self._preview = None
                self._emit({"type": "approval_closed"})

    def _initialize(self, session_id=None):
        conversation = ChatConversation(store=self.store, workspace=self.workspace, session_id=session_id)
        events, status, last_run, operation_session_id = [], "incomplete", None, None
        if session_id and self.store:
            status = self.store.read_session_page(session_id, max_events=1, max_records=1)["session"]["status"]
            if status == "running":
                status = "incomplete"
            events = self.store.read_events(session_id, limit=1000)["events"]
            finished = self.store.read_events(session_id, limit=1, event_type="run_finished")["events"]
            last_run = finished[-1] if finished else None
            linked = self.store.read_events(session_id, limit=1, event_type="operation_changed")["events"]
            operation_session_id = linked[-1].get("operation_session_id") if linked else None
        self._conversation, self._runner = conversation, None
        self._last_status, self._operation_session_id = status, operation_session_id
        self._blocked = status in {"unknown", "conflict"}
        self._block_reason = status if self._blocked else ""
        self._emit({"type": "conversation", "session_id": conversation.session_id, "turns": conversation.turns, "messages": conversation.messages,
            "status": status, "last_run": last_run, "operation_session_id": operation_session_id,
            "session_status": "saved" if self.store is not None else "memory", "backend_status": self.inspection.backend_status(check=False)})
        for event in events:
            if event.get("type") not in {"model_delta", "run_finished"}:
                self._emit(event)

    def _runner_for_turn(self):
        conversation = cast(ChatConversation, self._conversation)
        if self._runner is None:
            if self.model_factory is None:
                raise ValueError("model_not_configured")
            model = self.model_factory()
            def on_event(event):
                if event.get("status") in {"unknown", "conflict"}:
                    self._last_status = event["status"]
                conversation.append_event(event)
                self._emit(event)
            self._runner = ChatRunner(model=model, workspace=self.workspace,
                spec=AgentSpec(max_model_turns=self.config.max_model_turns, max_tool_calls=self.config.max_tool_calls, max_output_chars=self.config.max_output_chars),
                on_event=on_event, on_detail=self._emit, approval_handler=self._approval)
            self._runner.restore_history(conversation.messages)
        return self._runner

    def _gate(self):
        context = AuthorizationContext(actor="local-cli-user", run_id=str(uuid4()), workspace=str(self.workspace), capabilities=frozenset({"apply_patch", "run_tests"}))
        return ExecutionGate(context, self.backend, cancelled=self.cancelled.is_set, store=self.store)

    def _ask(self, prompt):
        self._emit({"type": "turn_started", "prompt": prompt})
        runner = self._runner_for_turn()
        conversation = cast(ChatConversation, self._conversation)
        # Save the submitted prompt before making a model request. Runner owns a
        # separate history and appends the same prompt exactly once in ask().
        conversation.save(messages=[*runner.messages, {"role": "user", "content": prompt}], turns=conversation.turns)
        gate = self._gate()
        self._operation_session_id = gate.approvals.session_id
        try:
            conversation.link_operation_session(gate.approvals.session_id)
            runner.tool_registry = ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars)
            turn = runner.ask(prompt, cancelled=self.cancelled.is_set)
        finally:
            gate.close()
        self._blocked = turn.status in {"unknown", "conflict"}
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

    def _inspect(self, name, argument):
        key = name + (":" + argument if argument else "")
        if name == "sessions":
            data = self.inspection.sessions()
        elif name in {"session", "recover"}:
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
                raise ValueError("Git 页面：status / diff / history / conflicts [path]")
        elif name == "status":
            data = self.inspection.backend_status(check=argument == "check")
        elif name == "architecture":
            data = self.inspection.import_graph(argument or ".")
        elif name == "activity":
            data = self._activity()
        else:
            raise ValueError("未知只读视图")
        self._emit({"type": "view_loaded", "key": key, "data": data})

    def _activity(self):
        if self.store is None:
            return {"status": "unavailable", "reason": "持久化关闭；无历史记录", "events": []}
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
        draft = self.inspection.conflict_draft(path, side)
        self._emit({"type": "view_loaded", "key": "conflict-draft", "data": draft})
        if draft.get("status") != "draft":
            return
        gate = self._gate()
        self._operation_session_id = gate.approvals.session_id
        try:
            conversation.link_operation_session(gate.approvals.session_id)
            registry = ChatToolRegistry(gate, max_output_chars=self.config.max_output_chars)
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
        try:
            self._initialize()
            while not self._closing.is_set():
                kind, value = self.jobs.get()
                if kind == "stop":
                    break
                try:
                    if kind == "ask":
                        self._ask(value)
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
                            raise ValueError("持久化关闭")
                        result = RecoveryManager(self.store).reconcile(*cast(tuple[str, ...], value))
                        self._emit({"type": "view_loaded", "key": "reconciliation", "data": result})
                except (Exception, KeyboardInterrupt) as error:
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
                    self.active.clear()
        except Exception as error:
            self._emit({"type": "worker_error", "error_code": "initialization_failed", "message": safe_text(error)})
        finally:
            with self._condition:
                self.active.clear()
                self.stopped.set()
            if self.notify:
                self.notify()
