from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionContext:
    owner: str
    operation_id: str
    session_id: str
    record_resource: Callable[[dict], None]


_EXECUTION_CONTEXT: ContextVar[ExecutionContext | None] = ContextVar("execution_context", default=None)


@contextmanager
def execution_context(context):
    token = _EXECUTION_CONTEXT.set(context)
    try:
        yield
    finally:
        _EXECUTION_CONTEXT.reset(token)


def current_execution_context():
    return _EXECUTION_CONTEXT.get()


class ExecutionBackend(ABC):
    def capabilities(self):
        identity = self.identity()
        return {"execution": identity.get("name") != "unavailable", "isolation": bool(identity.get("isolation", False)),
                "network": identity.get("network", "unknown"), "host_mounts": identity.get("host_mounts"),
                "resource_limits": {}, "credentials_injected": False, "fallback_allowed": False}

    def inspect_resource(self, resource):
        return {"status": "unavailable", "error": {"code": "resource_recovery_unsupported"}}

    def cleanup_resource(self, resource):
        return {"status": "unknown", "cleanup_confirmed": False, "error": {"code": "resource_recovery_unsupported"}}

    def run_command(self, workspace, arguments, *, cancelled=None, deadline=None):
        return {"status": "unavailable", "error": {"code": "local_execution_disabled"}}

    @abstractmethod
    def identity(self):
        raise NotImplementedError

    @abstractmethod
    def check(self):
        raise NotImplementedError

    @abstractmethod
    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        raise NotImplementedError


class UnavailableBackend(ExecutionBackend):
    def identity(self):
        return {"name": "unavailable", "isolation": False}

    def check(self):
        return {"status": "unavailable", "execution_enabled": False, "error": {"code": "isolation_unavailable", "message": "No available enforced isolation backend is configured."}}

    def capabilities(self):
        return {"execution": False, "isolation": False, "network": "none", "host_mounts": False,
                "resource_limits": {}, "credentials_injected": False, "fallback_allowed": False}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        return self.check()
