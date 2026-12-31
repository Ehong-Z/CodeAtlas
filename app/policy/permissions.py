"""Declarative task permission profiles.

Profiles describe requested and effective limits. A backend must still prove
that it can enforce the selected profile before execution starts.
"""

from dataclasses import dataclass


class PermissionProfileError(ValueError):
    pass


@dataclass(frozen=True)
class ResourceLimits:
    cpu: int | None = None
    memory_mb: int | None = None
    pids: int | None = None
    timeout_seconds: int = 30
    output_bytes: int = 12000

    def __post_init__(self):
        for name in ("cpu", "memory_mb", "pids"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise PermissionProfileError(f"{name} must be a positive integer or null.")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 120:
            raise PermissionProfileError("timeout_seconds must be from 1 to 120.")
        if type(self.output_bytes) is not int or not 1024 <= self.output_bytes <= 20 * 1024 * 1024:
            raise PermissionProfileError("output_bytes is outside the allowed range.")


@dataclass(frozen=True)
class PermissionProfile:
    name: str
    readable_paths: tuple[str, ...] = (".",)
    writable_paths: tuple[str, ...] = ()
    denied_paths: tuple[str, ...] = (".git", ".env", ".codex")
    network: str = "none"
    shell: bool = False
    dependency_install: bool = False
    credentials: tuple[str, ...] = ()
    resources: ResourceLimits = ResourceLimits()

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip():
            raise PermissionProfileError("The permission profile name must not be empty.")
        for field_name in ("readable_paths", "writable_paths", "denied_paths", "credentials"):
            values = getattr(self, field_name)
            if not isinstance(values, tuple) or any(not isinstance(value, str) or not value.strip() for value in values):
                raise PermissionProfileError(f"{field_name} must be a tuple of nonempty strings.")
        if self.network not in {"none", "approved_targets", "any"}:
            raise PermissionProfileError("network must be none, approved_targets, or any.")
        if not isinstance(self.shell, bool) or not isinstance(self.dependency_install, bool):
            raise PermissionProfileError("shell and dependency_install must be booleans.")
        if not isinstance(self.resources, ResourceLimits):
            raise PermissionProfileError("resources must be ResourceLimits.")

    def export(self):
        return {
            "name": self.name,
            "readable_paths": list(self.readable_paths),
            "writable_paths": list(self.writable_paths),
            "denied_paths": list(self.denied_paths),
            "network": self.network,
            "shell": self.shell,
            "dependency_install": self.dependency_install,
            "credentials": list(self.credentials),
            "resources": {
                "cpu": self.resources.cpu,
                "memory_mb": self.resources.memory_mb,
                "pids": self.resources.pids,
                "timeout_seconds": self.resources.timeout_seconds,
                "output_bytes": self.resources.output_bytes,
            },
        }

    @staticmethod
    def _intersect_paths(parent, child):
        if "." in parent:
            return tuple(child)
        if "." in child:
            return tuple(parent)
        return tuple(sorted(set(parent) & set(child)))

    def intersect(self, child):
        if not isinstance(child, PermissionProfile):
            raise PermissionProfileError("Child permissions must be a PermissionProfile.")
        network_order = {"none": 0, "approved_targets": 1, "any": 2}
        resources = ResourceLimits(
            cpu=min(value for value in (self.resources.cpu, child.resources.cpu) if value is not None) if self.resources.cpu is not None and child.resources.cpu is not None else self.resources.cpu or child.resources.cpu,
            memory_mb=min(value for value in (self.resources.memory_mb, child.resources.memory_mb) if value is not None) if self.resources.memory_mb is not None and child.resources.memory_mb is not None else self.resources.memory_mb or child.resources.memory_mb,
            pids=min(value for value in (self.resources.pids, child.resources.pids) if value is not None) if self.resources.pids is not None and child.resources.pids is not None else self.resources.pids or child.resources.pids,
            timeout_seconds=min(self.resources.timeout_seconds, child.resources.timeout_seconds),
            output_bytes=min(self.resources.output_bytes, child.resources.output_bytes),
        )
        return PermissionProfile(
            name=f"{self.name}∩{child.name}",
            readable_paths=self._intersect_paths(self.readable_paths, child.readable_paths),
            writable_paths=self._intersect_paths(self.writable_paths, child.writable_paths),
            denied_paths=tuple(sorted(set(self.denied_paths) | set(child.denied_paths))),
            network=min((self.network, child.network), key=lambda value: network_order[value]),
            shell=self.shell and child.shell,
            dependency_install=self.dependency_install and child.dependency_install,
            credentials=tuple(sorted(set(self.credentials) & set(child.credentials))),
            resources=resources,
        )


def permission_profile(name: str) -> PermissionProfile:
    if name == "readonly":
        return PermissionProfile(name="readonly")
    if name == "restricted_development":
        return PermissionProfile(
            name=name,
            readable_paths=(".",),
            writable_paths=("app", "tests", ".codeatlas-tmp"),
            resources=ResourceLimits(cpu=1, memory_mb=256, pids=64),
        )
    if name == "custom":
        return PermissionProfile(name="custom")
    raise PermissionProfileError("Unknown permission profile.")
