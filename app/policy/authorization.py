from dataclasses import dataclass, field
from pathlib import Path
import re

from app.policy.paths import resolve_workspace_path, resolve_workspace_root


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

    def __post_init__(self):
        for name in ("actor", "run_id", "policy_version"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise AuthorizationError(f"{name} 不能为空。")
        if not isinstance(self.capabilities, (set, frozenset)) or any(not isinstance(capability, str) or not capability.strip() for capability in self.capabilities):
            raise AuthorizationError("capabilities 必须是能力名称集合。")
        object.__setattr__(self, "workspace", str(resolve_workspace_root(self.workspace)))
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))


class ExecutionPolicy:
    def __init__(self, context: AuthorizationContext):
        if not isinstance(context, AuthorizationContext):
            raise TypeError("context 必须是 AuthorizationContext。")
        self.context = context

    def decide(self, action):
        if not isinstance(action, str):
            return {"status": "denied", "code": "action_not_allowed"}
        if action in _READ_ONLY_ACTIONS:
            return {"status": "allowed", "code": "read_only"}
        if action in {"run_tests", "apply_patch", "run_command"} and action in self.context.capabilities:
            return {"status": "approval_required", "code": "execution_requires_approval"}
        return {"status": "denied", "code": "action_not_allowed"}

    def normalize_command(self, arguments):
        if not isinstance(arguments, dict) or set(arguments) - {"command", "cwd", "timeout_seconds"}:
            raise AuthorizationError("命令参数包含未知字段。")
        command = arguments.get("command")
        cwd = arguments.get("cwd", ".")
        timeout = arguments.get("timeout_seconds", 30)
        if not isinstance(command, str) or not command.strip() or len(command) > 16000 or "\x00" in command:
            raise AuthorizationError("command 必须是 1 到 16000 字符的命令。")
        if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd:
            raise AuthorizationError("cwd 必须是工作区内目录。")
        if type(timeout) is not int or not 1 <= timeout <= 120:
            raise AuthorizationError("命令超时必须在 1 到 120 秒。")
        root = Path(self.context.workspace)
        directory = resolve_workspace_path(root, cwd, expect="directory")
        return {"command": command, "cwd": directory.relative_to(root).as_posix(), "timeout_seconds": timeout}

    def normalize_tests(self, arguments):
        if not isinstance(arguments, dict):
            raise AuthorizationError("测试参数必须是对象。")
        if set(arguments) - {"paths", "start_directory", "pattern"}:
            raise AuthorizationError("测试参数包含未知字段。")
        paths = arguments.get("paths")
        if not isinstance(paths, list) or not 1 <= len(paths) <= 32 or any(not isinstance(path, str) or not path.strip() for path in paths):
            raise AuthorizationError("paths 必须包含 1 到 32 个相对路径。")
        start_directory = arguments.get("start_directory", "tests")
        if not isinstance(start_directory, str) or not start_directory.strip():
            raise AuthorizationError("start_directory 必须是相对目录。")
        pattern = arguments.get("pattern", "test*.py")
        if not isinstance(pattern, str) or len(pattern) > 128 or not _TEST_PATTERN.fullmatch(pattern):
            raise AuthorizationError("pattern 必须是 test 开头、.py 结尾的文件名模式。")
        workspace = Path(self.context.workspace)
        selected = [resolve_workspace_path(workspace, path) for path in paths]
        start = resolve_workspace_path(workspace, start_directory, expect="directory")
        if not any(path.is_dir() and start.is_relative_to(path) for path in selected):
            raise AuthorizationError("测试发现目录必须位于已选择的目录范围内。")
        normalized_paths = sorted({path.relative_to(workspace).as_posix() for path in selected})
        return {"paths": normalized_paths, "start_directory": start.relative_to(workspace).as_posix(), "pattern": pattern}
