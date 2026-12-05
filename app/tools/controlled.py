from contextlib import contextmanager

from app.execution.gate import ExecutionGate
from app.execution.snapshot import SnapshotError
from app.policy.authorization import AuthorizationError
from app.tools.patches import normalize_patch
from app.tools.registry import ReadOnlyToolRegistry, ToolRegistryError, ToolSpec
from app.tools.spec import CONTROLLED_BOUNDARIES


class ControlledToolRegistry(ReadOnlyToolRegistry):
    def __init__(self, gate: ExecutionGate, *, max_output_chars=12000, artifact_store=None, extra_tools=()):
        if not isinstance(gate, ExecutionGate):
            raise TypeError("gate 必须是 ExecutionGate。")
        self.gate = gate
        super().__init__(gate.policy.context.workspace, max_output_chars=max_output_chars, cancelled=gate.cancelled, deadline=gate.deadline, artifact_store=artifact_store, extra_tools=extra_tools)

    def _execution_allowed(self, spec):
        if spec.name in {"propose_patch", "run_tests", "run_command"}:
            return spec.boundary() == CONTROLLED_BOUNDARIES[spec.name]
        return super()._execution_allowed(spec)

    @property
    def run_id(self):
        return self.gate.policy.context.run_id

    def begin_run(self):
        self.gate.begin_run()

    @contextmanager
    def bind_cancellation(self, cancelled):
        original = self.gate.cancelled
        with super().bind_cancellation(cancelled):
            self.gate.cancelled = self.cancelled
            try:
                yield self
            finally:
                self.gate.cancelled = original

    def _controlled_schemas(self):
        schemas = self._base_controlled_schemas()
        if self.gate.backend.identity().get("name") == "local":
            self.gate.backend.check()
            schemas = [schema for schema in schemas if schema["name"] != "run_tests"]
            schemas.append({"name": "run_command", "description": self._command_description(), "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "cwd": {"type": "string"}, "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 120}}, "required": ["command"], "additionalProperties": False}})
        return schemas

    def _command_description(self):
        identity = self.gate.backend.identity()
        syntax = "使用 PowerShell 7 语法和 $env:NAME，禁止 Bash 语法。" if identity["shell"] == "PowerShell" else "使用 Bash 语法；不加载登录或交互配置。" if identity["shell"] == "bash" else "仅使用 POSIX sh 语法，禁止 Bash 专用语法。"
        return f"提议本机命令，逐条本地审批后执行；不是沙盒。实际 Shell: {identity['shell']} {identity['version']}；绝对路径: {identity['executable']}。{syntax}"

    def schemas(self):
        schemas = super().schemas()
        for schema in schemas:
            if schema["name"] == "run_command":
                schema["description"] = self._command_description()
        return schemas

    def _base_controlled_schemas(self):
        return [{"name": "run_tests", "description": "提议隔离测试，等待可信本地入口预览并确认；本次调用不执行测试。", "parameters": {"type": "object", "properties": {"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32}, "start_directory": {"type": "string"}, "pattern": {"type": "string"}}, "required": ["paths"], "additionalProperties": False}}, {"name": "propose_patch", "description": "提议修改已有文本文件；必须提供当前完整文件哈希，等待可信本地审批后写入。", "parameters": {"type": "object", "properties": {"changes": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "object", "properties": {"path": {"type": "string"}, "base_sha256": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "base_sha256", "content"], "additionalProperties": False}}}, "required": ["changes"], "additionalProperties": False}}]

    def _tool_specs(self):
        specs = super()._tool_specs()
        for schema in self._controlled_schemas():
            name = schema["name"]
            domain, read, write, network, credentials, approval, cleanup = CONTROLLED_BOUNDARIES[name]
            specs.append(ToolSpec(**schema, execute=lambda args, name=name: self._execute_controlled(name, args), validator=lambda args, name=name: self._validate_controlled(name, args), execution_domain=domain, approval=approval, read_scope=read, write_scope=write, network=network, credentials=credentials, cleanup=cleanup))
        return specs

    def _validate_controlled(self, name, args):
        if name == "run_command":
            try:
                self.gate.policy.normalize_command(args)
            except AuthorizationError as error:
                raise ToolRegistryError(str(error)) from error
            return
        if name == "propose_patch":
            normalize_patch(self.workspace_root, args)
            return
        if name == "run_tests":
            try:
                self.gate.policy.normalize_tests(args)
            except AuthorizationError as error:
                raise ToolRegistryError(str(error)) from error
            return

    def _execute_controlled(self, name, args):
        if name == "run_command":
            return self.gate.propose_command(args)
        if name == "propose_patch":
            return self.gate.propose_patch(args)
        if name == "run_tests":
            try:
                return self.gate.propose_tests(args)
            except SnapshotError as error:
                return {"status": error.code if error.code in {"cancelled", "timeout"} else "denied", "error": {"code": error.code, "message": str(error)}}

    def resolve_approval(self, operation_id, approval_handler):
        decisions = []

        def display(preview):
            decisions.append(approval_handler(preview))

        self.gate.preview(operation_id, emit=display)
        decision = decisions[0]
        if decision is None:
            return {"status": "awaiting_approval", "operation_id": operation_id}
        if decision is not True:
            self.gate.deny(operation_id)
            return {"status": "denied", "operation_id": operation_id, "error": {"code": "approval_denied"}}
        self.gate.confirm(operation_id)
        return self.gate.execute(operation_id)
