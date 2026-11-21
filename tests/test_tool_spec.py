import tempfile
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch

from app.tools.registry import ReadOnlyToolRegistry
from app.tools.spec import ToolRegistryError, ToolSpec, register_specs
from app.tools.operations import ReadOnlyOperations


class ToolSpecTests(unittest.TestCase):
    def test_injected_operations_receive_host_context_and_budgets(self):
        operation = Mock(return_value={"status": "ok"})
        with tempfile.TemporaryDirectory() as directory:
            deadline = time.monotonic() + 60
            registry = ReadOnlyToolRegistry(directory, max_output_chars=512, deadline=deadline, operations=ReadOnlyOperations(search_text=operation))
            with registry.bind_cancellation(lambda: False):
                self.assertEqual(registry.execute("search_text", {"query": "needle"})["status"], "ok")
                args, kwargs = operation.call_args
                self.assertEqual(args, (Path(directory).resolve(), "needle", "."))
                self.assertEqual(kwargs["max_output_chars"], 512)
                self.assertEqual(kwargs["deadline"], deadline)
                self.assertIs(kwargs["cancelled"], registry.cancelled)
            operation.return_value = {"status": "ok", "content": "x" * 1000}
            self.assertEqual(registry.execute("search_text", {"query": "needle"})["status"], "budget_exhausted")

    def test_injected_operations_reject_sensitive_and_outside_paths(self):
        operation = Mock(return_value={"status": "ok"})
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory, operations=ReadOnlyOperations(read_file=operation))
            for path in ("../outside.txt", ".env", ".git/config"):
                result = registry.execute("read_file", {"path": path})
                self.assertEqual(result["status"], "denied")
            operation.assert_not_called()

    def test_operations_are_host_only_and_cannot_replace_gate_tools(self):
        with self.assertRaises(TypeError):
            ReadOnlyOperations(propose_patch=Mock())
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TypeError):
                ReadOnlyToolRegistry(directory, operations={"list_files": Mock()})
            registry = ReadOnlyToolRegistry(directory)
            self.assertEqual(registry.execute("list_files", {"operations": {}})["status"], "denied")

    def test_cancellation_and_timeout_prevent_injected_operation(self):
        operation = Mock(return_value={"status": "ok"})
        with tempfile.TemporaryDirectory() as directory:
            for options, expected in (({"cancelled": lambda: True}, "cancelled"), ({"deadline": time.monotonic() - 1}, "timeout")):
                registry = ReadOnlyToolRegistry(directory, operations=ReadOnlyOperations(list_files=operation), **options)
                self.assertEqual(registry.execute("list_files", {})["status"], expected)
            operation.assert_not_called()

    def test_trusted_default_wrapper_retains_sensitive_child_filtering(self):
        from app.tools.filesystem import list_files
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "safe.txt").write_text("safe", encoding="utf-8")
            Path(directory, ".env").write_text("synthetic", encoding="utf-8")
            default = ReadOnlyToolRegistry(directory).execute("list_files", {})
            injected = ReadOnlyToolRegistry(directory, operations=ReadOnlyOperations(list_files=lambda *args, **kwargs: list_files(*args, **kwargs))).execute("list_files", {})
            self.assertEqual(injected, default)
            self.assertNotIn(".env", str(injected))

    def test_duplicate_registration_is_rejected(self):
        spec = ToolSpec("read", "read", {"type": "object", "properties": {}}, Mock())
        with self.assertRaises(ToolRegistryError):
            register_specs([spec, spec])

    def test_exported_schema_mutation_cannot_change_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            schema = next(item for item in registry.schemas() if item["name"] == "read_file")
            schema["parameters"]["required"].clear()
            with patch("app.tools.registry.read_file") as operation:
                result = registry.execute("read_file", {})
            operation.assert_not_called()
            self.assertEqual(result["error"]["code"], "invalid_arguments")

    def test_registered_schema_checks_types_before_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = ReadOnlyToolRegistry(directory)
            with patch("app.tools.registry.list_files") as operation:
                for args in ({"max_entries": True}, {"path": []}, {"unexpected": 1}):
                    self.assertEqual(registry.execute("list_files", args)["status"], "denied")
            operation.assert_not_called()

    def test_unknown_tool_has_no_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            result = ReadOnlyToolRegistry(directory).execute("shell", {})
            self.assertEqual(result["error"]["code"], "unknown_tool")
