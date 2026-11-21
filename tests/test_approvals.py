import unittest
from concurrent.futures import ThreadPoolExecutor

from app.policy.approvals import ApprovalConflict, ApprovalSession


class ApprovalTests(unittest.TestCase):
    def session(self, clock=None):
        return ApprovalSession(actor="local-user", run_id="run-one", workspace=".", policy_version="v1", clock=clock)

    def test_confirmation_requires_successful_preview(self):
        session = self.session()
        proposal = session.propose("apply_patch", {"path": "a.py"}, target_snapshot="sha256-old")
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="sha256-old")
        with self.assertRaises(RuntimeError):
            session.preview(proposal["operation_id"], emit=lambda preview: (_ for _ in ()).throw(RuntimeError()))
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="sha256-old")
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        approved = session.confirm(proposal["operation_id"], target_snapshot="sha256-old")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["arguments"], {"path": "a.py"})

    def test_input_and_preview_mutations_do_not_change_proposal(self):
        session = self.session()
        arguments = {"path": "a.py"}
        proposal = session.propose("apply_patch", arguments, target_snapshot="sha256-old")
        arguments["path"] = "private.env"
        proposal["arguments"]["path"] = "other.py"
        def mutate(preview):
            preview["arguments"]["path"] = "mutated.py"
        session.preview(proposal["operation_id"], emit=mutate)
        self.assertEqual(session.confirm(proposal["operation_id"], target_snapshot="sha256-old")["arguments"]["path"], "a.py")

    def test_changed_target_and_expired_approval_are_rejected(self):
        now = [0.0]
        session = self.session(clock=lambda: now[0])
        proposal = session.propose("apply_patch", {}, target_snapshot="old", ttl_seconds=10)
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="new")
        proposal = session.propose("apply_patch", {}, target_snapshot="old", ttl_seconds=10)
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        now[0] = 10
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="old")

    def test_other_session_denial_and_repeated_confirmation_cannot_grant(self):
        session = self.session()
        proposal = session.propose("apply_patch", {}, target_snapshot="old")
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        with self.assertRaises(ApprovalConflict):
            self.session().confirm(proposal["operation_id"], target_snapshot="old")
        session.cancel(proposal["operation_id"])
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="old")
        proposal = session.propose("apply_patch", {}, target_snapshot="old")
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        session.confirm(proposal["operation_id"], target_snapshot="old")
        with self.assertRaises(ApprovalConflict):
            session.confirm(proposal["operation_id"], target_snapshot="old")
        session.close()
        with self.assertRaises(ApprovalConflict):
            session.propose("apply_patch", {}, target_snapshot="old")

    def approved(self, session, *, ttl_seconds=300):
        proposal = session.propose("run_tests", {"paths": ["tests"]}, target_snapshot="snapshot", ttl_seconds=ttl_seconds)
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        return session.confirm(proposal["operation_id"], target_snapshot="snapshot")

    def consume(self, session, operation_id):
        return session.consume(operation_id, action="run_tests", arguments={"paths": ["tests"]}, target_snapshot="snapshot")

    def test_execution_requires_approval_and_cannot_replay(self):
        session = self.session()
        proposal = session.propose("run_tests", {"paths": ["tests"]}, target_snapshot="snapshot")
        with self.assertRaises(ApprovalConflict):
            self.consume(session, proposal["operation_id"])
        approved = self.approved(session)
        executing = self.consume(session, approved["operation_id"])
        self.assertEqual(executing["status"], "executing")
        with self.assertRaises(ApprovalConflict):
            self.consume(session, approved["operation_id"])
        finished = session.complete(approved["operation_id"], status="succeeded", receipt={"exit_code": 0})
        self.assertEqual(finished["receipt"], {"exit_code": 0})
        with self.assertRaises(ApprovalConflict):
            self.consume(session, approved["operation_id"])
        with self.assertRaises(ApprovalConflict):
            session.complete(approved["operation_id"], status="succeeded", receipt={"exit_code": 0})

    def test_execution_rechecks_identity_parameters_snapshot_and_expiry(self):
        now = [0.0]
        session = self.session(clock=lambda: now[0])
        approved = self.approved(session, ttl_seconds=10)
        operation_id = approved["operation_id"]
        for kwargs in ({"action": "apply_patch", "arguments": {"paths": ["tests"]}, "target_snapshot": "snapshot"}, {"action": "run_tests", "arguments": {"paths": ["other"]}, "target_snapshot": "snapshot"}, {"action": "run_tests", "arguments": {"paths": ["tests"]}, "target_snapshot": "changed"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ApprovalConflict):
                session.consume(operation_id, **kwargs)
        now[0] = 10
        with self.assertRaises(ApprovalConflict):
            self.consume(session, operation_id)
        session = self.session()
        approved = self.approved(session)
        session.policy_version = "changed"
        with self.assertRaises(ApprovalConflict):
            self.consume(session, approved["operation_id"])

    def test_rejected_and_foreign_session_approvals_cannot_execute(self):
        session = self.session()
        approved = self.approved(session)
        foreign = self.session()
        self.assertNotEqual(session.session_id, foreign.session_id)
        with self.assertRaises(ApprovalConflict):
            self.consume(foreign, approved["operation_id"])
        session.cancel(approved["operation_id"])
        with self.assertRaises(ApprovalConflict):
            self.consume(session, approved["operation_id"])

    def test_execution_token_is_atomic_across_concurrent_consumers(self):
        session = self.session()
        approved = self.approved(session)

        def attempt():
            try:
                self.consume(session, approved["operation_id"])
                return True
            except ApprovalConflict:
                return False

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: attempt(), range(8)))
        self.assertEqual(sum(results), 1)

    def test_ttl_and_receipts_must_be_finite_serializable_and_bounded(self):
        session = self.session()
        for ttl_seconds in (float("nan"), float("inf"), float("-inf"), 0, True, 3601):
            with self.subTest(ttl_seconds=ttl_seconds), self.assertRaises(ValueError):
                session.propose("run_tests", {}, ttl_seconds=ttl_seconds)
        approved = self.approved(session)
        self.consume(session, approved["operation_id"])
        with self.assertRaises(ValueError):
            session.complete(approved["operation_id"], status="approved", receipt={})
        with self.assertRaises(ValueError):
            session.complete(approved["operation_id"], status="succeeded", receipt={"value": float("nan")})
        self.assertEqual(session.inspect(approved["operation_id"])["status"], "executing")

    def test_inspect_returns_isolated_copy_and_close_revokes_approvals(self):
        session = self.session()
        approved = self.approved(session)
        operation = session.inspect(approved["operation_id"])
        operation["arguments"]["paths"].append("other")
        self.assertEqual(session.inspect(approved["operation_id"])["arguments"], {"paths": ["tests"]})
        session.close()
        with self.assertRaises(ApprovalConflict):
            self.consume(session, approved["operation_id"])

    def test_every_identity_binding_invalidates_existing_approval_when_changed(self):
        for field in ("actor", "run_id", "workspace", "policy_version", "session_id"):
            session = self.session()
            approved = self.approved(session)
            setattr(session, field, "changed")
            with self.subTest(field=field), self.assertRaises(ApprovalConflict):
                self.consume(session, approved["operation_id"])

    def test_json_type_aliases_and_bool_integer_equivalence_do_not_change_approval(self):
        session = self.session()
        for arguments in ({"value": (1, 2)}, {"value": {1: "value"}}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                session.propose("run_tests", arguments)
        proposal = session.propose("run_tests", {"value": 1})
        session.preview(proposal["operation_id"], emit=lambda preview: None)
        session.confirm(proposal["operation_id"])
        with self.assertRaises(ApprovalConflict):
            session.consume(proposal["operation_id"], action="run_tests", arguments={"value": True})


if __name__ == "__main__":
    unittest.main()
