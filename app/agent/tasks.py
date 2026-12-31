"""Subagent task contracts only; validation never grants execution authority."""

from dataclasses import asdict, dataclass
import re

from app.agent.plan import _digest, validate_document
from app.agent.spec import AgentSpec
from app.policy.paths import resolve_workspace_path, resolve_workspace_root


READ_TOOLS = ("list_files", "read_file", "search_text", "rules", "git_status", "git_diff")
ROLE_TOOLS = {
    "explore": READ_TOOLS,
    "code": (*READ_TOOLS, "propose_patch"),
    "test": (*READ_TOOLS, "propose_patch", "run_tests"),
    "review": READ_TOOLS,
    "docs": (*READ_TOOLS, "propose_patch"),
}


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        raise ValueError(f"{name} must be nonempty text of at most 4000 characters")


def _strings(values, name, *, required=False):
    if not isinstance(values, tuple) or len(values) > 32 or (required and not values):
        raise ValueError(f"invalid {name}")
    for value in values:
        _text(value, name)
    if len(set(values)) != len(values):
        raise ValueError(f"duplicate {name}")


@dataclass(frozen=True)
class RoleSpec:
    name: str
    model: str
    tools: tuple[str, ...]
    budget: AgentSpec

    def __post_init__(self):
        if not isinstance(self.name, str) or self.name not in ROLE_TOOLS:
            raise ValueError("unknown subagent role")
        _text(self.model, "model")
        _strings(self.tools, "tools")
        if set(self.tools) - set(ROLE_TOOLS[self.name]):
            raise ValueError("tools exceed role capabilities")
        if not isinstance(self.budget, AgentSpec):
            raise ValueError("invalid role budget")


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    parent_task_id: str
    goal: str
    acceptance: tuple[str, ...]
    depends_on: tuple[str, ...]
    role: RoleSpec
    read_paths: tuple[str, ...]
    write_paths: tuple[str, ...]
    workspace: str
    baseline_commit: str
    plan_version: int
    plan_digest: str
    candidate_commit: str | None = None
    candidate_from: str | None = None
    output_contract: str = "codeatlas-task-result/v1"
    cancellation_policy: str = "stop_and_preserve"
    failure_policy: str = "preserve_and_report"

    def __post_init__(self):
        for name in ("task_id", "parent_task_id", "goal", "workspace"):
            _text(getattr(self, name), name)
        if self.task_id == self.parent_task_id or not isinstance(self.role, RoleSpec):
            raise ValueError("invalid task identity or role")
        for name in ("acceptance", "depends_on", "read_paths", "write_paths"):
            _strings(getattr(self, name), name, required=name in {"acceptance", "read_paths"})
        if self.task_id in self.depends_on or self.parent_task_id in self.depends_on:
            raise ValueError("invalid task dependency")
        if self.candidate_from is not None:
            _text(self.candidate_from, "candidate_from")
            if self.candidate_from not in self.depends_on or self.role.name not in {"test", "review"} or self.write_paths:
                raise ValueError("candidate handoff requires a read-only test/review dependency")
        for value in (self.baseline_commit, self.candidate_commit):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value)):
                raise ValueError("commit must be a full lowercase Git object ID")
        if self.baseline_commit is None:
            raise ValueError("baseline commit is required")
        if type(self.plan_version) is not int or self.plan_version < 1 or not isinstance(self.plan_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", self.plan_digest):
            raise ValueError("invalid plan binding")
        if (self.output_contract, self.cancellation_policy, self.failure_policy) != (
            "codeatlas-task-result/v1", "stop_and_preserve", "preserve_and_report",
        ):
            raise ValueError("unsupported task result or stop policy")
        if self.write_paths and "propose_patch" not in self.role.tools:
            raise ValueError("read-only role cannot request writes")
        if "propose_patch" in self.role.tools and not self.write_paths:
            raise ValueError("patch tool requires explicit write paths")

    def export(self):
        value = asdict(self)
        for name in ("acceptance", "depends_on", "read_paths", "write_paths"):
            value[name] = list(value[name])
        value["role"]["tools"] = list(value["role"]["tools"])
        return value

    @classmethod
    def restore(cls, value):
        """Restore descriptive data, never approvals or a running state."""
        if not isinstance(value, dict):
            raise ValueError("task must be an object")
        try:
            data = dict(value)
            role = dict(data["role"])
            if not isinstance(role["tools"], list):
                raise ValueError("tools must be an array")
            role["tools"] = tuple(role["tools"])
            role["budget"] = AgentSpec(**role["budget"])
            data["role"] = RoleSpec(**role)
            for name in ("acceptance", "depends_on", "read_paths", "write_paths"):
                if not isinstance(data[name], list):
                    raise ValueError(f"{name} must be an array")
                data[name] = tuple(data[name])
            return cls(**data)
        except (KeyError, TypeError) as error:
            raise ValueError("invalid serialized task") from error


def validate_tasks(tasks, *, parent_task_id, plan_entry, workspace, host_budget, manifests):
    """Validate an ordered dispatch batch against trusted host inputs.

    The scheduler must separately verify approval, Git worktree identity and
    baseline/candidate commits before dispatch. These records are not authority.
    """
    if not isinstance(tasks, (list, tuple)) or not 1 <= len(tasks) <= 32:
        raise ValueError("task batch must contain 1 to 32 tasks")
    document = validate_document(plan_entry["document"])
    if type(plan_entry["version"]) is not int or plan_entry["version"] < 1 or plan_entry["digest"] != _digest(document):
        raise ValueError("invalid plan entry")
    root = resolve_workspace_root(workspace)
    scopes = [resolve_workspace_path(root, path) for path in document["paths"]]
    available = {item["name"] for item in manifests if item.get("allowed_in_subagent") is True}
    totals = dict.fromkeys(asdict(host_budget), 0)
    seen: set[str] = set()
    previous: dict[str, TaskSpec] = {}
    for task in tasks:
        if not isinstance(task, TaskSpec) or task.task_id in seen or task.parent_task_id != parent_task_id:
            raise ValueError("invalid task batch identity")
        if set(task.depends_on) - seen:
            raise ValueError("dependencies must reference earlier tasks in this batch")
        if task.candidate_from is not None:
            producer = previous[task.candidate_from]
            if not producer.write_paths or producer.role.name not in {"code", "docs"} or producer.baseline_commit != task.baseline_commit:
                raise ValueError("candidate source must be a writer on the same baseline")
        if (task.plan_version, task.plan_digest) != (plan_entry["version"], plan_entry["digest"]):
            raise ValueError("stale task plan binding")
        if set(task.role.tools) - available:
            raise ValueError("tool disabled or not approved for subagents")
        if (set(task.role.tools) & {"propose_patch", "run_tests"}) - set(document["capabilities"]):
            raise ValueError("task capabilities exceed plan")
        target_root = resolve_workspace_root(task.workspace)
        if task.write_paths and (target_root.is_relative_to(root) or root.is_relative_to(target_root)):
            raise ValueError("write task requires a separate workspace")
        read_scopes = [resolve_workspace_path(target_root, path) for path in task.read_paths]
        for path in (*task.read_paths, *task.write_paths):
            source = resolve_workspace_path(root, path)
            if not any(source == scope or (scope.is_dir() and source.is_relative_to(scope)) for scope in scopes):
                raise ValueError("task path exceeds plan")
            target = resolve_workspace_path(target_root, path)
            if not any(target == scope or (scope.is_dir() and target.is_relative_to(scope)) for scope in read_scopes):
                raise ValueError("write path exceeds readable paths")
        for name, value in asdict(task.role.budget).items():
            totals[name] += value
        seen.add(task.task_id)
        previous[task.task_id] = task
    if any(value > min(asdict(host_budget)[name], document["budget"][name]) for name, value in totals.items()):
        raise ValueError("aggregate task budget exceeds plan or host")
    return tuple(tasks)
