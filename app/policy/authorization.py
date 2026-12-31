from dataclasses import dataclass, field
from pathlib import Path
import re

from app.policy.paths import resolve_workspace_path, resolve_workspace_root
from app.policy.permissions import PermissionProfile, permission_profile


POLICY_VERSION = "phase3-v1"
_READ_ONLY_ACTIONS = frozenset({"list_files", "read_file", "search_text", "git_status", "git_diff", "rules"})
_TEST_PATTERN = re.compile(r"test[A-Za-z0-9_.*?-]*\.py\Z", re.ASCII)


class AuthorizationError(ValueError):
    pass


@dataclass(frozen=True)
class AuthorizationContext:
    actor: str
    run_id: str
    workspace: str
    policy_version: str = POLICY_VERSION
    capabilities: frozenset[str] = field(default_factory=lambda: frozenset({"run_tests"}))
    permission_profile: PermissionProfile = field(default_factory=lambda: permission_profile("restricted_development"))

    def __post_init__(self):
        for name in ("actor", "run_id", "policy_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise AuthorizationError(f"{name} must not be empty.")
        if not isinstance(self.capabilities, (set, frozenset)) or any(not isinstance(capability, str) or not capability.strip() for capability in self.capabilities):
            raise AuthorizationError("capabilities must be a set of capability names.")
        object.__setattr__(self, "workspace", str(resolve_workspace_root(self.workspace)))
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        if not isinstance(self.permission_profile, PermissionProfile):
            raise AuthorizationError("permission_profile must be a PermissionProfile.")

    def child(self, *, actor, run_id, capabilities=None, permission_profile_override=None):
        child_profile = permission_profile_override or self.permission_profile
        return AuthorizationContext(
            actor=actor,
            run_id=run_id,
            workspace=self.workspace,
            policy_version=self.policy_version,
            capabilities=self.capabilities if capabilities is None else frozenset(capabilities) & self.capabilities,
            permission_profile=self.permission_profile.intersect(child_profile),
        )


class ExecutionPolicy:
    def __init__(self, context: AuthorizationContext):
        if not isinstance(context, AuthorizationContext):
            raise TypeError("context must be an AuthorizationContext.")
        self.context = context

    def decide(self, action):
        if not isinstance(action, str):
            return {"status": "denied", "code": "action_not_allowed"}
        if action in _READ_ONLY_ACTIONS:
            return {"status": "allowed", "code": "read_only"}
        if action in {"run_tests", "apply_patch", "run_command"} and action in self.context.capabilities:
            return {"status": "approval_required", "code": "execution_requires_approval"}
        return {"status": "denied", "code": "action_not_allowed"}

    def effective_permissions(self):
        return self.context.permission_profile.export()

    def normalize_command(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) - {"command", "cwd", "timeout_seconds"}:
            raise AuthorizationError("Command arguments contain unknown fields.")
        command = arguments.get("command")
        cwd = arguments.get("cwd", ".")
        timeout = arguments.get("timeout_seconds", 30)
        if not isinstance(command, str) or not command.strip() or len(command) > 16000 or "\x00" in command:
            raise AuthorizationError("command must contain 1-16000 characters.")
        if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
            raise AuthorizationError("cwd must be a directory within the workspace.")
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise AuthorizationError("Command timeout must be from 1 to 120 seconds.")
        root = Path(self.context.workspace)
        directory = resolve_workspace_path(root, cwd, expect="directory")
        return {"command": command, "cwd": directory.relative_to(root).as_posix(), "timeout_seconds": timeout}

    def normalize_tests(self, arguments):
        if not isinstance(arguments, dict):
            raise AuthorizationError("Test arguments must be an object.")
        if set(arguments) - {"paths", "start_directory", "pattern"}:
            raise AuthorizationError("Test arguments contain unknown fields.")
        paths = arguments.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 32 or any(not isinstance(path, str) or not path.strip() for path in paths):
            raise AuthorizationError("paths must contain 1-32 relative paths.")
        start_directory = arguments.get("start_directory", "tests")
        if not isinstance(start_directory, str) or not start_directory.strip():
            raise AuthorizationError("start_directory must be a relative directory.")
        pattern = arguments.get("pattern", "test*.py")
        if not isinstance(pattern, str) or len(pattern) > 128 or not _TEST_PATTERN.fullmatch(pattern):
            raise AuthorizationError("pattern must be a filename pattern starting with test and ending with .py.")
        workspace = Path(self.context.workspace)
        selected = [resolve_workspace_path(workspace, path) for path in paths]
        start = resolve_workspace_path(workspace, start_directory, expect="directory")
        if not any(path.is_dir() and start.is_relative_to(path) for path in selected):
            raise AuthorizationError("The test discovery directory must be within the selected directory scope.")
        normalized_paths = sorted({path.relative_to(workspace).as_posix() for path in selected})
        return {"paths": normalized_paths, "start_directory": start.relative_to(workspace).as_posix(), "pattern": pattern}
