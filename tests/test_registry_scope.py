from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from app.tools.registry import ReadOnlyToolRegistry
from app.tools.spec import ToolRegistryError, ToolSpec, register_specs


class RegistryScopeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "allowed.txt").write_text("allowed", encoding="utf-8")
        (self.root / "other.txt").write_text("other", encoding="utf-8")
        self.registry = ReadOnlyToolRegistry(self.root)

    def call(self, name, **arguments):
        return self.registry.execute(name, arguments)

    def names(self):
        return {schema["name"] for schema in self.registry.schemas()}

    def test_nested_restrictions_intersect_advertised_and_callable_tools(self):
        original = self.names()
        with self.registry.restrict_tools({"read_file", "list_files"}):
            with self.registry.restrict_tools({"read_file", "search_text"}):
                self.assertEqual(self.names(), {"read_file"})
                self.assertEqual(self.call("list_files")["error"]["code"], "plan_scope_denied")
                self.assertEqual(self.call("read_file", path="allowed.txt")["status"], "ok")
            self.assertEqual(self.names(), {"read_file", "list_files"})
        self.assertEqual(self.names(), original)

    def test_scope_predicate_blocks_real_read_and_exception_restores_scope(self):
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with self.registry.restrict_tools({"read_file"},
                    check=lambda name, arguments: arguments.get("path") == "allowed.txt"):
                self.assertEqual(self.call("read_file", path="other.txt")["error"]["code"], "plan_scope_denied")
                self.assertEqual(self.call("read_file", path="allowed.txt")["status"], "ok")
                raise RuntimeError("stop")
        self.assertEqual(self.call("read_file", path="other.txt")["status"], "ok")

    def test_enabled_tools_cannot_be_expanded_by_temporary_restriction(self):
        self.registry = ReadOnlyToolRegistry(self.root, enabled_tools={"read_file"})
        with self.registry.restrict_tools({"read_file", "list_files"}):
            self.assertEqual(self.names(), {"read_file"})
            self.assertEqual(self.call("list_files")["error"]["code"], "unknown_tool")
        with self.assertRaises(ToolRegistryError):
            ReadOnlyToolRegistry(self.root, enabled_tools={"not_registered"})

    def test_manifest_is_detached_and_plan_flag_requires_read_only_boundary(self):
        manifests = {item["name"]: item for item in self.registry.manifests()}
        self.assertTrue(manifests["read_file"]["allowed_in_plan"])
        self.assertTrue(manifests["read_file"]["allowed_in_subagent"])
        manifests["read_file"]["parameters"]["required"].append("injected")
        self.assertEqual(self.call("read_file", path="allowed.txt")["status"], "ok")
        spec = ToolSpec("custom", "custom", {"type": "object"}, lambda arguments: {},
                        allowed_in_plan=True, write_scope="workspace")
        self.assertFalse(spec.manifest()["allowed_in_plan"])
        self.assertFalse(spec.manifest()["allowed_in_subagent"])
        for changes in ({"allowed_in_plan": 1}, {"version": ""}, {"allowed_in_subagent": "yes"}):
            with self.subTest(changes=changes), self.assertRaises(ToolRegistryError):
                register_specs([replace(spec, **changes)])


if __name__ == "__main__":
    unittest.main()
