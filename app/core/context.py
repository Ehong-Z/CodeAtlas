import copy
import json


class ContextBudget:
    def __init__(self, max_chars: int):
        if type(max_chars) is not int or max_chars <= 0:
            raise ValueError("The context budget must be a positive integer.")
        self.max_chars = max_chars
        self.used_chars = 0

    def pack(self, items):
        selected = []
        for item in items:
            encoded = json.dumps(item, ensure_ascii=False, allow_nan=False)
            cost = len(encoded) + (2 if self.used_chars else 0)
            if self.used_chars + cost > self.max_chars:
                continue
            selected.append(copy.deepcopy(item))
            self.used_chars += cost
        return selected
