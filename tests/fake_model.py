import copy

from app.models.messages import parse_response
from app.models.model import ModelError


class FakeModel:
    def __init__(self, responses):
        self.responses = [copy.deepcopy(item) for item in responses]
        self.requests = []

    def complete(self, messages, tools=None, *, max_tokens=None):
        self.requests.append(copy.deepcopy(messages))
        if not self.responses:
            raise ModelError("假模型没有更多响应。")
        return copy.deepcopy(self.responses.pop(0))

    def stream(self, messages, tools=None, *, max_tokens=None):
        response = self.complete(messages, tools, max_tokens=max_tokens)
        message = parse_response(response)["message"]
        if message.get("content"):
            yield {"type": "delta", "text": message["content"]}
        for index, call in enumerate(message.get("tool_calls", [])):
            yield {**copy.deepcopy(call), "type": "tool_call_delta", "index": index}
        yield {"type": "done", "finish_reason": response["choices"][0]["finish_reason"], "usage": response.get("usage"), **({"provider_state": copy.deepcopy(message["provider_state"])} if "provider_state" in message else {})}
