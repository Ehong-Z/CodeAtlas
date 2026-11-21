import dataclasses
from pathlib import Path
import tempfile
import unittest

from app.policy.authorization import AuthorizationContext, AuthorizationError, ExecutionPolicy
from app.policy.paths import PathPolicyError


class AuthorizationTests(unittest.TestCase):
    def test_context_normalizes_workspace_and_freezes_capabilities(self):
        with tempfile.TemporaryDirectory() as directory:
            capabilities = {"run_tests"}
            context = AuthorizationContext("user", "run", directory, capabilities=capabilities)
            capabilities.clear()
            self.assertEqual(context.workspace, str(Path(directory).resolve()))
            self.assertEqual(context.capabilities, frozenset({"run_tests"}))
            with self.assertRaises(dataclasses.FrozenInstanceError):
                context.workspace = "."

    def test_policy_requires_execution_capability_and_never_grants_shell(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            self.assertEqual(policy.decide("read_file")["status"], "allowed")
            self.assertEqual(policy.decide("run_tests")["status"], "approval_required")
            for action in ("run_command", "apply_patch", "install", "network", "confirm", "unknown", None, []):
                with self.subTest(action=action):
                    self.assertEqual(policy.decide(action)["status"], "denied")
            no_execution = ExecutionPolicy(AuthorizationContext("user", "run", directory, capabilities=frozenset()))
            self.assertEqual(no_execution.decide("run_tests")["status"], "denied")

    def test_test_parameters_are_canonical_and_preserve_explicit_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app").mkdir()
            (root / "tests" / "unit").mkdir(parents=True)
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            result = policy.normalize_tests({"paths": ["tests", "./app", "app"], "start_directory": "tests/unit"})
            self.assertEqual(result, {"paths": ["app", "tests"], "start_directory": "tests/unit", "pattern": "test*.py"})
            self.assertEqual(policy.normalize_tests({"paths": ["tests"]})["start_directory"], "tests")

    def test_start_directory_cannot_expand_file_or_sibling_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "other").mkdir()
            (root / "tests" / "test_one.py").write_text("", encoding="utf-8")
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            for arguments in ({"paths": ["tests/test_one.py"]}, {"paths": ["tests"], "start_directory": "other"}):
                with self.subTest(arguments=arguments), self.assertRaises(AuthorizationError):
                    policy.normalize_tests(arguments)

    def test_sensitive_escape_absolute_and_shell_arguments_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / ".env").write_text("fixture", encoding="utf-8")
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            for path in ("../outside", str(root), ".env", "tests:stream"):
                with self.subTest(path=path), self.assertRaises(PathPolicyError):
                    policy.normalize_tests({"paths": [path]})
            for arguments in ({"paths": ["tests"], "command": "whoami"}, {"paths": ["tests"], "environment": {"KEY": "fixture"}}, {"paths": ["tests"], "network": True}):
                with self.subTest(arguments=arguments), self.assertRaises(AuthorizationError):
                    policy.normalize_tests(arguments)

    def test_pattern_is_a_bounded_filename_pattern(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "tests").mkdir()
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            for pattern in ("--help", "../test*.py", "test/escape.py", "test\\escape.py", "test;echo.py", "test\nname.py", "x" * 200, None):
                with self.subTest(pattern=pattern), self.assertRaises(AuthorizationError):
                    policy.normalize_tests({"paths": ["tests"], "pattern": pattern})
            self.assertEqual(policy.normalize_tests({"paths": ["tests"], "pattern": "test_unit?.py"})["pattern"], "test_unit?.py")

    def test_invalid_context_and_parameter_shapes_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            for fields in (("", "run", directory), ("user", "", directory)):
                with self.subTest(fields=fields), self.assertRaises(AuthorizationError):
                    AuthorizationContext(*fields)
            with self.assertRaises(AuthorizationError):
                AuthorizationContext("user", "run", directory, capabilities="run_tests")
            policy = ExecutionPolicy(AuthorizationContext("user", "run", directory))
            for arguments in (None, [], {}, {"paths": []}, {"paths": [1]}, {"paths": ["."] * 33}):
                with self.subTest(arguments=arguments), self.assertRaises(AuthorizationError):
                    policy.normalize_tests(arguments)


if __name__ == "__main__":
    unittest.main()
