from collections.abc import Callable
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class ReadOnlyOperations:
    list_files: Callable | None = None
    read_file: Callable | None = None
    search_text: Callable | None = None
    git_status: Callable | None = None
    git_diff: Callable | None = None

    def __post_init__(self):
        if any(value is not None and not callable(value) for value in (getattr(self, field.name) for field in fields(self))):
            raise TypeError("只读 operations 必须是可信宿主可调用对象。")

    def resolve(self, name, default):
        operation = getattr(self, name, None)
        return default if operation is None else operation
