from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from scripts.evaluation_agent import MeteredModel, can_resume, save, usage_cost, wait_for_approval
from app.models.model import ModelError


class EvaluationAgentTests(unittest.TestCase):
    def test_resume_retry_requires_interrupted_origin_and_transport_failure(self):
        self.assertTrue(can_resume({"status": "interrupted"}))
        metadata = {"status": "finished", "variant": "interrupt", "resumed_session": "same",
                    "result": {"error": {"code": "network_error"}}}
        self.assertTrue(can_resume(metadata))
        initial_timeout = {"status": "finished", "variant": "interrupt", "latest_trace": "interrupt.jsonl",
                           "result": {"error": {"code": "timeout"}}}
        self.assertTrue(can_resume(initial_timeout))
        metadata["result"]["error"]["code"] = "approval_conflict"
        self.assertTrue(can_resume(metadata))
        for code in ("approval_denied", "workspace_changed", "operation_outcome_unknown"):
            metadata["result"]["error"]["code"] = code
            self.assertFalse(can_resume(metadata))
        metadata["result"]["error"]["code"] = "timeout"
        metadata["variant"] = "direct"
        self.assertFalse(can_resume(metadata))

    def test_cost_uses_cached_input_without_double_counting(self):
        self.assertEqual(usage_cost({"prompt_tokens": 1000, "completion_tokens": 100,
                                    "prompt_cache_hit_tokens": 500}), Decimal("0.00091"))
        self.assertIsNone(usage_cost(None))
        self.assertIsNone(usage_cost({"prompt_tokens": True, "completion_tokens": 1}))

    def test_reservation_prevents_call_past_batch_limit(self):
        class NoNetwork:
            def complete(self, *args, **kwargs):
                raise AssertionError("Budget must stop before the request.")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            save(path, {"calls": [{"run_id": "previous", "charged_usd": "6"}]})
            with self.assertRaises(ModelError):
                MeteredModel(NoNetwork(), path, "next").complete([])
            self.assertEqual(len(json.loads(path.read_text())["calls"]), 1)

    def test_unknown_usage_halts_further_requests(self):
        class Model:
            def complete(self, *args, **kwargs):
                return {"usage": None}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            save(path, {"calls": []})
            model = MeteredModel(Model(), path, "run")
            model.complete([])
            self.assertTrue(json.loads(path.read_text())["halted"])
            with self.assertRaises(ModelError):
                model.complete([])

    def test_approval_must_match_operation_and_human_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "decision.json"
            save(path, {"operation_id": "other", "source": "human_chat", "decision": "approve"})
            with self.assertRaises(ValueError):
                wait_for_approval(path, "expected")
            save(path, {"operation_id": "expected", "source": "human_chat", "decision": "deny"})
            self.assertFalse(wait_for_approval(path, "expected"))
