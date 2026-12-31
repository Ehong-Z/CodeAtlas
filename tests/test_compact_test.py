from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
import unittest
from unittest.mock import patch

from app.agent.plan import _digest
from app.agent.tasks import TaskSpec
from app.core.recovery_budget import _digest as proposal_digest
from app.execution.snapshot import capture_snapshot
from scripts.prepare_compact_test import LIMITS, check_compact_task, prepare_compact
from scripts.run_assessment_retry import assessment_config, assessment_names, main
from tests import test_acceptance_binding as fixtures


class CompactTestTests(unittest.TestCase):
    setUp = fixtures.AcceptanceBindingTests.setUp
    prepared = fixtures.AcceptanceBindingTests.prepared

    def draft(self, binding):
        document = deepcopy(binding["plan"]["document"])
        document.update(paths=["app/calculator.py", "tests"], capabilities=["run_tests"], budget=asdict(LIMITS))
        entry = {"version": 1, "digest": _digest(document), "reason": "draft", "document": document}
        task = deepcopy(binding["tasks"][1])
        task.update(parent_task_id="draft", plan_digest=entry["digest"], candidate_commit=binding["baseline_commit"],
                    depends_on=[], candidate_from=None)
        task["role"]["budget"] = asdict(LIMITS)
        snapshot = capture_snapshot(task["workspace"], document["paths"]).manifest()
        return {"plan": entry, "task_draft": task, "candidate_commit": binding["baseline_commit"],
                "candidate_blob_sha256": {item["path"]: item["sha256"] for item in snapshot["files"]}}

    def test_preparation_preserves_source_and_does_not_authorize_or_replay(self):
        binding, bound = self.prepared()
        before = bound.store.conversation_state(binding["session_id"])
        draft = self.draft(binding)
        with patch.object(type(bound.backend), "run_tests", side_effect=AssertionError("No Docker")):
            result = prepare_compact(bound, draft)
        self.assertNotEqual(result["session_id"], binding["session_id"])
        self.assertEqual(bound.store.conversation_state(binding["session_id"]), before)
        state = bound.store.conversation_state(result["session_id"])
        self.assertEqual(state["plan"]["phase"], "awaiting_approval")
        self.assertEqual(set(state["task_batch"]["tasks"]), {"test"})
        self.assertEqual(state["task_batch"]["tasks"]["test"]["status"], "pending")
        self.raw.assert_not_called()
        self.assertFalse(Path(self.config.recovery_budget_file).exists())
        with self.assertRaises(ValueError):
            prepare_compact(bound, draft)

    def test_scope_and_content_drift_rejected_before_new_session(self):
        binding, bound = self.prepared()
        draft = self.draft(binding)
        bad = deepcopy(draft["task_draft"])
        bad["read_paths"].append("other")
        with self.assertRaises(ValueError):
            check_compact_task(TaskSpec.restore(bad), draft["plan"])
        draft["candidate_blob_sha256"]["app/calculator.py"] = "0" * 64
        with patch("scripts.prepare_compact_test.ChatConversation") as create, self.assertRaises(ValueError):
            prepare_compact(bound, draft)
        create.assert_not_called()
        self.raw.assert_not_called()

    def test_compact_entry_rejects_unapproved_proposal_before_config_or_budget(self):
        binding, bound = self.prepared()
        prepared = prepare_compact(bound, self.draft(binding))
        proposal = {"session_id": prepared["session_id"], "plan": prepared["plan"],
                    "task": {"role": {"budget": {"max_model_turns": 3}},
                             "assessment": {"session_id": prepared["session_id"], "plan_version": 1,
                                 "plan_digest": prepared["plan"]["digest"],
                                 "candidate_commit": prepared["candidate_commit"], "model_timeout_seconds": 120.0}}}
        bound.host._save("compact-test-proposal", proposal)
        bound.host._save("compact-test-approval", {"source": "human_chat", "approved": False})
        with patch("sys.argv", ["run", "--directory", str(bound.directory), "--assessment", "compact-test"]), \
                patch("scripts.run_assessment_retry.load_cli_settings") as settings, \
                patch("scripts.run_assessment_retry.reserve_approved_retry") as reserve, self.assertRaises(ValueError):
            main()
        settings.assert_not_called()
        reserve.assert_not_called()
        self.assertFalse(bound.host._path("compact-test-execution").exists())
        bound.host._save("compact-test-approval", {"source": "human_chat", "approved": True,
                                                   "proposal_sha256": proposal_digest(proposal)})
        bound.host._save("compact-test-plan-approval", {"source": "human_chat", "approved": False})
        with patch("sys.argv", ["run", "--directory", str(bound.directory), "--assessment", "compact-test"]), \
                patch("scripts.run_assessment_retry.load_cli_settings") as settings, \
                patch("scripts.run_assessment_retry.reserve_approved_retry") as reserve, self.assertRaises(PermissionError):
            main()
        settings.assert_not_called()
        reserve.assert_not_called()

    def test_entry_names_keep_old_attempt_separate(self):
        self.assertEqual(assessment_names("retest-review")[:2], ("retest-review", "retest-review"))
        self.assertEqual(assessment_names("retest-review")[2].max_model_turns, 6)
        config = assessment_config(self.config, self.config.recovery_budget_file, LIMITS)
        self.assertEqual((config.max_model_turns, config.max_tool_calls, config.max_output_chars), (3, 3, 4000))
        self.assertEqual(config.model_timeout_seconds, 120.0)
        self.assertEqual(config.model_name, self.config.model_name)
        self.assertEqual(assessment_names("compact-test"), ("compact-test", "compact-test", LIMITS))
        self.assertEqual(assessment_names("retry-02")[0], "readonly-retry-02")
        self.assertNotEqual(assessment_names("retry-02")[1], assessment_names("compact-test")[1])
        with self.assertRaises(ValueError):
            assessment_names("other")
