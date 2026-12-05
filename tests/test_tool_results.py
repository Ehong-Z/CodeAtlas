import json
import tempfile
import unittest

from app.models.redaction import redaction_secrets
from app.tools.artifacts import ArtifactStore
from app.tools.results import project_tool_result


class ToolResultProjectionTests(unittest.TestCase):
    def test_backend_nullable_evidence_retains_unknown_and_cancelled(self):
        for status in ("unknown", "cancelled", "failed"):
            result = {"status": status, "tests_run": None, "exit_code": None, "cleanup_confirmed": False, "error": {"code": "cleanup_unconfirmed"}, "operation_id": "op-1"}
            self.assertEqual(project_tool_result(result)["model"], result)

    def test_node_budget_retains_control_evidence(self):
        result = {"status": "unknown", "operation_id": "op-1", "error": {"code": "receipt_lost"}, "items": [0] * 10001}
        projection = project_tool_result(result)
        self.assertEqual(projection["model"]["status"], "unknown")
        self.assertEqual(projection["model"]["error"]["code"], "receipt_lost")
        self.assertEqual(projection["artifact_error"], "artifact_budget_exhausted")

    def test_small_result_preserves_abi_and_views_are_independent(self):
        result = {"status": "ok", "content": "small", "entries": [{"path": "safe.py"}]}
        projection = project_tool_result(result)
        for key in ("model", "detail", "structured"):
            self.assertEqual(projection[key], result)
        projection["model"]["entries"][0]["path"] = "changed"
        self.assertEqual(result["entries"][0]["path"], "safe.py")
        self.assertEqual(projection["detail"]["entries"][0]["path"], "safe.py")
        self.assertEqual(projection["artifacts"], [])

    def test_all_views_and_artifact_redact_nested_secrets(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            with redaction_secrets("synthetic-memory-secret"):
                result = {"status": "ok", "content": "x" * 800 + "synthetic-memory-secret", "metadata": {"api_key": "synthetic-secret"}}
                projection = project_tool_result(result, max_model_chars=256, max_detail_chars=400, artifact_store=store)
            self.assertNotIn("synthetic", json.dumps(projection))
            full = store.read(projection["artifacts"][0]["artifact_id"], workspace=workspace, run_id="run")
            self.assertNotIn("synthetic", json.dumps(full))
            self.assertTrue(full["content"].startswith("x" * 800))

    def test_large_failure_preserves_control_evidence_and_budgets(self):
        result = {"status": "failed", "operation_id": "op-1", "exit_code": 1, "tests_run": 4, "cleanup_confirmed": True, "error": {"code": "tests_failed", "message": "large" * 1000}, "stdout": "x" * 4000}
        projection = project_tool_result(result, max_model_chars=300, max_detail_chars=500)
        for key, limit in (("model", 300), ("detail", 500), ("structured", 500)):
            view = projection[key]
            self.assertLessEqual(len(json.dumps(view, ensure_ascii=False, allow_nan=False)), limit)
            self.assertEqual(view["status"], "failed")
            self.assertEqual(view["error"]["code"], "tests_failed")
            self.assertEqual(view["operation_id"], "op-1")
            self.assertEqual(view["exit_code"], 1)
            self.assertEqual(view["tests_run"], 4)
            self.assertTrue(view["cleanup_confirmed"])
            self.assertTrue(view["truncated"])

    def test_unknown_and_approval_are_never_replaced_by_success_or_budget_status(self):
        for status in ("unknown", "awaiting_approval", "denied", "cancelled", "timeout", "unavailable"):
            result = {"status": status, "operation_id": "op", "error": {"code": "actual_code"}, "output": "x" * 3000}
            projection = project_tool_result(result, max_model_chars=256, max_detail_chars=256)
            self.assertEqual(projection["model"]["status"], status)
            self.assertEqual(projection["detail"]["error"]["code"], "actual_code")

    def test_full_artifact_failure_is_explicit_and_does_not_change_execution_status(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run", max_item_bytes=100) as store:
            projection = project_tool_result({"status": "failed", "stdout": "x" * 2000}, max_model_chars=256, artifact_store=store)
            self.assertEqual(projection["model"]["status"], "failed")
            self.assertEqual(projection["artifacts"], [])
            self.assertEqual(projection["artifact_error"], "artifact_budget_exhausted")

    def test_non_json_and_missing_or_invalid_status_are_errors(self):
        for result in ([], {}, {"status": "invented"}, {"status": "ok", "value": float("nan")}, {"status": "ok", 1: "bad"}):
            projection = project_tool_result(result)
            self.assertEqual(projection["model"], {"status": "error", "error": {"code": "invalid_tool_result"}})

    def test_invalid_or_unbounded_control_fields_are_never_forwarded(self):
        for fields in ({"operation_id": "x" * 1000}, {"error": {"code": "x" * 1000}}, {"cleanup_confirmed": "true"}, {"exit_code": True}, {"tests_run": -1}, {"error": "failed"}):
            projection = project_tool_result({"status": "failed", **fields, "stdout": "x" * 3000}, max_model_chars=256)
            self.assertEqual(projection["model"], {"status": "error", "error": {"code": "invalid_tool_result"}})

    def test_output_artifacts_are_immutable_copies(self):
        with tempfile.TemporaryDirectory() as workspace, ArtifactStore(workspace, "run") as store:
            projection = project_tool_result({"status": "ok", "content": "x" * 3000}, max_model_chars=512, max_detail_chars=512, artifact_store=store)
            artifact_id = projection["artifacts"][0]["artifact_id"]
            projection["artifacts"][0]["artifact_id"] = "changed"
            self.assertEqual(projection["model"]["artifacts"][0]["artifact_id"], artifact_id)

    def test_over_sanitizer_budget_retains_actual_status_without_full_artifact(self):
        projection = project_tool_result({"status": "unknown", "operation_id": "op", "error": {"code": "receipt_lost"}, "stdout": "x" * (1024 * 1024 + 1)})
        self.assertEqual(projection["model"]["status"], "unknown")
        self.assertEqual(projection["detail"]["error"]["code"], "receipt_lost")
        self.assertEqual(projection["artifact_error"], "artifact_budget_exhausted")
        self.assertTrue(projection["model"]["truncated"])

    def test_limits_are_checked_and_minimum_control_envelope_is_bounded(self):
        for limit in (True, 0, -1, 1000001):
            with self.assertRaises(ValueError):
                project_tool_result({"status": "ok"}, max_model_chars=limit)
        projection = project_tool_result({"status": "unknown", "error": {"code": "real"}, "content": "x" * 300}, max_model_chars=1)
        self.assertEqual(projection["model"]["status"], "unknown")
        self.assertEqual(projection["model"]["error"]["code"], "real")
