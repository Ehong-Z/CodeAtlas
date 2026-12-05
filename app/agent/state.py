from dataclasses import dataclass, field


@dataclass
class RunResult:
    run_id: str
    status: str
    is_complete: bool
    answer: str | None = None
    model_calls: int = 0
    tool_calls: int = 0
    messages: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    error_code: str | None = None
    repair_attempts: int = 0
    completion_report: dict | None = None
    session_id: str | None = None
