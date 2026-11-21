import json
import os
import unittest
from unittest.mock import patch

from app.runtime import redaction


class RedactionTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "", "CODING_MODEL_API_KEY": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def stream(self, chunks):
        sanitizer = redaction.StreamingRedactor()
        output = [sanitizer.feed(chunk) for chunk in chunks]
        output.append(sanitizer.finish())
        return "".join(output)

    def test_ordinary_text_is_emitted_without_waiting_for_end(self):
        sanitizer = redaction.StreamingRedactor()
        self.assertEqual(sanitizer.feed("first"), "first")
        self.assertEqual(sanitizer.feed("second"), "second")
        self.assertEqual(sanitizer.finish(), "")

    def test_configured_credentials_are_hidden_at_every_chunk_boundary(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-new-key-123", "CODING_MODEL_API_KEY": "fixture-old-key-456"}):
            for secret in ("fixture-new-key-123", "fixture-old-key-456"):
                source = f"before {secret} after"
                for boundary in range(len(source) + 1):
                    with self.subTest(secret=secret, boundary=boundary):
                        self.assertEqual(self.stream([source[:boundary], source[boundary:]]), "before <redacted> after")

    def test_assignment_credentials_are_hidden_for_every_split(self):
        fixtures = (
            ("api_key=private-value; next", "api_key=<redacted>; next"),
            ("OPENAI_API_KEY = private-value", "OPENAI_API_KEY = <redacted>"),
            ("token: private-value, next", "token: <redacted>, next"),
            ("Authorization: Bearer private-value\nnext", "Authorization: Bearer <redacted>\nnext"),
            ("AUTHORIZATION : Basic private-value\nnext", "AUTHORIZATION : Basic <redacted>\nnext"),
            ('{"api_key": "private value"}', '{"api_key": "<redacted>"}'),
            ("api-key : 'private value'; next", "api-key : '<redacted>'; next"),
        )
        for source, expected in fixtures:
            for boundary in range(len(source) + 1):
                with self.subTest(source=source, boundary=boundary):
                    self.assertEqual(self.stream([source[:boundary], source[boundary:]]), expected)
            self.assertEqual(self.stream(list(source)), expected)

    def test_partial_credential_names_and_secrets_are_preserved_when_innocent(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-key-complete"}):
            source = "tokenizer authentic api_keys incomplete fixture-key"
            self.assertEqual(self.stream(list(source)), source)

    def test_multiple_and_overlapping_credentials_are_redacted(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-long-secret", "CODING_MODEL_API_KEY": "fixture-long"}):
            self.assertEqual(self.stream(list("fixture-long-secret fixture-long token=unknown")), "<redacted> <redacted> token=<redacted>")

    def test_very_long_credential_is_discarded_and_output_resumes_at_delimiter(self):
        sanitizer = redaction.StreamingRedactor()
        self.assertEqual(sanitizer.feed("token="), "token=")
        self.assertEqual(sanitizer.feed("a" * 10000), "<redacted>")
        for unused in range(20):
            self.assertEqual(sanitizer.feed("b" * 10000), "")
        self.assertEqual(sanitizer.feed(" next"), " next")
        self.assertEqual(sanitizer.finish(), "")

    def test_quoted_value_with_escaped_quote_does_not_release_secret_suffix(self):
        source = '{"token": "first\\"private suffix", "other": "safe"}'
        expected = '{"token": "<redacted>", "other": "safe"}'
        self.assertEqual(self.stream(list(source)), expected)

    def test_redact_text_uses_the_same_credential_rules(self):
        with patch.dict(os.environ, {"CODEATLAS_MODEL_API_KEY": "fixture-key"}):
            self.assertEqual(redaction.redact_text("fixture-key token=unknown"), "<redacted> token=<redacted>")

    def test_nested_values_are_redacted_without_modifying_metadata_or_source(self):
        source = {"type": "model_delta", "items": ["token=private", {"code": 3}], "tuple": ("Authorization: Bearer private", None), "flag": True}
        result = redaction.redact_value(source)
        self.assertEqual(result, {"type": "model_delta", "items": ["token=<redacted>", {"code": 3}], "tuple": ("Authorization: Bearer <redacted>", None), "flag": True})
        self.assertEqual(source["items"][0], "token=private")
        self.assertIsInstance(result["tuple"], tuple)

    def test_repeated_redaction_does_not_corrupt_existing_placeholders(self):
        fixtures = (
            "token=<redacted>",
            "Authorization: Bearer <redacted>\nnext",
            '{"api_key": "<redacted>"}',
        )
        for source in fixtures:
            with self.subTest(source=source):
                self.assertEqual(redaction.redact_text(source), source)

    def serialized(self, text):
        sanitizer = getattr(redaction, "redact_serialized_text", None)
        self.assertTrue(callable(sanitizer), "Nested JSON redaction is missing.")
        return sanitizer(text)

    def test_serialized_tool_content_redacts_nested_json_credentials(self):
        source = json.dumps({"status": "success", "content": '{"api_key":"fixture-nested-secret","Authorization":"Bearer fixture-nested-bearer"}'})
        result = self.serialized(source)
        self.assertNotIn("fixture-nested-secret", result)
        self.assertNotIn("fixture-nested-bearer", result)
        decoded = json.loads(result)
        self.assertEqual(decoded["status"], "success")
        content = json.loads(decoded["content"])
        self.assertEqual(content, {"api_key": "<redacted>", "Authorization": "<redacted>"})

    def test_serialized_credentials_are_removed_through_multiple_escaped_layers(self):
        source = json.dumps({"token": "fixture-deep-secret"})
        for unused in range(4):
            source = json.dumps({"content": source})
        result = self.serialized(source)
        self.assertNotIn("fixture-deep-secret", result)
        decoded = json.loads(result)
        for unused in range(4):
            decoded = json.loads(decoded["content"])
        self.assertEqual(decoded["token"], "<redacted>")

    def test_serialized_json_keeps_numeric_strings_and_metadata_types(self):
        source = json.dumps({"status": "success", "count": 3, "content": "123", "quoted": '"456"', "items": [{"api_key": "fixture-list-secret"}, False, None]})
        decoded = json.loads(self.serialized(source))
        self.assertEqual(decoded, {"status": "success", "count": 3, "content": "123", "quoted": '"456"', "items": [{"api_key": "<redacted>"}, False, None]})

    def test_serialized_json_is_idempotent_and_invalid_input_uses_text_redaction(self):
        source = json.dumps({"api_key": "fixture-secret", "content": '{"token":"fixture-other"}'})
        safe = self.serialized(source)
        self.assertEqual(self.serialized(safe), safe)
        self.assertEqual(self.serialized("plain token=fixture-secret"), "plain token=<redacted>")

    def test_serialized_json_depth_limit_discards_sensitive_subtrees(self):
        source = "[" * 1100 + '{"api_key":"fixture-too-deep-secret"}' + "]" * 1100
        result = self.serialized(source)
        self.assertNotIn("fixture-too-deep-secret", result)
        json.loads(result)

    def test_serialized_json_byte_limit_returns_safe_valid_json(self):
        source = json.dumps({"content": "padding" * 200000, "api_key": "fixture-too-large-secret"})
        result = self.serialized(source)
        self.assertNotIn("fixture-too-large-secret", result)
        self.assertLess(len(result), 1024)
        json.loads(result)

    def test_serialized_json_float_overflow_keeps_redaction_and_valid_json(self):
        source = json.dumps({"content": '{"number":1e999,"api_key":"fixture-overflow-secret"}'})
        result = self.serialized(source)
        self.assertNotIn("fixture-overflow-secret", result)
        nested = json.loads(json.loads(result)["content"])
        self.assertEqual(nested, {"number": "<redacted>", "api_key": "<redacted>"})


if __name__ == "__main__":
    unittest.main()
