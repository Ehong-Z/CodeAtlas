"""Validated metadata for an explicitly authorized read-only retry."""

from dataclasses import dataclass
import hashlib
import json
import re
from uuid import UUID

from app.agent.tasks import TaskSpec

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _identifier(value, name):
    if not isinstance(value, str) or len(value) > 128 or not value.strip():
        raise ValueError(f"invalid {name}")
    try:
        UUID(value)
    except (ValueError, AttributeError):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
            raise ValueError(f"invalid {name}") from None
    return value


@dataclass(frozen=True)
class RecoveryAttempt:
    attempt_id: str
    source_session_id: str
    source_task_id: str
    source_snapshot_sha256: str
    candidate_commit: str
    plan_version: int
    plan_digest: str
    source_record_sha256: str
    status: str = "prepared"

    def __post_init__(self):
        for value, name in ((self.attempt_id, "attempt_id"),
                            (self.source_session_id, "source_session_id"),
                            (self.source_task_id, "source_task_id")):
            _identifier(value, name)
        if not isinstance(self.source_snapshot_sha256, str) or not _SHA256.fullmatch(self.source_snapshot_sha256):
            raise ValueError("invalid source snapshot hash")
        if not isinstance(self.candidate_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", self.candidate_commit):
            raise ValueError("invalid candidate commit")
        if type(self.plan_version) is not int or self.plan_version < 1:
            raise ValueError("invalid plan version")
        if not isinstance(self.plan_digest, str) or not _SHA256.fullmatch(self.plan_digest):
            raise ValueError("invalid plan digest")
        if not isinstance(self.source_record_sha256, str) or not _SHA256.fullmatch(self.source_record_sha256):
            raise ValueError("invalid source evidence digest")
        if not isinstance(self.status, str) or self.status not in {"prepared", "awaiting_approval", "running", "completed", "failed"}:
            raise ValueError("invalid recovery attempt status")

    def export(self):
        return {
            "attempt_id": self.attempt_id,
            "source_session_id": self.source_session_id,
            "source_task_id": self.source_task_id,
            "source_snapshot_sha256": self.source_snapshot_sha256,
            "candidate_commit": self.candidate_commit,
            "plan_version": self.plan_version,
            "plan_digest": self.plan_digest,
            "source_record_sha256": self.source_record_sha256,
            "status": self.status,
        }

    @classmethod
    def restore(cls, value):
        if not isinstance(value, dict) or set(value) != {
            "attempt_id", "source_session_id", "source_task_id", "source_snapshot_sha256",
            "candidate_commit", "plan_version", "plan_digest", "source_record_sha256", "status",
        }:
            raise ValueError("invalid recovery attempt record")
        return cls(**value)

    @classmethod
    def prepare(cls, record, *, source_session_id, attempt_session_id):
        if not isinstance(record, dict):
            raise ValueError("invalid source task record")
        if record.get("status") != "interrupted" or record.get("usage_known") is not False:
            raise ValueError("source task is not interrupted with unknown usage")
        task = TaskSpec.restore(record.get("task"))
        if task.write_paths or "propose_patch" in task.role.tools or set(task.role.tools) - {
            "list_files", "read_file", "search_text", "rules", "git_status", "git_diff", "run_tests",
        }:
            raise ValueError("recovery attempts require a read-only task")
        snapshot = record.get("snapshot_sha256")
        if not isinstance(snapshot, str) or not _SHA256.fullmatch(snapshot):
            raise ValueError("source task lacks a valid snapshot")
        if task.candidate_commit is None or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", task.candidate_commit):
            raise ValueError("source task lacks a bound candidate")
        if record.get("candidate_commit") not in {None, task.candidate_commit}:
            raise ValueError("source candidate evidence differs from task binding")
        _identifier(source_session_id, "source_session_id")
        _identifier(attempt_session_id, "attempt_session_id")
        if source_session_id == attempt_session_id:
            raise ValueError("recovery attempt must use a new session")
        return cls(attempt_id=attempt_session_id, source_session_id=source_session_id,
                   source_task_id=task.task_id, source_snapshot_sha256=snapshot,
                   candidate_commit=task.candidate_commit, plan_version=task.plan_version,
                   plan_digest=task.plan_digest,
                   source_record_sha256=hashlib.sha256(json.dumps(record, ensure_ascii=False,
                       sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest())


__all__ = ["RecoveryAttempt"]
