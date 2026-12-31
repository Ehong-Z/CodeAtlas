from copy import deepcopy
import hashlib
import unittest

from app.agent.plan import _digest as plan_digest
from app.agent.chat import ChatRunner
from app.core.recovery_budget import _digest
from scripts.transport_probe import PROMPT, probe_plan, verify_approval
from tests.fake_model import FakeModel


class TransportProbeTests(unittest.TestCase):
    def test_ok_reply_proves_response_without_promoting_task_completion(self):
        model = FakeModel([{"choices": [{"message": {"role": "assistant", "content": "OK"},
                                        "finish_reason": "stop"}]}])
        runner = ChatRunner(model=model, workspace=".")
        result = runner.ask(PROMPT)
        self.assertEqual(result.answer, "OK")
        self.assertEqual(result.status, "incomplete")
        self.assertIsNone(result.error_code)
        self.assertIsNone(result.completion_report)
        self.assertEqual(result.model_calls, 1)
        self.assertEqual(result.tool_calls, 0)
        finished = next(event for event in result.events if event["type"] == "model_finished")
        self.assertEqual(finished["status"], "success")

    def proposal(self):
        document = probe_plan()
        return {"diagnostic_id": "probe", "prompt": PROMPT,
                "plan": {"version": 1, "digest": plan_digest(document), "document": document},
                "task": {"role": {"budget": {"max_model_turns": 1}}, "assessment": {
                    "diagnostic_id": "probe", "plan_digest": plan_digest(document),
                    "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(), "model_timeout_seconds": 120.0}},
                "budget_preview": {"reserve_usd": "0.03"}}

    def test_independent_exact_approvals_required(self):
        proposal = self.proposal()
        plan = {"source": "human_chat", "approved": True, "diagnostic_id": "probe",
                "plan_digest": proposal["plan"]["digest"]}
        fee = {"source": "human_chat", "approved": True, "proposal_sha256": _digest(proposal)}
        verify_approval(proposal, plan, fee)
        for changed_plan, changed_fee in (({}, fee), (plan, {}), ({**plan, "diagnostic_id": "other"}, fee),
                                           (plan, {**fee, "proposal_sha256": "wrong"})):
            with self.assertRaises(PermissionError):
                verify_approval(proposal, changed_plan, changed_fee)

    def test_prompt_budget_and_capability_drift_rejected(self):
        original = self.proposal()
        for change in ("prompt", "budget", "capability"):
            proposal = deepcopy(original)
            if change == "prompt":
                proposal["prompt"] = "different"
            elif change == "budget":
                proposal["task"]["role"]["budget"]["max_model_turns"] = 2
            else:
                proposal["plan"]["document"]["capabilities"] = ["run_tests"]
            with self.assertRaises(ValueError):
                verify_approval(proposal, {}, {})
