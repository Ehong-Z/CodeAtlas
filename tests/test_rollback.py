from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import patch

from app.agent.rollback import rollback_integration, inspect_rollback, RollbackConflict
from tests import test_integration


class RollbackTests(unittest.TestCase):
    setUp = test_integration.IntegrationTests.setUp
    git = test_integration.IntegrationTests.git
    task = test_integration.IntegrationTests.task
    writer = test_integration.IntegrationTests.writer
    checkpoint = test_integration.IntegrationTests.checkpoint
    batch = test_integration.IntegrationTests.batch
    integrate = test_integration.IntegrationTests.integrate

    def integrated(self):
        return self.integrate(self.batch())

    def rollback(self, integration, **options):
        defaults = dict(target=self.base / "rollback", approve=lambda preview: True,
                        accept_record=lambda record: True, validate=lambda target, commit: True,
                        on_state=lambda state: None)
        defaults.update(options)
        return rollback_integration(self.root, integration, **defaults)

    def test_inverse_commit_preserves_history_and_ignored_files(self):
        original = self.integrated()
        (self.root / ".git/info/exclude").write_text(".venv/\n", encoding="utf-8")
        (self.root / ".venv").mkdir()
        (self.root / ".venv/keep").write_bytes(b"keep")
        approvals = []
        states = []
        def validate(target, commit):
            self.assertEqual(self.git("rev-parse", "HEAD").strip(), original["candidate_commit"])
            self.assertEqual((target / "app/sample.py").read_bytes(), b"value = 1\n")
            return True
        result = self.rollback(original, approve=lambda value: approvals.append(value) or True,
                               validate=validate, on_state=lambda state: states.append(state["status"]))
        self.assertEqual(result["status"], "completed")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), result["rollback_commit"])
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), original["candidate_commit"])
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"value = 1\n")
        self.assertEqual((self.root / ".venv/keep").read_bytes(), b"keep")
        self.assertEqual([item["action"] for item in approvals], ["create_worktree", "rollback_checkpoint", "apply_rollback"])
        self.assertIn("-value = 2", approvals[-1]["diff"])
        self.assertIn("+value = 1", approvals[-1]["diff"])
        self.assertEqual(states[-2:], ["applying", "completed"])
        self.assertTrue((self.base / "rollback").exists())
        with self.assertRaises(RollbackConflict):
            self.rollback(original, target=self.base / "replay")
        self.assertFalse((self.base / "replay").exists())

    def test_later_unrelated_commits_survive(self):
        original = self.integrated()
        (self.root / "docs/sample.py").write_bytes(b"user docs\n")
        self.git("add", "docs/sample.py")
        self.git("commit", "-m", "user docs")
        later = self.git("rev-parse", "HEAD").strip()
        self.rollback(original)
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), later)
        self.assertEqual((self.root / "docs/sample.py").read_bytes(), b"user docs\n")
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_later_edits_show_diff_without_creating_worktree(self):
        original = self.integrated()
        (self.root / "app/sample.py").write_bytes(b"user edit\n")
        states = []
        with self.assertRaises(RollbackConflict) as caught:
            self.rollback(original, on_state=lambda state: states.append(state))
        self.assertIn("+user edit", caught.exception.details["diff"])
        self.assertTrue(caught.exception.details["workspace_dirty"])
        self.assertEqual(states[-1]["status"], "preserved")
        self.assertEqual(states[-1]["error_code"], "rollback_conflict")
        self.assertFalse((self.base / "rollback").exists())
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"user edit\n")

    def test_later_commit_even_if_restored_blocks(self):
        original = self.integrated()
        for content in (b"user edit\n", b"value = 2\n"):
            (self.root / "app/sample.py").write_bytes(content)
            self.git("add", "app/sample.py")
            self.git("commit", "-m", "user touched task file")
        with self.assertRaises(RollbackConflict) as caught:
            self.rollback(original)
        self.assertEqual(len(caught.exception.details["later_commits"]), 2)
        self.assertEqual(caught.exception.details["diff"], "")
        self.assertFalse((self.base / "rollback").exists())

    def test_new_task_file_removed_by_rollback(self):
        writer = replace(self.writer(), write_paths=("app",))
        (self.worktrees[0] / "app/new.py").write_bytes(b"task file\n")
        with patch.object(self, "writer", return_value=writer):
            original = self.integrated()
        self.rollback(original)
        self.assertFalse((self.root / "app/new.py").exists())
        self.assertFalse((self.base / "rollback/app/new.py").exists())
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_checkpoint_denial_keeps_main_and_isolated_files(self):
        original = self.integrated()
        with self.assertRaises(PermissionError):
            self.rollback(original, approve=lambda preview: preview["action"] != "rollback_checkpoint")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), original["candidate_commit"])
        self.assertEqual((self.base / "rollback/app/sample.py").read_bytes(), b"value = 2\n")

    def test_final_denial_and_validation_failure_preserve_inverse_commit(self):
        original = self.integrated()
        with self.assertRaises(PermissionError):
            self.rollback(original, approve=lambda preview: preview["action"] != "apply_rollback")
        with self.assertRaises(ValueError):
            self.rollback(original, target=self.base / "failed", validate=lambda target, commit: False)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), original["candidate_commit"])
        for target in (self.base / "rollback", self.base / "failed"):
            self.assertEqual((target / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_final_approval_drift_preserves_user_changes(self):
        original = self.integrated()
        def mutate(preview):
            if preview["action"] == "apply_rollback":
                (self.root / "app/sample.py").write_bytes(b"late edit\n")
            return True
        with self.assertRaises(RollbackConflict):
            self.rollback(original, approve=mutate)
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"late edit\n")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), original["candidate_commit"])

    def test_wrong_record_and_host_rejection_prevent_creation(self):
        original = self.integrated()
        for changes in ({"status": "applying"}, {"main_workspace": str(self.worktrees[0])},
                        {"changed_paths": ["docs/sample.py"]}, {"candidate_commit": "HEAD"}):
            record = dict(original, **changes)
            with self.assertRaises(ValueError):
                self.rollback(record)
        with self.assertRaises(ValueError):
            self.rollback(original, accept_record=lambda record: False)
        self.assertFalse((self.base / "rollback").exists())

    def test_persistence_failure_before_main_application_never_replays(self):
        original = self.integrated()
        states = []
        def fail(state):
            states.append(deepcopy(state))
            if state["status"] == "applying":
                raise OSError("disk full")
        with self.assertRaises(OSError):
            self.rollback(original, on_state=fail)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), original["candidate_commit"])
        self.assertEqual(states[-1]["status"], "preserved")
        self.assertIsNotNone(states[-1]["rollback_commit"])
        previous_count = len(states)
        with self.assertRaises(ValueError):
            self.rollback(original, on_state=lambda state: states.append(state))
        self.assertEqual(len(states), previous_count)

    def test_validation_cannot_change_inverse_and_branch_switch_blocks(self):
        original = self.integrated()
        def mutate(target, commit):
            (target / "app/sample.py").write_bytes(b"unvalidated edit\n")
            return True
        with self.assertRaises(ValueError):
            self.rollback(original, validate=mutate)
        self.git("switch", "-c", "another")
        with self.assertRaises(ValueError):
            self.rollback(original, target=self.base / "another")
        self.assertFalse((self.base / "another").exists())

    def test_lost_completion_receipt_reconciles_without_replaying(self):
        original = self.integrated()
        durable = []
        def fail(state):
            if state["status"] == "completed":
                raise OSError("receipt lost")
            durable.append(deepcopy(state))
        with self.assertRaises(OSError):
            self.rollback(original, on_state=fail)
        result = inspect_rollback(self.root, durable[-1])
        self.assertEqual(result["status"], "applied")
        self.assertFalse(result["approval_restored"])
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), durable[-1]["rollback_commit"])
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"value = 1\n")

    def test_unapplied_receipt_and_branch_drift_reconcile_without_writes(self):
        original = self.integrated()
        states = []
        with self.assertRaises(PermissionError):
            self.rollback(original, approve=lambda preview: preview["action"] != "apply_rollback",
                           on_state=lambda state: states.append(state))
        self.assertEqual(inspect_rollback(self.root, states[-1])["status"], "not_applied")
        self.git("commit", "--allow-empty", "-m", "later unrelated commit")
        self.assertEqual(inspect_rollback(self.root, states[-1])["status"], "diverged")
        self.git("switch", "-c", "other")
        self.assertEqual(inspect_rollback(self.root, states[-1])["status"], "unknown")

    def test_dirty_index_blocks_and_is_preserved(self):
        original = self.integrated()
        (self.root / "app/sample.py").write_bytes(b"staged edit\n")
        self.git("add", "app/sample.py")
        with self.assertRaises(RollbackConflict):
            self.rollback(original)
        self.assertEqual(self.git("show", ":app/sample.py"), "staged edit\n")
        self.assertFalse((self.base / "rollback").exists())

    def test_hidden_index_flags_cannot_hide_user_edits(self):
        original = self.integrated()
        self.git("update-index", "--assume-unchanged", "app/sample.py")
        (self.root / "app/sample.py").write_bytes(b"hidden user edit\n")
        with self.assertRaises(RollbackConflict) as caught:
            self.rollback(original)
        self.assertTrue(caught.exception.details["index_flags_unsupported"])
        self.assertEqual((self.root / "app/sample.py").read_bytes(), b"hidden user edit\n")
        self.assertFalse((self.base / "rollback").exists())

    def test_written_file_hash_cannot_be_replaced_by_git_clean_status(self):
        original = self.integrated()
        original["written_files"][0]["sha256"] = "0" * 64
        with self.assertRaises(RollbackConflict) as caught:
            self.rollback(original)
        self.assertTrue(caught.exception.details["written_files_changed"])
        self.assertFalse((self.base / "rollback").exists())

    def test_user_deletion_reports_conflict_and_preserves_deletion(self):
        original = self.integrated()
        (self.root / "app/sample.py").unlink()
        with self.assertRaises(RollbackConflict) as caught:
            self.rollback(original)
        self.assertIn("deleted file", caught.exception.details["diff"])
        self.assertFalse((self.root / "app/sample.py").exists())
        self.assertFalse((self.base / "rollback").exists())


if __name__ == "__main__":
    unittest.main()
