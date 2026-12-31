from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
import unittest

from app.agent.task_metrics import batch_statistics, token_usage, turn_metrics, validate_metrics


PRICING = {"input_usd_per_million": "1", "output_usd_per_million": "4",
           "cached_input_usd_per_million": "0.02", "budget_usd": "6"}


class TaskMetricsCoreTests(unittest.TestCase):
    def batch(self, metrics, *, usage_known=True):
        return {"tasks": {"code": {"metrics": metrics, "usage_known": usage_known,
                "task": {"role": {"budget": {"max_model_turns": 4, "max_tool_calls": 6,
                                            "max_output_chars": 8000, "max_repair_attempts": 2}}}}}}

    def test_cached_tokens_are_subset_and_decimal_price_is_exact(self):
        usage = token_usage({"prompt_tokens": 1000, "completion_tokens": 100,
                             "prompt_tokens_details": {"cached_tokens": 800}})
        metrics = {**turn_metrics(), "model_calls": 1, "reported_calls": 1, **usage}
        report = batch_statistics(self.batch(metrics), PRICING)
        self.assertEqual(Decimal(report["cost"]["total_estimate_usd"]), Decimal("0.000616"))
        self.assertEqual(Decimal(report["cost"]["remaining_budget_usd"]), Decimal("5.999384"))
        self.assertFalse(report["cost"]["budget_enforced"])
        self.assertEqual(report["reserved_budget"]["max_model_turns"], 4)

    def test_missing_or_invalid_usage_is_unknown(self):
        for usage in (None, {}, {"prompt_tokens": True, "completion_tokens": 1},
                      {"prompt_tokens": 1, "completion_tokens": -1},
                      {"prompt_tokens": 1, "completion_tokens": 1, "prompt_cache_hit_tokens": 2},
                      {"input_tokens": 1, "output_tokens": 2}):
            with self.subTest(usage=usage):
                self.assertIsNone(token_usage(usage))
        metrics = {**turn_metrics(unknown=True), "model_calls": 1}
        cost = batch_statistics(self.batch(metrics), PRICING)["cost"]
        self.assertIsNone(cost["total_estimate_usd"])
        self.assertIsNone(cost["remaining_budget_usd"])

    def test_invalid_prices_and_forged_metrics_are_rejected(self):
        for bad in ("NaN", "Infinity", "-1", "1e-999999", "0e999999999", True, 1):
            with self.subTest(price=bad), self.assertRaises(ValueError):
                batch_statistics(self.batch(turn_metrics()), {**PRICING, "budget_usd": bad})
        for changes in ({"model_calls": True}, {"model_ms": float("nan")},
                        {"reported_calls": 2}, {"input_tokens": 3}, {"complete": "yes"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_metrics({**turn_metrics(), **changes})

    def test_turn_counts_only_valid_usage_and_approval_events(self):
        turn = SimpleNamespace(model_calls=2, events=[
            {"type": "model_finished", "token_usage": {
                "input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 20}, "elapsed_ms": 12.5},
            {"type": "model_finished", "token_usage": {
                "input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 2}, "elapsed_ms": 3},
            {"type": "approval_required", "approval_wait_ms": 1000},
            {"type": "approval_decided", "approval_wait_ms": 5.5},
            {"type": "approval_decided"},
        ])
        before = deepcopy(turn.events)
        metrics = turn_metrics(turn)
        self.assertEqual(metrics["model_calls"], 2)
        self.assertEqual(metrics["reported_calls"], 1)
        self.assertEqual(metrics["input_tokens"], 100)
        self.assertEqual(metrics["output_tokens"], 10)
        self.assertEqual(metrics["cached_input_tokens"], 20)
        self.assertEqual(metrics["model_ms"], 15.5)
        self.assertEqual(metrics["approval_count"], 2)
        self.assertEqual(metrics["approval_wait_ms"], 5.5)
        self.assertFalse(metrics["complete"])
        self.assertEqual(turn.events, before)

    def test_partial_usage_keeps_reported_cost_without_claiming_total(self):
        metrics = {**turn_metrics(unknown=True), "model_calls": 2, "reported_calls": 1,
                   "input_tokens": 1000, "output_tokens": 100, "cached_input_tokens": 800}
        batch = self.batch(metrics, usage_known=False)
        before = deepcopy(batch)
        report = batch_statistics(batch, PRICING)
        self.assertEqual(Decimal(report["cost"]["reported_usage_estimate_usd"]), Decimal("0.000616"))
        self.assertIsNone(report["cost"]["total_estimate_usd"])
        self.assertIsNone(report["cost"]["remaining_budget_usd"])
        self.assertFalse(report["metrics"]["complete"])
        self.assertEqual(batch, before)

    def test_multiple_tasks_sum_usage_and_reserved_budgets(self):
        metrics = {**turn_metrics(), "model_calls": 1, "reported_calls": 1,
                   "input_tokens": 100, "output_tokens": 10, "cached_input_tokens": 20}
        batch = self.batch(metrics)
        batch["tasks"]["review"] = deepcopy(batch["tasks"]["code"])
        report = batch_statistics(batch)
        self.assertEqual(report["tasks"], 2)
        self.assertEqual(report["metrics"]["model_calls"], 2)
        self.assertEqual(report["metrics"]["input_tokens"], 200)
        self.assertEqual(report["metrics"]["output_tokens"], 20)
        self.assertEqual(report["metrics"]["cached_input_tokens"], 40)
        self.assertEqual(report["reserved_budget"], {
            "max_model_turns": 8, "max_tool_calls": 12,
            "max_output_chars": 16000, "max_repair_attempts": 4,
        })
        self.assertIsNone(report["cost"])

    def test_reported_zero_usage_is_distinct_from_missing_usage(self):
        usage = token_usage({"prompt_tokens": 0, "completion_tokens": 0})
        self.assertEqual(usage, {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0})
        metrics = {**turn_metrics(), "model_calls": 1, "reported_calls": 1, **usage}
        report = batch_statistics(self.batch(metrics), PRICING)
        self.assertTrue(report["metrics"]["complete"])
        self.assertEqual(Decimal(report["cost"]["total_estimate_usd"]), Decimal("0"))
        self.assertIsNone(token_usage({}))

    def test_unknown_marker_overrides_fully_reported_turn(self):
        turn = SimpleNamespace(model_calls=1, events=[{
            "type": "model_finished", "token_usage": {
                "input_tokens": 10, "output_tokens": 1, "cached_input_tokens": 0},
        }])
        self.assertTrue(turn_metrics(turn)["complete"])
        metrics = turn_metrics(turn, unknown=True)
        self.assertEqual(metrics["reported_calls"], 1)
        self.assertFalse(metrics["complete"])
        self.assertIsNone(batch_statistics(self.batch(metrics), PRICING)["cost"]["total_estimate_usd"])


if __name__ == "__main__":
    unittest.main()
