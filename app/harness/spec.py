from dataclasses import dataclass


@dataclass(frozen=True)
class AgentSpec:
    max_model_turns: int = 8
    max_tool_calls: int = 16
    max_output_chars: int = 12000
    max_repair_attempts: int = 2

    def __post_init__(self):
        for name, value, maximum in (("max_model_turns", self.max_model_turns, 1000), ("max_tool_calls", self.max_tool_calls, 10000), ("max_output_chars", self.max_output_chars, 1000000)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name}必须是有效正整数。")
        if type(self.max_repair_attempts) is not int or not 0 <= self.max_repair_attempts <= 10:
            raise ValueError("max_repair_attempts必须是0到10的整数。")
