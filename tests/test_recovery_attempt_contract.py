from copy import deepcopy
from dataclasses import replace
import unittest

from app.agent.recovery_attempt import RecoveryAttempt
from app.agent.spec import AgentSpec
from app.agent.tasks import RoleSpec, TaskSpec


class RecoveryAttemptContractTests(unittest.TestCase):
    def setUp(self):
        self.task = TaskSpec(
            task_id="test", parent_task_id="parent", goal="Verify candidate",
            acceptance=("Read candidate",), depends_on=(),
            role=RoleSpec("test", "model", ("read_file", "run_tests"), AgentSpec()),
            read_paths=("app", "tests"), write_paths=(), workspace="candidate",
            baseline_commit="a" * 40, candidate_commit="b" * 40,
            plan_version=1, plan_digest="c" * 64,
        )
        self.record = dict(task=self.task.export(), status="interrupted", usage_known=False,
                           snapshot_sha256="d" * 64, candidate_commit="b" * 40)

    def prepare(self, record=None, **changes):
        arguments = dict(source_session_id="source", attempt_session_id="new")
        arguments.update(changes)
        return RecoveryAttempt.prepare(self.record if record is None else record, **arguments)

    def test_roundtrip_binds_candidate_snapshot_plan_and_new_session(self):
        attempt = self.prepare()
        self.assertEqual(RecoveryAttempt.restore(attempt.export()), attempt)
        self.assertEqual(attempt.status, "prepared")
        self.assertEqual(attempt.candidate_commit, self.task.candidate_commit)
        self.assertEqual(attempt.source_snapshot_sha256, "d" * 64)
        self.assertEqual(attempt.plan_digest, self.task.plan_digest)
        self.assertNotIn("approval", attempt.export())
        self.assertEqual(self.record["status"], "interrupted")

    def test_requires_interrupted_unknown_usage_and_distinct_session(self):
        for changes in ({"status": "completed"}, {"usage_known": True}, {"usage_known": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(dict(self.record, **changes))
        with self.assertRaises(ValueError):
            self.prepare(attempt_session_id="source")

    def test_rejects_writer_and_missing_or_conflicting_candidate_evidence(self):
        writer = replace(self.task, write_paths=("app",),
                         role=RoleSpec("test", "model", ("propose_patch",), AgentSpec()))
        cases = [dict(self.record, task=writer.export()),
                 dict(self.record, task=replace(self.task, candidate_commit=None).export()),
                 dict(self.record, candidate_commit="e" * 40),
                 dict(self.record, snapshot_sha256="invalid")]
        for record in cases:
            with self.subTest(record=record), self.assertRaises(ValueError):
                self.prepare(record)

    def test_digest_is_order_independent_and_detects_changed_source_evidence(self):
        original = self.prepare()
        self.assertEqual(self.prepare(dict(reversed(list(self.record.items())))), original)
        changed = deepcopy(self.record)
        changed["answer"] = "additional source evidence"
        self.assertNotEqual(self.prepare(changed).source_record_sha256, original.source_record_sha256)

    def test_restore_rejects_unknown_fields_invalid_identifiers_and_bindings(self):
        original = self.prepare().export()
        for changes in ({"approved": True}, {"attempt_id": "../outside"},
                        {"plan_version": True}, {"plan_digest": "bad"},
                        {"source_record_sha256": "bad"}, {"status": "approved"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                RecoveryAttempt.restore(dict(original, **changes))


if __name__ == "__main__":
    unittest.main()
