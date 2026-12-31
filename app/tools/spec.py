from copy import deepcopy
from dataclasses import dataclass
from collections.abc import Callable

READ_ONLY_BOUNDARY = ("host_read_only", "workspace", "none", "none", "none", "none", "not_required")
CONTROLLED_BOUNDARIES = {
    "run_command": ("execution_gate", "host_user", "host_user", "inherited", "local_except_model_keys", "explicit_local", "process_tree_terminated"),
    "propose_patch": ("execution_gate", "workspace", "workspace_existing_text", "none", "none", "explicit_local", "partial_outcome_unknown"),
    "run_tests": ("execution_gate", "workspace_snapshot", "container_tmpfs", "none", "none", "explicit_local", "container_removed"),
}

class ToolRegistryError(ValueError):
    pass


def validate_shape(value, schema):
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise ToolRegistryError("Tool arguments must be a JSON object.")
        properties = schema.get("properties", {})
        if set(value) - set(properties):
            raise ToolRegistryError("Tool arguments contain unknown fields.")
        if set(schema.get("required", ())) - set(value):
            raise ToolRegistryError("Required tool arguments are missing.")
        for key, item in value.items():
            validate_shape(item, properties[key])
    elif kind == "array":
        if not isinstance(value, list) or not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise ToolRegistryError("Invalid tool array argument.")
        for item in value:
            validate_shape(item, schema["items"])
    elif kind == "string":
        if not isinstance(value, str):
            raise ToolRegistryError("Tool arguments must be strings.")
    elif kind == "integer":
        if type(value) is not int or value < schema.get("minimum", 1):
            raise ToolRegistryError("Tool arguments must be positive integers.")
    else:
        raise ToolRegistryError("Unsupported tool argument type.")


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict
    execute: Callable
    validator: Callable | None = None
    execution_domain: str = "host_read_only"
    approval: str = "none"
    output_contract: str = "codeatlas-tool-result/v1"
    read_scope: str = "undeclared"
    write_scope: str = "undeclared"
    network: str = "undeclared"
    credentials: str = "undeclared"
    cleanup: str = "undeclared"
    version: str = "1"
    allowed_in_plan: bool = False
    allowed_in_subagent: bool = False
    error_contract: str = "codeatlas-tool-error/v1"
    test_entrypoint: str = "tests.test_registry"

    def manifest(self):
        """Describe requirements; declarations never grant execution authority."""
        return {
            **self.schema(), "version": self.version,
            "capabilities": dict(zip(
                ("execution_domain", "read_scope", "write_scope", "network", "credentials", "approval", "cleanup"),
                self.boundary(), strict=True,
            )),
            "output_contract": self.output_contract, "error_contract": self.error_contract,
            "allowed_in_plan": self.allowed_in_plan and self.boundary() == READ_ONLY_BOUNDARY,
            "allowed_in_subagent": self.allowed_in_subagent,
            "health_check": "registry_boundary_check", "test_entrypoint": self.test_entrypoint,
        }

    def boundary(self):
        return (self.execution_domain, self.read_scope, self.write_scope, self.network, self.credentials, self.approval, self.cleanup)

    def schema(self):
        return {"name": self.name, "description": self.description, "parameters": deepcopy(self.parameters)}

    def validate(self, arguments):
        validate_shape(arguments, self.parameters)
        if self.validator is not None:
            self.validator(arguments)


def register_specs(specs):
    registered = {}
    for spec in specs:
        if not isinstance(spec, ToolSpec) or not spec.name or spec.name in registered:
            raise ToolRegistryError("Invalid or duplicate tool name.")
        if any(not isinstance(value, str) or not value.strip() for value in (spec.version, spec.output_contract, spec.error_contract, spec.test_entrypoint)) or type(spec.allowed_in_plan) is not bool or type(spec.allowed_in_subagent) is not bool:
            raise ToolRegistryError("Invalid tool manifest.")
        registered[spec.name] = spec
    return registered
