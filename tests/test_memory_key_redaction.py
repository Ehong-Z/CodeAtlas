import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from app.runtime import redaction


class MemoryKeyRedactionTests(unittest.TestCase):
    def test_memory_key_is_redacted_across_every_stream_boundary(self):
        secret = "sk-memory-7A-EXAMPLE-credentials"
        for boundary in range(1, len(secret)):
            with self.subTest(boundary=boundary), redaction.redaction_secrets(secret):
                sanitizer = redaction.StreamingRedactor()
                result = sanitizer.feed("Before " + secret[:boundary])
                result += sanitizer.feed(secret[boundary:] + " after")
                result += sanitizer.finish()
                self.assertEqual(result, "Before <redacted> after")

    def test_structured_and_nested_json_use_memory_key(self):
        secret = "private-memory-key-for-test"
        with redaction.redaction_secrets(secret):
            value = {"content": secret, "nested": json.dumps({"message": secret})}
            result = redaction.redact_serialized_text(json.dumps(value))
            self.assertNotIn(secret, result)
            self.assertEqual(redaction.redact_value({"text": secret}), {"text": "<redacted>"})

    def test_memory_key_is_redacted_from_nested_dictionary_keys(self):
        secret = "sk-memory-dictionary-key-for-test"
        source = {
            secret: "root value",
            "nested": [{f"prefix-{secret}-suffix": ({secret: "nested value"},)}],
            7: {("ordinary", 1): secret},
        }
        with patch.dict("os.environ", {}, clear=True), redaction.redaction_secrets(secret):
            result = redaction.redact_value(source)
        self.assertEqual(result, {
            "<redacted>": "root value",
            "nested": [{"prefix-<redacted>-suffix": ({"<redacted>": "nested value"},)}],
            7: {("ordinary", 1): "<redacted>"},
        })
        self.assertNotIn(secret, repr(result))
        self.assertIn(secret, source)
        self.assertIn(f"prefix-{secret}-suffix", source["nested"][0])

    def test_nested_context_restores_previous_values_after_error(self):
        with patch.dict("os.environ", {}, clear=True):
            with redaction.redaction_secrets("outer-memory-value"):
                with self.assertRaises(RuntimeError):
                    with redaction.redaction_secrets("inner-memory-value"):
                        self.assertEqual(redaction.redact_text("outer-memory-value inner-memory-value"), "<redacted> <redacted>")
                        raise RuntimeError("expected")
                self.assertEqual(redaction.redact_text("outer-memory-value inner-memory-value"), "<redacted> inner-memory-value")
            self.assertEqual(redaction.redact_text("outer-memory-value"), "outer-memory-value")

    def test_memory_key_contexts_are_isolated_between_threads(self):
        barrier = threading.Barrier(2)

        def sanitize(own, other):
            with redaction.redaction_secrets(own):
                barrier.wait(timeout=5)
                return redaction.redact_text(own + " " + other)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(sanitize, "memory-one", "memory-two")
            second = pool.submit(sanitize, "memory-two", "memory-one")
            self.assertEqual(first.result(timeout=10), "<redacted> memory-two")
            self.assertEqual(second.result(timeout=10), "<redacted> memory-one")

    def test_environment_and_memory_values_are_both_protected(self):
        with patch.dict("os.environ", {"CODEATLAS_MODEL_API_KEY": "environment-value"}, clear=True):
            with redaction.redaction_secrets(None, "memory-value"):
                self.assertEqual(redaction.redact_text("environment-value memory-value"), "<redacted> <redacted>")


if __name__ == "__main__":
    unittest.main()
