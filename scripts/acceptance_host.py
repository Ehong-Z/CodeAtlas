"""Trusted offline-testable host for a separately approved acceptance run."""

from copy import deepcopy
import json
import os
from pathlib import Path
from uuid import uuid4

from app.agent.integration import integrate_candidate
from app.agent.persistence import validate_state_directory
from app.agent.rollback import inspect_rollback, rollback_integration
from app.core.recovery_budget import RecoveryBudget
from app.core.workspace_lock import workspace_write_scope


class OriginalRunBudget(RecoveryBudget):
    """Reserve one original run using the recovery ledger's existing meter."""

    def _reservation(self, ledger, attempt, task):
        policy = ledger["recovery_policy"]
        run = policy["source_runs"].get(attempt["source_session_id"])
        if run is None or any(call["run_id"] == run for call in ledger["calls"]):
            raise ValueError("Original acceptance requires an explicitly bound unused run identity.")
        if any(call.get("attempt_id") == attempt["attempt_id"] for call in ledger["calls"]):
            raise ValueError("Acceptance attempt already reserved.")
        return self._reservation_for_run(ledger, attempt, task, run)


class AcceptanceHost:
    def __init__(self, workspace, state_directory, *, approve):
        self.workspace = Path(workspace).resolve()
        self.directory = Path(state_directory).resolve()
        validate_state_directory(self.directory, workspace=self.workspace)
        if not self.directory.is_dir():
            raise ValueError("Existing external acceptance state directory required.")
        if not callable(approve):
            raise ValueError("Explicit host approval callback required.")
        self.approve = approve

    def _path(self, stage):
        return self.directory / (stage + ".json")

    def _save(self, stage, state):
        temporary = self.directory / (str(uuid4()) + ".tmp")
        try:
            descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=True, allow_nan=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path(stage))
            if os.name != "nt":
                directory = os.open(self.directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)

    def _fresh(self, stage):
        if self._path(stage).exists():
            raise ValueError("Saved acceptance stage exists; inspect evidence instead of replaying.")
        self._save(stage, {"status": "started", "approval_restored": False})

    def original_model(self, model, config, *, source_session_id, max_requests=18):
        """Call once, then reuse the returned model in TaskCommands.model_factory."""
        if type(max_requests) is not int or not 1 <= max_requests <= 18:
            raise ValueError("Original acceptance allows at most 18 model requests.")
        authority = OriginalRunBudget(config, self.workspace)
        attempt = {"attempt_id": str(uuid4()), "source_session_id": source_session_id}
        task = {"workspace": str(self.workspace), "role": {"model": config.model_name,
                "budget": {"max_model_turns": max_requests}}}
        with workspace_write_scope(self.directory) as lease, lease._mutex:
            self._fresh("original-budget")
            preview = authority.preview(attempt, task)
            self._save("original-budget", {"status": "awaiting_approval", "attempt": attempt,
                                            "task": task, "preview": preview})
            if self.approve({"action": "reserve_original_budget", **deepcopy(preview)}) is not True:
                raise PermissionError("Original acceptance reservation denied.")
            authority(attempt, task)
            self._save("original-budget", {"status": "reserved", "attempt": attempt,
                                            "task": task, "preview": preview})
        return authority.wrap(model, attempt, task)

    def model_factory(self, raw_factory, config, conversation):
        original = None

        def build():
            nonlocal original
            if conversation.recovery_attempt is not None:
                return raw_factory()
            if original is None:
                model = self.original_model(raw_factory(), config,
                                            source_session_id=conversation.session_id)
                original = json.loads(self._path("original-budget").read_text(encoding="utf-8"))
                return model
            return RecoveryBudget(config, self.workspace).wrap(
                raw_factory(), original["attempt"], original["task"])

        return build

    def integrate(self, batch, *, writer_id, target, accept_evidence, validate, cancelled=None):
        with workspace_write_scope(self.directory) as lease, lease._mutex:
            self._fresh("integration")
            return integrate_candidate(self.workspace, batch, writer_id=writer_id, target=target,
                approve=self.approve, accept_evidence=accept_evidence, validate=validate,
                on_state=lambda state: self._save("integration", state), cancelled=cancelled)

    def rollback(self, *, target, accept_record, validate, cancelled=None):
        with workspace_write_scope(self.directory) as lease, lease._mutex:
            integration = json.loads(self._path("integration").read_text(encoding="utf-8"))
            if integration.get("status") != "completed":
                raise ValueError("Completed integration receipt required.")
            self._fresh("rollback")
            return rollback_integration(self.workspace, integration, target=target, approve=self.approve,
                accept_record=accept_record, validate=validate,
                on_state=lambda state: self._save("rollback", state), cancelled=cancelled)

    def inspect(self, *, cancelled=None):
        with workspace_write_scope(self.directory) as lease, lease._mutex:
            record = json.loads(self._path("rollback").read_text(encoding="utf-8"))
            return inspect_rollback(self.workspace, record, cancelled=cancelled)
