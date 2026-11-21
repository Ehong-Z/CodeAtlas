from copy import deepcopy
from dataclasses import dataclass
from collections.abc import Callable


class ToolRegistryError(ValueError):
    pass


def validate_shape(value, schema):
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise ToolRegistryError("工具参数必须是JSON对象。")
        properties = schema.get("properties", {})
        if set(value) - set(properties):
            raise ToolRegistryError("工具参数包含未知字段。")
        if set(schema.get("required", ())) - set(value):
            raise ToolRegistryError("工具参数缺少必填字段。")
        for key, item in value.items():
            validate_shape(item, properties[key])
    elif kind == "array":
        if not isinstance(value, list) or not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise ToolRegistryError("工具数组参数无效。")
        for item in value:
            validate_shape(item, schema["items"])
    elif kind == "string":
        if not isinstance(value, str):
            raise ToolRegistryError("工具参数必须是字符串。")
    elif kind == "integer":
        if type(value) is not int or value < schema.get("minimum", 1):
            raise ToolRegistryError("工具参数必须是正整数。")
    else:
        raise ToolRegistryError("不支持的工具参数类型。")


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
            raise ToolRegistryError("工具名称无效或重复。")
        registered[spec.name] = spec
    return registered
