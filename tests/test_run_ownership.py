from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.agent.runner import run_task
from app.policy.authorization import AuthorizationContext
from tests.fake_model import FakeModel
from app.tools.controlled import ControlledToolRegistry


class RunOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.gate = ExecutionGate(AuthorizationContext("user", "single-run", str(self.root)), UnavailableBackend())
        self.addCleanup(self.gate.close)

    def model(self):
        return FakeModel([{"choices": [{"message": {"role": "assistant", "content": "stopped"}, "finish_reason": "stop"}]}])

    def test_concurrent_registries_cannot_claim_the_same_gate(self):
        barrier = threading.Barrier(2)

        def begin(registry):
            barrier.wait(timeout=5)
            try:
                registry.begin_run()
                return "accepted"
            except ValueError:
                return "rejected"

        registries = [ControlledToolRegistry(self.gate), ControlledToolRegistry(self.gate)]
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(begin, registries))
        self.assertCountEqual(outcomes, ["accepted", "rejected"])

    def test_rewrapping_gate_cannot_start_a_run_while_first_model_is_pending(self):
        entered = threading.Event()
        release = threading.Event()
        response = {"choices": [{"message": {"role": "assistant", "content": "stopped"}, "finish_reason": "stop"}]}

        class WaitingModel:
            def complete(self, messages, tools=None):
                entered.set()
                if not release.wait(timeout=5):
                    raise RuntimeError("model fixture timed out")
                return response

        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(run_task, "first task", model=WaitingModel(), tool_registry=ControlledToolRegistry(self.gate))
            try:
                self.assertTrue(entered.wait(timeout=5))
                original_cancelled = self.gate.cancelled
                with self.assertRaises(ValueError):
                    run_task("second task", model=self.model(), tool_registry=ControlledToolRegistry(self.gate), cancelled=lambda: True)
                self.assertIs(self.gate.cancelled, original_cancelled)
            finally:
                release.set()
            result = first.result(timeout=5)
        self.assertEqual(result.tool_calls, 0)
        self.assertFalse(result.is_complete)

    def test_zero_tool_run_cannot_be_reused_through_a_new_registry(self):
        first = run_task("first task", model=self.model(), tool_registry=ControlledToolRegistry(self.gate))
        self.assertEqual(self.gate.evidence(), [])
        self.assertFalse(first.is_complete)
        with self.assertRaises(ValueError):
            run_task("second task", model=self.model(), tool_registry=ControlledToolRegistry(self.gate))


if __name__ == "__main__":
    unittest.main()
