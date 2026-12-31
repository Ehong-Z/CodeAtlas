"""Contracts for shared runtime ownership and compatibility imports."""

import ast
import importlib
from pathlib import Path
import unittest
from unittest.mock import patch

from app.core.config import CodeAtlasConfig
from app.agent.chat import create_chat_gate
from app.agent.spec import AgentSpec
from app.execution.backend import UnavailableBackend


ROOT = Path(__file__).resolve().parents[1]


class SharedArchitectureTests(unittest.TestCase):
    def test_shared_chat_construction_preserves_identity_and_callbacks(self):
        config = CodeAtlasConfig(max_model_turns=3, max_tool_calls=5, max_output_chars=900)
        self.assertEqual(AgentSpec.from_config(config), AgentSpec(3, 5, 900))
        backend, store = UnavailableBackend(), object()
        def cancelled():
            return True
        with patch("app.agent.chat.ExecutionGate") as factory:
            gate = create_chat_gate(ROOT, backend, actor="local-web-user", run_id="test-run",
                                    store=store, cancelled=cancelled)
        self.assertIs(gate, factory.return_value)
        context, actual_backend = factory.call_args.args
        self.assertEqual(context.actor, "local-web-user")
        self.assertEqual(context.run_id, "test-run")
        self.assertEqual(context.capabilities, frozenset({"apply_patch", "run_tests"}))
        self.assertIs(actual_backend, backend)
        self.assertEqual(factory.call_args.kwargs, {"store": store, "cancelled": cancelled, "retain_completion_evidence": True})

    def test_event_contract_is_shared_without_changing_cli_exports(self):
        shared = importlib.import_module("app.core.contract")
        cli = importlib.import_module("app.cli.contract")
        for name in ("build_event", "canonical_outcome", "result_exit_code"):
            self.assertIs(getattr(cli, name), getattr(shared, name))

    def test_chat_modules_belong_to_agent(self):
        for module in ("chat", "conversation"):
            owned = importlib.import_module(f"app.agent.{module}")
            self.assertEqual(Path(owned.__file__).parent, ROOT / "app/agent")
            self.assertFalse((ROOT / "app/models" / f"{module}.py").exists())
        self.assertFalse((ROOT / "app/harness").exists())
        self.assertFalse((ROOT / "app/runtime").exists())

    def test_storage_errors_keep_compatibility_identity(self):
        shared = importlib.import_module("app.core.errors")
        legacy = importlib.import_module("app.agent.persistence")
        for name in ("PersistenceError", "PersistenceConflict"):
            self.assertIs(getattr(shared, name), getattr(legacy, name))

    def test_dependency_directions(self):
        groups = [(ROOT / "app/core", ("app.cli",)),
                  (ROOT / "app/models", ("app.agent", "app.tools", "app.execution")),
                  (ROOT / "app/agent/records.py", ("app.agent.persistence", "app.extensions.postgres.store", "sqlite3", "psycopg"))]
        groups += [(ROOT / "app" / name, ("app.extensions", "psycopg", "redis")) for name in
                   ("core", "models", "agent", "tools", "policy", "execution")]
        for root, forbidden in groups:
            sources = [root] if root.suffix == ".py" else root.rglob("*.py")
            for source in sources:
                tree = ast.parse(source.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    names = [node.module] if isinstance(node, ast.ImportFrom) and node.module else (
                        [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
                    for name in names:
                        with self.subTest(source=source, module=name):
                            self.assertFalse(any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden))


if __name__ == "__main__":
    unittest.main()
