from __future__ import annotations

from contextlib import contextmanager
import json
import time

from app.policy.paths import PathPolicyError, resolve_workspace_path, resolve_workspace_root
from app.models.messages import ProtocolError, decode_arguments
from app.tools.filesystem import list_files, read_file
from app.tools.git import git_status
from app.tools.git_diff import git_diff
from app.tools.rules import RuleLoadError, load_project_rules
from app.tools.search import search_text
from app.tools.operations import ReadOnlyOperations
from app.tools.spec import READ_ONLY_BOUNDARY, ToolRegistryError, ToolSpec, register_specs
from app.tools.results import project_tool_result
from app.models.redaction import redact_value
from app.agent.skills import SkillStore


class ReadOnlyToolRegistry:
    def __init__(self, workspace_root, *, max_output_chars=12000, cancelled=None, deadline=None, operations=None, artifact_store=None, extra_tools=(), skills=None, enabled_tools=None):
        if type(max_output_chars) is not int or not 1 <= max_output_chars <= 1_000_000:
            raise ValueError("max_output_chars must be a valid positive integer.")
        self.workspace_root = resolve_workspace_root(workspace_root)
        self.max_output_chars = max_output_chars
        self.cancelled = cancelled or (lambda: False)
        self.deadline = deadline
        if operations is not None and not isinstance(operations, ReadOnlyOperations):
            raise TypeError("operations must be ReadOnlyOperations supplied by the trusted host.")
        self._operations = operations or ReadOnlyOperations()
        self._recorder = None
        self.artifact_store = artifact_store
        self.execution_context = None
        self._progress = None
        self.skills = skills if skills is not None else SkillStore(self.workspace_root)
        extra_tools = register_specs([*self.skills.tool_specs(min(8192, max_output_chars), self.report_progress), *extra_tools])
        if any(not callable(spec.execute) or any(not value or value == "undeclared" for value in spec.boundary()) for spec in extra_tools.values()):
            raise ToolRegistryError("Extension tools must declare complete execution boundaries and an execution function.")
        self._extra_boundaries = {name: spec.boundary() for name, spec in extra_tools.items()}
        self._specs = register_specs([*self._tool_specs(), *extra_tools.values()])
        if enabled_tools is not None:
            selected = frozenset(enabled_tools)
            if selected - self._specs.keys():
                raise ToolRegistryError("The enabled list contains unregistered tools.")
            self._specs = {name: spec for name, spec in self._specs.items() if name in selected}
        self._restrictions = []

    def manifests(self):
        return [spec.manifest() for spec in self._specs.values()]

    def registry_boundary_check(self):
        return {name: self._execution_allowed(spec) for name, spec in self._specs.items()}

    @contextmanager
    def restrict_tools(self, names, check=None):
        """Narrow advertised and callable tools for one trusted host turn."""
        self._restrictions.append((frozenset(names), check))
        try:
            yield self
        finally:
            self._restrictions.pop()

    @contextmanager
    def bind_context(self, *, run_id, call_id, on_progress=None):
        if any(not isinstance(value, str) or not value or len(value) > 128 for value in (run_id, call_id)) or (on_progress is not None and not callable(on_progress)):
            raise ValueError("invalid_tool_context")
        original, progress = self.execution_context, self._progress
        self.execution_context = {"run_id": run_id, "call_id": call_id, "workspace": str(self.workspace_root)}
        self._progress = on_progress
        try:
            yield self
        finally:
            self.execution_context, self._progress = original, progress

    def report_progress(self, value):
        if self.execution_context is None or self._progress is None or not isinstance(value, dict):
            return
        event = {"type": "tool_progress", **self.execution_context}
        if isinstance(value.get("text"), str):
            event["text"] = value["text"][:1024]
        try:
            self._progress(redact_value(event))
        except Exception:
            pass

    def attach_recorder(self, recorder):
        if recorder is not None and not (hasattr(recorder, "emit") or hasattr(recorder, "append_event")):
            raise TypeError("recorder must provide emit or append_event.")
        self._recorder = recorder
        return self

    @contextmanager
    def bind_cancellation(self, cancelled):
        if not callable(cancelled):
            raise TypeError("cancelled must be callable.")
        original = self.cancelled
        self.cancelled = lambda: original() or cancelled()
        try:
            yield self
        finally:
            self.cancelled = original

    def schemas(self):
        return [spec.schema() for spec in self._specs.values() if all(spec.name in names for names, _ in self._restrictions)]

    def _tool_specs(self):
        specs = [ToolSpec(**schema, execute=lambda args, name=schema["name"]: self._execute_read_only(name, args), read_scope="workspace", write_scope="none", network="none", credentials="none", cleanup="not_required", allowed_in_plan=True, allowed_in_subagent=True) for schema in self._read_only_schemas()]
        return specs

    def _read_only_schemas(self):
        return [
            {"name": "list_files", "description": "List nonsensitive files within the authorized workspace.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "max_entries": {"type": "integer", "minimum": 1}}, "additionalProperties": False}},
            {"name": "read_file", "description": "Read UTF-8 text files within the authorized workspace.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "max_bytes": {"type": "integer", "minimum": 1}, "start_line": {"type": "integer", "minimum": 1}, "max_lines": {"type": "integer", "minimum": 1}}, "required": ["path"], "additionalProperties": False}},
            {"name": "search_text", "description": "Search text within the authorized workspace.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "path": {"type": "string"}, "max_results": {"type": "integer", "minimum": 1}, "max_files": {"type": "integer", "minimum": 1}}, "required": ["query"], "additionalProperties": False}},
            {"name": "git_status", "description": "Inspect Git status for the authorized workspace.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"name": "git_diff", "description": "Inspect safely filtered staged and worktree diffs; untracked files return paths only.", "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
            {"name": "rules", "description": "Load AGENTS.md rules scoped to the target path.", "parameters": {"type": "object", "properties": {"target": {"type": "string"}}, "additionalProperties": False}},
        ]

    def execute(self, name: str, arguments) -> dict:
        started = time.monotonic()
        self._record("tool_started", tool_name=name)
        try:
            if not isinstance(name, str) or not name.strip():
                raise ToolRegistryError("Invalid tool name.")
            args = decode_arguments(arguments) if isinstance(arguments, str) else arguments
            if not isinstance(args, dict):
                raise ProtocolError("Tool arguments must be a JSON object.")
            self._check_abort()
            self._validate_args(name, args)
            self.report_progress({"text": "Tool processing started."})
            result = self._dispatch(name, args)
        except ProtocolError as error:
            result = self._denied("invalid_arguments", str(error))
        except (ToolRegistryError, PathPolicyError, RuleLoadError, ValueError, OSError) as error:
            code = self._error_code(error)
            result = {"status": code if code in {"cancelled", "timeout"} else "denied", "error": {"code": code, "message": str(error)}}
        result = self._bound_result(result)
        self.report_progress({"text": "Tool processing finished."})
        payload = {"tool_name": name, "status": result.get("status"), "elapsed_ms": round((time.monotonic() - started) * 1000, 3)}
        if "error" in result:
            payload["error_code"] = result["error"]["code"]
        self._record("tool_finished", **payload)
        return result

    def _bound_result(self, result):
        if self.artifact_store is not None:
            projection = project_tool_result(result, max_model_chars=min(8192, self.max_output_chars), artifact_store=self.artifact_store)
            value = projection["model"]
            if projection.get("artifact_error"):
                value["artifact_error"] = projection["artifact_error"]
            return value
        try:
            serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            result = {"status": "error", "error": {"code": "invalid_tool_result"}}
            serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if len(serialized) > self.max_output_chars:
            return {"status": "budget_exhausted", "error": {"code": "output_budget_exhausted"}}
        return result

    def _dispatch(self, name, args):
        spec = self._specs.get(name)
        if spec is None:
            return self._denied("unknown_tool", f"Unknown tool: {name}")
        for names, check in self._restrictions:
            if name not in names or (check is not None and not check(name, args)):
                return self._denied("plan_scope_denied", "The current plan phase, capabilities, or path scope does not permit this tool call.")
        if not self._execution_allowed(spec):
            return self._denied("execution_domain_denied", "Tool execution domain or approval contract mismatch.")
        result = spec.execute(args)
        if name in self._extra_boundaries:
            self._check_abort()
        return result

    def _execution_allowed(self, spec):
        if spec.name in self._extra_boundaries:
            return spec.boundary() == self._extra_boundaries[spec.name]
        return spec.name in {schema["name"] for schema in self._read_only_schemas()} and spec.boundary() == READ_ONLY_BOUNDARY

    def _execute_read_only(self, name, args):
        if name == "list_files":
            return self._invoke_operation(name, list_files, args, args.get("path", "."), max_entries=args.get("max_entries", 200), cancelled=self.cancelled, deadline=self.deadline)
        if name == "read_file":
            return self._invoke_operation(name, read_file, args, args["path"], max_bytes=args.get("max_bytes", min(128 * 1024, self.max_output_chars * 4)), start_line=args.get("start_line", 1), max_lines=args.get("max_lines", 2000), cancelled=self.cancelled, deadline=self.deadline)
        if name == "search_text":
            return self._invoke_operation(name, search_text, args, args["query"], args.get("path", "."), max_results=args.get("max_results", 100), max_files=args.get("max_files", 200), max_output_chars=self.max_output_chars, cancelled=self.cancelled, deadline=self.deadline)
        if name == "git_status":
            return self._invoke_operation(name, git_status, args, timeout_seconds=5, cancelled=self.cancelled, deadline=self.deadline)
        if name == "git_diff":
            return self._invoke_operation(name, git_diff, args, max_output_chars=self.max_output_chars, timeout_seconds=5, cancelled=self.cancelled, deadline=self.deadline)
        if name == "rules":
            return load_project_rules(self.workspace_root, args.get("target", "."))
        return self._denied("unknown_tool", f"Unknown tool: {name}")

    def _invoke_operation(self, name, default, arguments, *positional, **options):
        operation = self._operations.resolve(name, default)
        if operation is not default:
            expect = {"read_file": "file", "list_files": "directory"}.get(name)
            resolve_workspace_path(self.workspace_root, arguments.get("path", "."), expect=expect)
        self._check_abort()
        result = operation(self.workspace_root, *positional, **options)
        self._check_abort()
        return result

    def _validate_args(self, name, args):
        spec = self._specs.get(name)
        if spec is not None:
            spec.validate(args)

    def _check_abort(self):
        if self.cancelled():
            raise ToolRegistryError("Operation cancelled.")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise ToolRegistryError("Operation time budget exceeded.")

    @staticmethod
    def _error_code(error):
        if isinstance(error, PathPolicyError):
            return error.code
        message = str(error).casefold()
        if "cancelled" in message or "取消" in message:
            return "cancelled"
        if any(term in message for term in ("time budget", "timed out", "时间预算", "超时")):
            return "timeout"
        return "invalid_arguments"

    @staticmethod
    def _denied(code, message):
        return {"status": code if code in {"cancelled", "timeout"} else "denied", "error": {"code": code, "message": message}}

    def _record(self, event_type, **payload):
        if self._recorder is None:
            return
        if self.execution_context is not None:
            payload = {**payload, **{key: value for key, value in self.execution_context.items() if key != "workspace"}}
        if hasattr(self._recorder, "emit"):
            self._recorder.emit(event_type, **payload)
        else:
            self._recorder.append_event(event_type, **payload)

