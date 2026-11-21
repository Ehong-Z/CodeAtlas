from contextlib import contextmanager

from app.execution.gate import ExecutionGate
from app.execution.snapshot import SnapshotError
from app.policy.authorization import AuthorizationError
from app.tools.patches import normalize_patch
from app.tools.registry import ReadOnlyToolRegistry, ToolRegistryError, ToolSpec


class ControlledToolRegistry(ReadOnlyToolRegistry):
    def __init__(self, gate: ExecutionGate, *, max_output_chars=12000):
        if not isinstance(gate, ExecutionGate):
            raise TypeError("gate 必须是 ExecutionGate。")
        self.gate = gate
        super().__init__(gate.policy.context.workspace, max_output_chars=max_output_chars, cancelled=gate.cancelled, deadline=gate.deadline)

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
        return [{"name": "run_tests", "description": "提议隔离测试，等待可信本地入口预览并确认；本次调用不执行测试。", "parameters": {"type": "object", "properties": {"paths": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 32}, "start_directory": {"type": "string"}, "pattern": {"type": "string"}}, "required": ["paths"], "additionalProperties": False}}, {"name": "propose_patch", "description": "提议修改已有文本文件；必须提供当前完整文件哈希，等待可信本地审批后写入。", "parameters": {"type": "object", "properties": {"changes": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "object", "properties": {"path": {"type": "string"}, "base_sha256": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "base_sha256", "content"], "additionalProperties": False}}}, "required": ["changes"], "additionalProperties": False}}]

    def _tool_specs(self):
        specs = super()._tool_specs()
        for schema in self._controlled_schemas():
            name = schema["name"]
            specs.append(ToolSpec(**schema, execute=lambda args, name=name: self._execute_controlled(name, args), validator=lambda args, name=name: self._validate_controlled(name, args), execution_domain="execution_gate", approval="explicit_local"))
        return specs

    def _validate_controlled(self, name, args):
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
