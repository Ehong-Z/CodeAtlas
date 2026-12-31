from copy import deepcopy
import unittest

from app.agent.usage import ObservedModel, checked_observation, normalize_usage, summarize


def observation(identifier="request-1", *, raw=None, protocol="openai_chat", **changes):
    return {"request_id": identifier, "task_id": "task", "agent": "main", "model": "fixture",
            "protocol": protocol, "timestamp": "2026-12-30T10:00:00+00:00",
            "status": "completed", "duration_ms": 1, **normalize_usage(raw, protocol), **changes}


def identity():
    return {"task_id": "task", "agent": "main", "model": "fixture", "protocol": "openai_chat"}


class UsageObservationTests(unittest.TestCase):
    def test_missing_usage_is_distinct_from_reported_zero(self):
        missing = normalize_usage(None, "openai_chat")
        zero = normalize_usage({"prompt_tokens": 0, "completion_tokens": 0}, "openai_chat")
        self.assertIsNone(missing["input_tokens"])
        self.assertEqual(missing["completeness"], "unknown")
        self.assertEqual(zero["input_tokens"], 0)
        self.assertEqual(zero["output_tokens"], 0)
        self.assertEqual(zero["completeness"], "complete")
        self.assertIsNone(normalize_usage({"prompt_tokens": True}, "openai_chat")["input_tokens"])

    def test_protocol_cache_semantics_do_not_double_count_tokens(self):
        records = [
            observation(raw={"prompt_tokens": 100, "completion_tokens": 10,
                             "prompt_tokens_details": {"cached_tokens": 40}}),
            observation("request-2", protocol="anthropic_messages", raw={
                "input_tokens": 60, "output_tokens": 10,
                "cache_read_input_tokens": 40, "cache_creation_input_tokens": 5}),
            observation("request-3", protocol="gemini", raw={
                "promptTokenCount": 100, "candidatesTokenCount": 10, "cachedContentTokenCount": 40}),
        ]
        self.assertEqual([summarize([record])["confirmed_total"] for record in records], [110, 115, 110])
        self.assertEqual(summarize(records)["confirmed_total"], 335)

    def test_progress_and_terminal_records_count_one_request(self):
        started = observation(status="running")
        partial = observation(status="running", raw={"prompt_tokens": 7})
        failed = observation(status="failed", raw={"prompt_tokens": 7})
        summary = summarize([started, partial, failed, failed, started])
        self.assertEqual(summary["requests"], 1)
        self.assertEqual(summary["confirmed_total"], 7)
        self.assertEqual(summary["records"][0]["status"], "failed")
        self.assertEqual(summary["classes"], {"partial": 1})

    def test_observation_projection_drops_bodies_and_rejects_invalid_identity(self):
        record = observation(raw={"prompt_tokens": 3, "completion_tokens": 2},
                             prompt="PRIVATE-PROMPT", response="PRIVATE-RESPONSE", secret="PRIVATE-KEY")
        projected = checked_observation(record)
        self.assertNotIn("PRIVATE-", str(projected))
        for changes in ({"request_id": "bad\nidentity"}, {"model": "x" * 201}, {"status": "arbitrary"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                checked_observation({**record, **changes})

    def test_completion_finalizes_without_retaining_bodies(self):
        class Model:
            def complete(self, messages, tools):
                return {"usage": {"prompt_tokens": 3, "completion_tokens": 2},
                        "content": "PRIVATE-RESPONSE"}

        events = []
        model = Model()
        wrapper = ObservedModel(model, lambda event: events.append(deepcopy(event)), identity)
        self.assertFalse(callable(wrapper.stream))
        response = wrapper.complete([{"role": "user", "content": "PRIVATE-PROMPT"}])
        self.assertEqual(response["content"], "PRIVATE-RESPONSE")
        self.assertEqual(events[-1]["usage_observation"]["status"], "completed")
        self.assertEqual(summarize(event["usage_observation"] for event in events)["requests"], 1)
        self.assertNotIn("PRIVATE-", str(events))
        self.assertIsNone(model._usage_observer)

    def test_failed_stream_keeps_partial_usage_and_restores_previous_observer(self):
        class Model:
            def stream(self, messages, tools):
                self._usage_observer({"prompt_tokens": 7})
                yield {"type": "delta", "text": "PRIVATE-RESPONSE"}
                raise RuntimeError("transport interrupted")

        events = []
        model = Model()
        previous = object()
        model._usage_observer = previous
        wrapper = ObservedModel(model, lambda event: events.append(deepcopy(event)), identity)
        stream = wrapper.stream([{"role": "user", "content": "PRIVATE-PROMPT"}])
        next(stream)
        with self.assertRaisesRegex(RuntimeError, "transport interrupted"):
            next(stream)
        self.assertIs(model._usage_observer, previous)
        summary = summarize(event["usage_observation"] for event in events)
        self.assertEqual(summary["confirmed_total"], 7)
        self.assertEqual(summary["records"][0]["status"], "failed")
        self.assertNotIn("PRIVATE-", str(events))

    def test_closing_stream_retains_interrupted_usage_and_closes_generator(self):
        closed = []

        class Model:
            def stream(self, messages, tools):
                try:
                    self._usage_observer({"prompt_tokens": 5})
                    yield {"type": "delta", "text": "PRIVATE-RESPONSE"}
                finally:
                    closed.append(True)

        events = []
        model = Model()
        wrapper = ObservedModel(model, lambda event: events.append(deepcopy(event)), identity)
        stream = wrapper.stream([])
        next(stream)
        stream.close()
        self.assertEqual(closed, [True])
        self.assertEqual(events[-1]["usage_observation"]["status"], "interrupted")
        self.assertEqual(events[-1]["usage_observation"]["input_tokens"], 5)
        self.assertIsNone(model._usage_observer)


if __name__ == "__main__":
    unittest.main()
