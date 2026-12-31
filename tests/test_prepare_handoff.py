from unittest.mock import patch

from app.execution.docker import DockerBackend
from scripts.prepare_handoff import prepare_handoff
from tests.test_acceptance_binding import AcceptanceBindingTests


class HandoffTests(AcceptanceBindingTests):
    def test_new_assessment_preserves_failed_source_and_candidate(self):
        binding, bound = self.prepared()
        state = bound.conversation.task_batch
        state["tasks"]["code"].update(status="failed", error_code="timeout")
        bound.conversation.save_task_batch(state)
        before = bound.store.conversation_state(binding["session_id"])
        with patch.object(DockerBackend, "run_tests", side_effect=AssertionError("No container")):
            result = prepare_handoff(bound, binding["baseline_commit"])
        self.assertNotEqual(result["session_id"], binding["session_id"])
        self.assertEqual(bound.store.conversation_state(binding["session_id"]), before)
        self.assertEqual(result["status"], "awaiting_plan_approval")
        for task in result["tasks"]:
            self.assertEqual(task["write_paths"], [])
            self.assertEqual(task["candidate_commit"], binding["baseline_commit"])
            self.assertEqual(task["parent_task_id"], result["session_id"])
        self.raw.assert_not_called()

    def test_pending_source_is_rejected(self):
        binding, bound = self.prepared()
        with self.assertRaises(ValueError):
            prepare_handoff(bound, binding["baseline_commit"])
