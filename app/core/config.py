from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import stat
import tomllib

from app.core.paths import default_config_path, default_state_directory, resolve_workspace_root
from app.policy.paths import _check_existing_components


class ConfigurationError(ValueError):
    pass


MODEL_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
MODEL_PROTOCOLS = frozenset({"openai_chat", "openai_responses", "anthropic_messages", "gemini"})


@dataclass(frozen=True)
class CodeAtlasConfig:
    model_endpoint: str | None = None
    model_name: str = "codeatlas"
    model_timeout_seconds: float = 60.0
    max_model_turns: int = 8
    max_tool_calls: int = 16
    max_output_chars: int = 12000
    model_reasoning_effort: str | None = None
    model_protocol: str = "openai_chat"
    enabled_tools: tuple[str, ...] | None = None
    recovery_budget_file: str | None = None

    def __post_init__(self):
        if self.recovery_budget_file is not None and (not isinstance(self.recovery_budget_file, str)
                or not self.recovery_budget_file.strip() or "\x00" in self.recovery_budget_file
                or not Path(self.recovery_budget_file).is_absolute()):
            raise ConfigurationError("CODEATLAS_RECOVERY_BUDGET_FILE")
        if self.enabled_tools is not None and (not isinstance(self.enabled_tools, tuple) or any(not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) is None for name in self.enabled_tools) or len(set(self.enabled_tools)) != len(self.enabled_tools)):
            raise ConfigurationError("CODEATLAS_ENABLED_TOOLS")
        if not isinstance(self.model_protocol, str) or self.model_protocol not in MODEL_PROTOCOLS:
            raise ConfigurationError("CODEATLAS_MODEL_PROTOCOL")
        if self.model_endpoint is not None and (not isinstance(self.model_endpoint, str) or not self.model_endpoint.strip()):
            raise ConfigurationError("CODEATLAS_MODEL_ENDPOINT")
        if not isinstance(self.model_name, str) or not self.model_name.strip():
            raise ConfigurationError("CODEATLAS_MODEL_NAME")
        if self.model_reasoning_effort is not None and (not isinstance(self.model_reasoning_effort, str) or self.model_reasoning_effort not in MODEL_REASONING_EFFORTS):
            raise ConfigurationError("CODEATLAS_MODEL_REASONING_EFFORT")
        if type(self.model_timeout_seconds) not in (int, float) or not math.isfinite(self.model_timeout_seconds) or not 0 < self.model_timeout_seconds <= 600:
            raise ConfigurationError("CODEATLAS_MODEL_TIMEOUT_SECONDS")
        for name, value, maximum in (
            ("CODEATLAS_MAX_MODEL_TURNS", self.max_model_turns, 1000),
            ("CODEATLAS_MAX_TOOL_CALLS", self.max_tool_calls, 10000),
            ("CODEATLAS_MAX_OUTPUT_CHARS", self.max_output_chars, 1000000),
        ):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ConfigurationError(name)


def environment_value(values, name, default=None):
    if name in values:
        return values[name]
    return values.get(name.replace("CODEATLAS_", "CODING_"), default)


def load_codeatlas_config(environ: Mapping[str, str] | None = None) -> CodeAtlasConfig:
    values = dict(os.environ if environ is None else environ)

    def integer(name, default, maximum):
        raw = environment_value(values, name)
        if raw is None:
            return default
        if not isinstance(raw, str) or not re.fullmatch(r"[0-9]+", raw.strip()):
            raise ConfigurationError(name)
        value = int(raw)
        if not 1 <= value <= maximum:
            raise ConfigurationError(name)
        return value

    def timeout(name, default):
        raw = environment_value(values, name)
        if raw is None:
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise ConfigurationError(name) from None
        if not math.isfinite(value) or not 0 < value <= 600:
            raise ConfigurationError(name)
        return value

    endpoint = environment_value(values, "CODEATLAS_MODEL_ENDPOINT")
    if endpoint is not None and not isinstance(endpoint, str):
        raise ConfigurationError("CODEATLAS_MODEL_ENDPOINT")
    if endpoint is not None:
        endpoint = endpoint.strip()
        if not endpoint:
            raise ConfigurationError("CODEATLAS_MODEL_ENDPOINT")
    raw_name = environment_value(values, "CODEATLAS_MODEL_NAME", "codeatlas")
    if not isinstance(raw_name, str):
        raise ConfigurationError("CODEATLAS_MODEL_NAME")
    name = raw_name.strip()
    reasoning_effort = environment_value(values, "CODEATLAS_MODEL_REASONING_EFFORT")
    tool_names = environment_value(values, "CODEATLAS_ENABLED_TOOLS")
    if tool_names is not None and not isinstance(tool_names, str):
        raise ConfigurationError("CODEATLAS_ENABLED_TOOLS")
    if reasoning_effort is not None:
        if not isinstance(reasoning_effort, str):
            raise ConfigurationError("CODEATLAS_MODEL_REASONING_EFFORT")
        reasoning_effort = reasoning_effort.strip()
    return CodeAtlasConfig(
        model_endpoint=endpoint,
        model_name=name,
        model_timeout_seconds=timeout("CODEATLAS_MODEL_TIMEOUT_SECONDS", 60.0),
        max_model_turns=integer("CODEATLAS_MAX_MODEL_TURNS", 8, 1000),
        max_tool_calls=integer("CODEATLAS_MAX_TOOL_CALLS", 16, 10000),
        max_output_chars=integer("CODEATLAS_MAX_OUTPUT_CHARS", 12000, 1000000),
        model_reasoning_effort=reasoning_effort,
        model_protocol=environment_value(values, "CODEATLAS_MODEL_PROTOCOL", "openai_chat"),
        enabled_tools=None if tool_names is None else tuple(name.strip() for name in tool_names.split(",")) if tool_names.strip() else (),
        recovery_budget_file=environment_value(values, "CODEATLAS_RECOVERY_BUDGET_FILE"),
    )


def require_model_configuration(config: CodeAtlasConfig) -> None:
    if not config.model_endpoint:
        raise ConfigurationError("CODEATLAS_MODEL_ENDPOINT")


_CONFIG_ENV = {
    "recovery_budget_file": "CODEATLAS_RECOVERY_BUDGET_FILE",
    "enabled_tools": "CODEATLAS_ENABLED_TOOLS",
    "model_protocol": "CODEATLAS_MODEL_PROTOCOL",
    "model_endpoint": "CODEATLAS_MODEL_ENDPOINT",
    "model_name": "CODEATLAS_MODEL_NAME",
    "model_reasoning_effort": "CODEATLAS_MODEL_REASONING_EFFORT",
    "model_timeout_seconds": "CODEATLAS_MODEL_TIMEOUT_SECONDS",
    "max_model_turns": "CODEATLAS_MAX_MODEL_TURNS",
    "max_tool_calls": "CODEATLAS_MAX_TOOL_CALLS",
    "max_output_chars": "CODEATLAS_MAX_OUTPUT_CHARS",
    "workspace": "CODEATLAS_WORKSPACE",
    "state_dir": "CODEATLAS_STATE_DIR",
    "persist": "CODEATLAS_PERSIST",
    "sandbox_image_id": "CODEATLAS_SANDBOX_IMAGE_ID",
    "docker_executable": "CODEATLAS_DOCKER_EXECUTABLE",
    "execution_mode": "CODEATLAS_EXECUTION_MODE",
    "powershell_executable": "CODEATLAS_POWERSHELL_EXECUTABLE",
}
_INTEGER_SETTINGS = frozenset({"max_model_turns", "max_tool_calls", "max_output_chars"})


@dataclass(frozen=True)
class CliSettings:
    config: CodeAtlasConfig
    workspace: Path
    state_dir: Path | None
    default_state_dir: Path
    config_file: Path | None
    sources: dict[str, str]
    sandbox_image_id: str | None = None
    docker_executable: str | None = None
    execution_mode: str | None = None
    powershell_executable: str | None = None

    @property
    def persistence_enabled(self):
        return self.state_dir is not None


def _absolute_path(value, base, field):
    if not isinstance(value, (str, os.PathLike)):
        raise ConfigurationError(field)
    raw = os.fspath(value)
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ConfigurationError(field)
    path = Path(raw).expanduser()
    return Path(os.path.abspath(path if path.is_absolute() else base / path))


def _configuration_values(path, *, required):
    try:
        if not path.exists() and not path.is_symlink():
            if required:
                raise ConfigurationError("CODEATLAS_CONFIG")
            return {}, None
        _check_existing_components(path)
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > 65536:
            raise ConfigurationError("CODEATLAS_CONFIG")
        with path.open("rb") as stream:
            data = tomllib.loads(stream.read(65537).decode("utf-8"))
        if set(data) - {"codeatlas", "coding_agent"} or {"codeatlas", "coding_agent"} <= set(data):
            raise ConfigurationError("CODEATLAS_CONFIG")
        settings = data.get("codeatlas", data.get("coding_agent", {}))
        if not isinstance(settings, dict) or set(settings) - set(_CONFIG_ENV):
            raise ConfigurationError("CODEATLAS_CONFIG")
        for name, value in settings.items():
            if name == "enabled_tools":
                valid = isinstance(value, list) and all(isinstance(item, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", item) is not None for item in value)
            elif name == "persist":
                valid = type(value) is bool
            elif name in _INTEGER_SETTINGS:
                valid = type(value) is int
            elif name == "model_timeout_seconds":
                valid = type(value) in (int, float)
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid:
                raise ConfigurationError(_CONFIG_ENV[name])
        return settings, path
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigurationError("CODEATLAS_CONFIG") from None


def load_cli_settings(overrides=None, environ=None, *, config_path=None, cwd=None, default_persist=False):
    environment = dict(os.environ if environ is None else environ)
    arguments = {} if overrides is None else dict(overrides)
    if set(arguments) - set(_CONFIG_ENV):
        raise ConfigurationError("CLI_CONFIG")
    working_directory = Path.cwd() if cwd is None else Path(cwd)
    selected_config = config_path if config_path is not None else environment_value(environment, "CODEATLAS_CONFIG")
    explicit_config = selected_config is not None
    config_location = _absolute_path(selected_config, working_directory, "CODEATLAS_CONFIG") if explicit_config else default_config_path(environment)
    file_values, loaded_config = _configuration_values(config_location, required=explicit_config)
    selected = dict(file_values)
    sources = {name: "config_file" for name in selected}
    for name, variable in _CONFIG_ENV.items():
        legacy_variable = variable.replace("CODEATLAS_", "CODING_")
        if variable in environment or legacy_variable in environment:
            selected[name] = environment_value(environment, variable)
            sources[name] = "environment"
    for name, value in arguments.items():
        if value is not None:
            selected[name] = value
            sources[name] = "command_line"
    runtime_values = {}
    for name, variable in _CONFIG_ENV.items():
        if name not in CodeAtlasConfig.__dataclass_fields__ or name not in selected:
            continue
        value = selected[name]
        if name == "recovery_budget_file":
            base = config_location.parent if sources[name] == "config_file" else working_directory
            value = str(_absolute_path(value, base, variable))
        if name == "enabled_tools" and sources[name] != "environment":
            if not isinstance(value, list) or any(not isinstance(item, str) or re.fullmatch(r"[a-z][a-z0-9_]{0,63}", item) is None for item in value):
                raise ConfigurationError(variable)
            value = ",".join(value)
        if sources[name] != "environment":
            if name in _INTEGER_SETTINGS and type(value) is not int:
                raise ConfigurationError(variable)
            if name == "model_timeout_seconds" and type(value) not in (int, float):
                raise ConfigurationError(variable)
        runtime_values[variable] = str(value) if isinstance(value, (int, float)) else value
    config = load_codeatlas_config(runtime_values)

    def setting_path(name, default=None):
        if name not in selected:
            return default
        base = config_location.parent if sources[name] == "config_file" else working_directory
        return _absolute_path(selected[name], base, _CONFIG_ENV[name])

    workspace = resolve_workspace_root(setting_path("workspace", working_directory))
    default_state = default_state_directory(workspace, environment)
    state = setting_path("state_dir")
    persist = selected.get("persist")
    if sources.get("persist") == "environment":
        if not isinstance(persist, str) or persist.strip().lower() not in {"true", "false", "1", "0"}:
            raise ConfigurationError("CODEATLAS_PERSIST")
        persist = persist.strip().lower() in {"true", "1"}
    elif persist is not None and type(persist) is not bool:
        raise ConfigurationError("CODEATLAS_PERSIST")
    ranks = {"config_file": 1, "environment": 2, "command_line": 3}
    if state is not None and ranks.get(sources.get("state_dir", ""), 0) > ranks.get(sources.get("persist", ""), 0):
        persist = True
    if persist is None:
        persist = state is not None or default_persist
    if persist:
        state = state or default_state
    else:
        state = None
    if selected.get("execution_mode") not in {None, "disabled", "local", "docker"}:
        raise ConfigurationError("CODEATLAS_EXECUTION_MODE")
    for name in ("sandbox_image_id", "docker_executable", "powershell_executable"):
        value = selected.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigurationError(_CONFIG_ENV[name])
    return CliSettings(config, workspace, state, default_state, loaded_config, sources, selected.get("sandbox_image_id"), str(setting_path("docker_executable")) if selected.get("docker_executable") is not None else None, selected.get("execution_mode"), str(setting_path("powershell_executable")) if selected.get("powershell_executable") is not None else None)


CodingConfig = CodeAtlasConfig
load_coding_config = load_codeatlas_config
