from abc import ABC, abstractmethod


class ExecutionBackend(ABC):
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
        return {"status": "unavailable", "execution_enabled": False, "error": {"code": "isolation_unavailable", "message": "未配置可用的强制隔离后端。"}}

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        return self.check()
