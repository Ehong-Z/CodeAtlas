"""Versioned plans shared by terminal adapters; approvals are never restored."""

from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import re

from app.agent.spec import AgentSpec
from app.models.redaction import redact_value
from app.policy.paths import resolve_workspace_path


PLAN_EXAMPLE = {
    "goal": "Fix the confirmed issue",
    "steps": [{"id": "inspect", "role": "main", "description": "Investigate and fix, then verify", "depends_on": []}],
    "paths": ["app", "tests"],
    "capabilities": ["propose_patch", "run_tests"],
    "acceptance": ["Relevant tests pass"],
    "risks": ["Describe known risks"],
    "budget": {"max_model_turns": 8, "max_tool_calls": 16, "max_output_chars": 12000, "max_repair_attempts": 2},
}


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        raise ValueError("Plan text must be nonempty and contain at most 4000 characters.")
    return value


def validate_document(value):
    if not isinstance(value, dict) or set(value) != set(PLAN_EXAMPLE):
        raise ValueError("Plan fields are incomplete or contain unknown fields.")
    _text(value["goal"])
    for name in ("paths", "capabilities", "acceptance", "risks", "steps"):
        items = value[name]
        if not isinstance(items, list) or len(items) > 32:
            raise ValueError("Invalid plan list.")
        if name != "capabilities" and not items:
            raise ValueError("Plan lists must not be empty.")
        if name != "steps":
            for item in items:
                _text(item)
    if set(value["capabilities"]) - {"propose_patch", "run_tests"}:
        raise ValueError("Initial plans allow only patch proposals and isolated tests; local commands do not provide path isolation.")
    seen = set()
    for step in value["steps"]:
        if not isinstance(step, dict) or set(step) != {"id", "role", "description", "depends_on"}:
            raise ValueError("Invalid plan step fields.")
        identifier = _text(step["id"])
        _text(step["description"])
        dependencies = step["depends_on"]
        if step["role"] != "main" or identifier in seen or not isinstance(dependencies, list) or any(not isinstance(item, str) or item not in seen for item in dependencies):
            raise ValueError("Steps must use main; dependencies may reference only earlier steps.")
        seen.add(identifier)
    budget = value["budget"]
    if not isinstance(budget, dict) or set(budget) != set(asdict(AgentSpec())):
        raise ValueError("Invalid plan budget fields.")
    AgentSpec(**budget)
    if len(json.dumps(value, ensure_ascii=False)) > 24000:
        raise ValueError("The plan is too large.")
    return deepcopy(value)


def _digest(document):
    return hashlib.sha256(json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class PlanState:
    def __init__(self, data=None):
        self.phase = "off"
        self.versions = []
        if data is None:
            return
        if not isinstance(data, dict) or set(data) != {"phase", "versions"} or data["phase"] not in {"off", "planning", "awaiting_approval", "executing", "review"}:
            raise ValueError("Invalid persisted plan state.")
        if not isinstance(data["versions"], list) or len(data["versions"]) > 32:
            raise ValueError("Invalid persisted plan version.")
        for index, entry in enumerate(data["versions"], 1):
            if not isinstance(entry, dict) or set(entry) != {"version", "digest", "reason", "document"}:
                raise ValueError("Invalid persisted plan version fields.")
            document = validate_document(entry["document"])
            if type(entry["version"]) is not int or entry["version"] != index or entry["digest"] != _digest(document):
                raise ValueError("Invalid persisted plan digest.")
            _text(entry["reason"])
            self.versions.append(deepcopy(entry))
        if not self.versions and data["phase"] in {"awaiting_approval", "executing", "review"}:
            raise ValueError("Plan state is missing a version.")
        self.phase = "awaiting_approval" if data["phase"] == "executing" else data["phase"]

    def export(self):
        return deepcopy({"phase": self.phase, "versions": self.versions})

    def publish(self, answer, *, reason, workspace, spec):
        text = answer.strip()
        blocks = re.findall(r"```json\s*\n(.*?)\n```", text, flags=re.DOTALL)
        if blocks:
            if len(blocks) != 1 or text.count("```") != 2:
                raise ValueError("A plan may contain only one JSON code block.")
            text = blocks[0]
        document = validate_document(redact_value(json.loads(text)))
        for path in document["paths"]:
            resolve_workspace_path(workspace, path)
        limits = asdict(spec)
        if any(value > limits[name] for name, value in document["budget"].items()):
            raise ValueError("The plan budget must not exceed the current host budget.")
        if len(self.versions) >= 32:
            raise ValueError("Plans retain at most 32 versions; start a new session.")
        self.versions.append({"version": len(self.versions) + 1, "digest": _digest(document), "reason": _text(redact_value(reason)), "document": document})
        self.phase = "awaiting_approval"

    def show(self):
        data = self.export()
        if self.versions:
            current = self.versions[-1]
            data["execute_command"] = f"/plan execute {current['version']} {current['digest']}"
            if len(self.versions) > 1:
                before = self.versions[-2]["document"]
                data["changed_fields"] = [key for key, value in current["document"].items() if before[key] != value]
        return json.dumps(data, ensure_ascii=False, indent=2)

    def approved_document(self, command, *, workspace, spec):
        if self.phase not in {"awaiting_approval", "review"} or not self.versions:
            raise ValueError("No complete plan is available for approval.")
        current = self.versions[-1]
        if command.split() != ["execute", str(current["version"]), current["digest"]]:
            raise ValueError("Approval must include the current version and full digest; verify with /plan show.")
        document = validate_document(current["document"])
        if (type(current["version"]) is not int or current["version"] != len(self.versions)
                or current["digest"] != _digest(document)):
            raise ValueError("Plan changed after publication; publish and approve a new version.")
        for path in document["paths"]:
            resolve_workspace_path(workspace, path)
        if any(value > asdict(spec)[name] for name, value in document["budget"].items()):
            raise ValueError("The current host budget is below the plan budget; create a new plan.")
        return document


def scope_check(workspace, document):
    def check(name, args):
        if name not in {"propose_patch", "run_tests"}:
            return True
        if name not in document["capabilities"]:
            return False
        scopes = [resolve_workspace_path(workspace, path) for path in document["paths"]]
        paths = [item["path"] for item in args["changes"]] if name == "propose_patch" else args["paths"]
        return all(any(target == scope or (scope.is_dir() and target.is_relative_to(scope)) for scope in scopes) for target in (resolve_workspace_path(workspace, path) for path in paths))
    return check
