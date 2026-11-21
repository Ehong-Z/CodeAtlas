import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.core.observability import EventRecorder
from app.tools.registry import ReadOnlyToolRegistry


class RegistryTests(unittest.TestCase):
    def test_read_file_explicit_size_cannot_bypass_output_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "large.txt").write_text("visible" * 1000, encoding="utf-8")
            registry = ReadOnlyToolRegistry(directory, max_output_chars=100)
            result = registry.execute("read_file", {"path": "large.txt", "max_bytes": 10000})
            self.assertEqual(result, {"status": "budget_exhausted", "error": {"code": "output_budget_exhausted"}})
            self.assertNotIn("visible", json.dumps(result))

    def test_every_tool_result_uses_the_same_serialized_budget(self):
        cases = (
            ("list_files", {}, "list_files"),
            ("read_file", {"path": "file.txt"}, "read_file"),
            ("search_text", {"query": "needle"}, "search_text"),
            ("git_status", {}, "git_status"),
            ("rules", {}, "load_project_rules"),
        )
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory, max_output_chars=100)
            for name, arguments, function in cases:
                with self.subTest(tool=name), patch(f"app.tools.registry.{function}", return_value={"status": "ok", "content": "x" * 1000}):
                    result = registry.execute(name, arguments)
                self.assertEqual(result["status"], "budget_exhausted")
                self.assertEqual(result["error"]["code"], "output_budget_exhausted")

    def test_small_control_envelope_survives_tiny_budget_and_updates_event(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = EventRecorder("run")
            registry = ReadOnlyToolRegistry(directory, max_output_chars=10).attach_recorder(recorder)
            result = registry.execute("read_file", {"path": "missing.txt"})
            self.assertEqual(result["status"], "budget_exhausted")
            self.assertEqual(recorder.events[-1]["status"], "budget_exhausted")
            self.assertEqual(recorder.events[-1]["error_code"], "output_budget_exhausted")
            self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_budget_counts_serialized_unicode_and_keeps_exact_fit(self):
        expected = {"status": "ok", "content": "中文"}
        exact_budget = len(json.dumps(expected, ensure_ascii=False, allow_nan=False))
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory, max_output_chars=exact_budget)
            with patch("app.tools.registry.list_files", return_value=expected):
                self.assertEqual(registry.execute("list_files", {}), expected)
            registry.max_output_chars = exact_budget - 1
            with patch("app.tools.registry.list_files", return_value=expected):
                self.assertEqual(registry.execute("list_files", {})["status"], "budget_exhausted")

    def test_non_finite_tool_result_is_never_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            with patch("app.tools.registry.list_files", return_value={"status": "ok", "value": float("nan")}):
                result = registry.execute("list_files", {})
            self.assertEqual(result, {"status": "error", "error": {"code": "invalid_tool_result"}})

    def test_binding_combines_callbacks_and_restores_original(self):
        with tempfile.TemporaryDirectory() as directory:
            original_state = {"cancelled": False}
            host_state = {"cancelled": False}
            def original():
                return original_state["cancelled"]
            registry = ReadOnlyToolRegistry(directory, cancelled=original)
            with registry.bind_cancellation(lambda: host_state["cancelled"]):
                self.assertFalse(registry.cancelled())
                host_state["cancelled"] = True
                self.assertTrue(registry.cancelled())
                self.assertEqual(registry.execute("list_files", {})["status"], "cancelled")
                host_state["cancelled"] = False
                original_state["cancelled"] = True
                self.assertTrue(registry.cancelled())
            self.assertIs(registry.cancelled, original)

    def test_nested_binding_and_exception_restore_callbacks(self):
        with tempfile.TemporaryDirectory() as directory:
            def original():
                return False
            registry = ReadOnlyToolRegistry(directory, cancelled=original)
            with self.assertRaises(RuntimeError):
                with registry.bind_cancellation(lambda: False):
                    outer_callback = registry.cancelled
                    with registry.bind_cancellation(lambda: True):
                        self.assertTrue(registry.cancelled())
                    self.assertIs(registry.cancelled, outer_callback)
                    raise RuntimeError("leave binding")
            self.assertIs(registry.cancelled, original)


if __name__ == "__main__":
    unittest.main()
