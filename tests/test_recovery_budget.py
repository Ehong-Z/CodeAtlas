from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

from app.core.config import CodeAtlasConfig, ConfigurationError, load_cli_settings, load_codeatlas_config
from app.core.recovery_budget import RecoveryBudget, recovery_budget_for
from app.models.model import ModelError


def budget_ledger(source="source", model="fixture"):
    return {"currency": "USD", "rates_per_million": {"input": "1", "output": "4", "cached_input": "0.02"},
            "single_run_limit": "1", "batch_limit": "6",
            "calls": [{"run_id": "original", "charged_usd": "0.4", "status": "unknown_retained"}],
            "recovery_policy": {"model_endpoint": "http://localhost:9000", "model_name": model,
                "model_protocol": "openai_chat", "source_runs": {source: "original"},
                "request_limit_usd": "0.03", "max_output_tokens": 2048}}


class RecoveryBudgetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "workspace"
        self.root.mkdir()
        (self.base / "budget").mkdir()
        self.path = self.base / "budget" / "ledger.json"
        self.config = CodeAtlasConfig(model_endpoint="http://localhost:9000", model_name="fixture",
                                      recovery_budget_file=str(self.path))
        self.attempt = {"attempt_id": "new", "source_session_id": "source"}
        self.task = {"workspace": str(self.root), "role": {"model": "fixture", "budget": {"max_model_turns": 2}}}
        self.write(budget_ledger())

    def write(self, ledger):
        self.path.write_text(json.dumps(ledger), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def authority(self):
        return RecoveryBudget(self.config, self.root)

    def reserve(self, authority=None, attempt=None):
        authority, attempt = authority or self.authority(), attempt or self.attempt
        preview = authority.preview(attempt, self.task)
        self.assertTrue(authority(attempt, self.task))
        return authority, preview

    def model(self, usage=None):
        return Mock(complete=Mock(return_value={"usage": usage or {
            "prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 40}}))

    def test_preview_is_read_only_and_reservation_retains_original_hold(self):
        before = self.path.read_bytes()
        authority = self.authority()
        preview = authority.preview(self.attempt, self.task)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(Decimal(preview["reserve_usd"]), Decimal("0.06"))
        self.assertTrue(authority(self.attempt, self.task))
        self.assertEqual(self.read()["calls"][0], budget_ledger()["calls"][0])
        self.assertEqual(len(self.read()["calls"]), 2)
        with self.assertRaises(ValueError):
            self.authority().preview(self.attempt, self.task)

    def test_run_limit_is_scoped_and_old_attempt_cannot_replay_after_change(self):
        authority, _ = self.reserve()
        before = self.read()
        ledger = deepcopy(before)
        ledger["calls"][0]["charged_usd"] = "0.93"
        ledger["run_limits"] = {"original": "1.20"}
        self.write(ledger)
        with self.assertRaises(ValueError):
            authority._entry(ledger, self.attempt, self.task)
        preview = authority.preview({**self.attempt, "attempt_id": "second"}, self.task)
        self.assertEqual(preview["reserve_usd"], "0.06")
        ledger["recovery_policy"]["source_runs"]["other-source"] = "other"
        ledger["calls"].append({"run_id": "other", "charged_usd": "0.99"})
        self.write(ledger)
        with self.assertRaises(ValueError):
            authority.preview({"attempt_id": "third", "source_session_id": "other-source"}, self.task)
        self.assertEqual(self.read()["single_run_limit"], "1")

    def test_invalid_scoped_limits_fail_closed(self):
        for limits in ([], {"original": "7"}, {"original": "0.5"}, {"original": True}):
            ledger = self.read()
            ledger["run_limits"] = limits
            self.write(ledger)
            with self.subTest(limits=limits), self.assertRaises(ValueError):
                self.authority().preview(self.attempt, self.task)

    def test_reservation_requires_unchanged_approved_preview(self):
        authority = self.authority()
        with self.assertRaises(ValueError):
            authority(self.attempt, self.task)
        authority.preview(self.attempt, self.task)
        ledger = self.read()
        ledger["recovery_policy"]["request_limit_usd"] = "0.04"
        self.write(ledger)
        with self.assertRaises(ValueError):
            authority(self.attempt, self.task)
        self.assertEqual(len(self.read()["calls"]), 1)

    def test_both_caps_and_missing_source_reservation_fail_closed(self):
        for changes in ({"single_run_limit": "0.45"}, {"batch_limit": "1", "single_run_limit": "1",
                "calls": [{"run_id": "original", "charged_usd": "0.4"}, {"run_id": "other", "charged_usd": "0.55"}]},
                {"calls": []}):
            ledger = budget_ledger()
            ledger.update(changes)
            self.write(ledger)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.authority().preview(self.attempt, self.task)

    def test_unknown_source_and_model_identity_mismatch_fail_closed(self):
        for field, value in (("source_runs", {}), ("model_name", "other"),
                             ("model_endpoint", "http://localhost:9001"), ("model_protocol", "gemini")):
            ledger = budget_ledger()
            ledger["recovery_policy"][field] = value
            self.write(ledger)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.authority().preview(self.attempt, self.task)

    def test_concurrent_hosts_cannot_overspend_remaining_run_budget(self):
        ledger = self.read()
        ledger["calls"][0]["charged_usd"] = "0.9"
        self.write(ledger)

        def reserve(identifier):
            try:
                authority = self.authority()
                attempt = {**self.attempt, "attempt_id": identifier}
                authority.preview(attempt, self.task)
                return authority(attempt, self.task)
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, ("first", "second")))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(sum(Decimal(call["charged_usd"]) for call in self.read()["calls"]), Decimal("0.96"))

    def test_process_exit_retains_hold_and_does_not_leave_a_stale_lock(self):
        script = """import json,sys
from pathlib import Path
from app.core.config import CodeAtlasConfig
from app.core.recovery_budget import RecoveryBudget
value=json.loads(sys.stdin.read())
budget=RecoveryBudget(CodeAtlasConfig(**value['config']),Path(value['workspace']))
budget.preview(value['attempt'],value['task'])
budget(value['attempt'],value['task'])
"""
        payload = {"config": {"model_endpoint": self.config.model_endpoint, "model_name": "fixture",
                              "recovery_budget_file": str(self.path)},
                   "workspace": str(self.root), "attempt": self.attempt, "task": self.task}
        result = subprocess.run([sys.executable, "-c", script], input=json.dumps(payload),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(ValueError):
            self.authority().preview(self.attempt, self.task)
        self.reserve(attempt={**self.attempt, "attempt_id": "second"})
        self.assertEqual(len(self.read()["calls"]), 3)

    def test_requests_are_prepaid_capped_and_usage_does_not_refund_hold(self):
        authority, _ = self.reserve()
        model = self.model()
        meter = authority.wrap(model, self.attempt, self.task)
        self.assertFalse(hasattr(meter, "stream"))
        for _ in range(2):
            meter.complete([{"role": "user", "content": "fixture"}], max_tokens=9999)
        model.complete.assert_called_with([{"role": "user", "content": "fixture"}], None, max_tokens=2048)
        with self.assertRaises(ModelError):
            self.authority().wrap(model, self.attempt, self.task).complete([])
        self.assertEqual(model.complete.call_count, 2)
        entry = self.read()["calls"][-1]
        self.assertEqual(Decimal(entry["charged_usd"]), Decimal("0.06"))
        self.assertEqual(Decimal(entry["requests"][0]["actual_usd"]), Decimal("0.0001008"))

    def test_oversized_request_stops_before_provider_call(self):
        authority, _ = self.reserve()
        model = self.model()
        with self.assertRaises(ModelError):
            authority.wrap(model, self.attempt, self.task).complete([{"content": "x" * 100000}])
        model.complete.assert_not_called()
        self.assertEqual(self.read()["calls"][-1]["requests"], [])

    def test_provider_failure_preserves_unknown_request_and_full_hold(self):
        authority, _ = self.reserve()
        model = Mock(complete=Mock(side_effect=ModelError("timeout")))
        with self.assertRaises(ModelError):
            authority.wrap(model, self.attempt, self.task).complete([])
        entry = self.read()["calls"][-1]
        self.assertEqual(entry["requests"][0]["status"], "failed_cost_unknown")
        self.assertEqual(Decimal(entry["charged_usd"]), Decimal("0.06"))
        self.assertEqual(len(self.read()["calls"]), 2)

    def test_unknown_or_excess_usage_halts_further_calls_before_tools_can_use_response(self):
        for usage in (None, {"prompt_tokens": 100000, "completion_tokens": 1},
                      {"prompt_tokens": 1, "completion_tokens": 2049}):
            self.write(budget_ledger())
            authority, _ = self.reserve()
            model = Mock(complete=Mock(return_value={"usage": usage}))
            meter = authority.wrap(model, self.attempt, self.task)
            with self.subTest(usage=usage), self.assertRaises(ModelError):
                meter.complete([])
            self.assertTrue(self.read()["halted"])
            with self.assertRaises(ModelError):
                meter.complete([])
            self.assertEqual(model.complete.call_count, 1)

    def test_policy_task_or_reservation_drift_stops_before_provider_call(self):
        for change in ("policy", "task", "hold"):
            self.write(budget_ledger())
            authority, _ = self.reserve()
            ledger = self.read()
            task = deepcopy(self.task)
            if change == "policy":
                ledger["rates_per_million"]["output"] = "5"
            elif change == "hold":
                ledger["calls"][-1]["charged_usd"] = "0"
            else:
                task["role"]["budget"]["max_model_turns"] = 3
            self.write(ledger)
            model = self.model()
            with self.subTest(change=change), self.assertRaises(ModelError):
                authority.wrap(model, self.attempt, task).complete([])
            model.complete.assert_not_called()

    def test_invalid_money_duplicate_keys_missing_file_and_workspace_ledger_are_rejected(self):
        for amount in ("NaN", "Infinity", "-1", "1e99999", "0.0000000000001", 1, True):
            ledger = budget_ledger()
            ledger["calls"][0]["charged_usd"] = amount
            self.write(ledger)
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.authority().preview(self.attempt, self.task)
        self.path.write_text('{"currency":"USD","currency":"USD"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.authority().preview(self.attempt, self.task)
        self.path.unlink()
        with self.assertRaises(ValueError):
            self.authority().preview(self.attempt, self.task)
        inside = self.root / "ledger.json"
        inside.write_text(json.dumps(budget_ledger()), encoding="utf-8")
        with self.assertRaises(ValueError):
            RecoveryBudget(replace(self.config, recovery_budget_file=str(inside)), self.root).preview(self.attempt, self.task)

    def test_configuration_is_optional_and_resolves_file_relative_to_config(self):
        self.assertIsNone(recovery_budget_for(CodeAtlasConfig(), Mock()))
        with self.assertRaises(ConfigurationError):
            load_codeatlas_config({"CODEATLAS_RECOVERY_BUDGET_FILE": "relative.json"})
        config_path = self.base / "settings.toml"
        config_path.write_text('[codeatlas]\nrecovery_budget_file = "budget/ledger.json"\n', encoding="utf-8")
        settings = load_cli_settings(environ={}, config_path=config_path, cwd=self.root)
        self.assertEqual(settings.config.recovery_budget_file, str(self.path))
        settings = load_cli_settings({"recovery_budget_file": str(self.path)}, environ={},
                                     config_path=config_path, cwd=self.root)
        self.assertEqual(settings.config.recovery_budget_file, str(self.path))


if __name__ == "__main__":
    unittest.main()
