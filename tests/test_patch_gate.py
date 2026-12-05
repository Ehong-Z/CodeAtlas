import hashlib
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from app.execution.backend import UnavailableBackend
from app.execution.gate import ExecutionGate
from app.agent.persistence import PersistenceError
from app.policy.approvals import ApprovalConflict
from app.policy.authorization import AuthorizationContext
from app.tools.controlled import ControlledToolRegistry


class PatchGateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.target = self.root / "example.py"
        self.original = b"user_note = 'keep'\nvalue = 1\n"
        self.target.write_bytes(self.original)
        context = AuthorizationContext("user", "patch-run", str(self.root), capabilities=frozenset({"apply_patch", "run_tests"}))
        self.gate = ExecutionGate(context, UnavailableBackend())
        self.addCleanup(self.gate.close)

    def arguments(self, path="example.py", content="user_note = 'keep'\nvalue = 2\n"):
        original = (self.root / path).read_bytes()
        return {"changes": [{"path": path, "base_sha256": hashlib.sha256(original).hexdigest(), "content": content}]}

    def proposal(self, arguments=None):
        self.assertTrue(hasattr(self.gate, "propose_patch"), "ExecutionGate must expose the approved patch proposal boundary")
        result = self.gate.propose_patch(arguments or self.arguments())
        self.assertEqual(result["status"], "awaiting_approval")
        return result["operation_id"]

    def approve(self, operation_id):
        previews = []
        self.gate.preview(operation_id, emit=previews.append)
        self.gate.confirm(operation_id)
        return previews[0]

    def test_patch_preview_shows_diff_and_never_writes(self):
        operation_id = self.proposal()
        previews = []
        self.gate.preview(operation_id, emit=previews.append)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertIn("-value = 1", previews[0]["diff"])
        self.assertIn("+value = 2", previews[0]["diff"])
        self.assertEqual(previews[0]["operation"]["action"], "apply_patch")

    def test_patch_requires_successful_preview_and_confirmation(self):
        operation_id = self.proposal()
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        with self.assertRaises(ApprovalConflict):
            self.gate.confirm(operation_id)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_denied_patch_never_writes_and_is_not_requested_again(self):
        arguments = self.arguments()
        operation_id = self.proposal(arguments)
        self.gate.preview(operation_id, emit=lambda preview: None)
        self.gate.deny(operation_id)
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.gate.propose_patch(arguments)["status"], "denied")

    def test_approved_patch_preserves_current_user_content_and_cannot_replay(self):
        operation_id = self.proposal()
        self.approve(operation_id)
        result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "user_note = 'keep'\nvalue = 2\n")
        self.assertEqual(self.gate.approvals.inspect(operation_id)["status"], "succeeded")
        with self.assertRaises(ApprovalConflict):
            self.gate.execute(operation_id)

    def test_wrong_base_hash_is_rejected_before_preview_or_write(self):
        arguments = self.arguments()
        arguments["changes"][0]["base_sha256"] = "0" * 64
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        with self.assertRaises((ApprovalConflict, ValueError)):
            self.gate.propose_patch(arguments)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_source_changes_invalidate_preview_and_approved_patch(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                self.target.write_bytes(self.original)
                operation_id = self.proposal()
                self.gate.preview(operation_id, emit=lambda preview: None)
                if confirmed:
                    self.gate.confirm(operation_id)
                changed = self.original + b"user_added = True\n"
                self.target.write_bytes(changed)
                with self.assertRaises((ApprovalConflict, ValueError)):
                    if confirmed:
                        self.gate.execute(operation_id)
                    else:
                        self.gate.confirm(operation_id)
                self.assertEqual(self.target.read_bytes(), changed)

    def test_cross_file_conflict_is_checked_before_any_target_is_written(self):
        second = self.root / "second.py"
        second.write_text("second = 1\n", encoding="utf-8")
        arguments = self.arguments()
        arguments["changes"].extend(self.arguments("second.py", "second = 2\n")["changes"])
        operation_id = self.proposal(arguments)
        self.approve(operation_id)
        second.write_text("second = 'user edit'\n", encoding="utf-8")
        with self.assertRaises((ApprovalConflict, ValueError, PersistenceError)):
            self.gate.execute(operation_id)
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(second.read_text(encoding="utf-8"), "second = 'user edit'\n")

    def test_patch_without_capability_is_denied(self):
        gate = ExecutionGate(AuthorizationContext("user", "readonly-run", str(self.root), capabilities=frozenset()), UnavailableBackend())
        self.addCleanup(gate.close)
        self.assertTrue(hasattr(gate, "propose_patch"), "patch proposal boundary is missing")
        self.assertEqual(gate.propose_patch(self.arguments())["status"], "denied")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_model_can_propose_patch_but_cannot_approve_or_apply_it(self):
        registry = ControlledToolRegistry(self.gate)
        self.assertIn("propose_patch", {schema["name"] for schema in registry.schemas()})
        result = registry.execute("propose_patch", self.arguments())
        self.assertEqual(result["status"], "awaiting_approval")
        for name in ("apply_patch", "confirm", "approve", "execute"):
            with self.subTest(name=name):
                self.assertEqual(registry.execute(name, {})["status"], "denied")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_mutating_proposal_or_preview_copies_cannot_change_approved_content(self):
        arguments = self.arguments()
        operation_id = self.proposal(arguments)
        arguments["changes"][0]["content"] = "unexpected = True\n"
        preview = self.approve(operation_id)
        preview["operation"]["arguments"].clear()
        self.assertEqual(self.gate.execute(operation_id)["status"], "succeeded")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "user_note = 'keep'\nvalue = 2\n")

    def test_sensitive_and_outside_paths_are_rejected(self):
        sensitive = self.root / ".env"
        sensitive.write_bytes(b"fixture")
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        for path in (".env", "../example.py", str(self.target), "example.py:stream"):
            arguments = {"changes": [{"path": path, "base_sha256": hashlib.sha256(b"fixture").hexdigest(), "content": "changed"}]}
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.gate.propose_patch(arguments)
        self.assertEqual(sensitive.read_bytes(), b"fixture")
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_hard_link_target_is_rejected_without_changing_either_name(self):
        alias = self.root / "alias.py"
        try:
            os.link(self.target, alias)
        except (OSError, NotImplementedError):
            self.skipTest("Hard link creation is unavailable.")
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        with self.assertRaises(ValueError):
            self.gate.propose_patch(self.arguments())
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(alias.read_bytes(), self.original)

    def test_symlink_target_is_rejected(self):
        alias = self.root / "alias.py"
        try:
            alias.symlink_to(self.target)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic link creation is unavailable.")
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        with self.assertRaises(ValueError):
            self.gate.propose_patch(self.arguments("alias.py"))
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_patch_content_and_file_count_are_bounded(self):
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        arguments = self.arguments(content="x" * (64 * 1024 + 1))
        with self.assertRaises(ValueError):
            self.gate.propose_patch(arguments)
        changes = []
        for index in range(17):
            target = self.root / f"file_{index}.py"
            target.write_bytes(b"value = 1\n")
            changes.extend(self.arguments(target.name, "value = 2\n")["changes"])
        with self.assertRaises(ValueError):
            self.gate.propose_patch({"changes": changes})
        self.assertTrue(all((self.root / change["path"]).read_bytes() == b"value = 1\n" for change in changes))

    def test_cancellation_after_confirmation_does_not_write(self):
        operation_id = self.proposal()
        self.approve(operation_id)
        self.gate.cancelled = lambda: True
        with self.assertRaises(ValueError):
            self.gate.execute(operation_id)
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_expired_deadline_prevents_patch_proposal(self):
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        self.gate.deadline = time.monotonic() - 1
        with self.assertRaises(ValueError):
            self.gate.propose_patch(self.arguments())
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_partial_write_failure_records_unknown_and_cannot_replay(self):
        second = self.root / "second.py"
        second.write_text("second = 1\n", encoding="utf-8")
        arguments = self.arguments()
        arguments["changes"].extend(self.arguments("second.py", "second = 2\n")["changes"])
        operation_id = self.proposal(arguments)
        self.approve(operation_id)
        original_replace = os.replace
        replacements = 0

        def replace(source, destination, **options):
            nonlocal replacements
            if Path(destination).parent == self.root:
                replacements += 1
            if Path(destination).parent == self.root and replacements == 2:
                raise OSError("second file cannot be replaced")
            return original_replace(source, destination, **options)

        with patch("app.tools.patches.os.replace", side_effect=replace):
            result = self.gate.execute(operation_id)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(self.gate.approvals.inspect(operation_id)["status"], "unknown")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "user_note = 'keep'\nvalue = 2\n")
        self.assertEqual(second.read_text(encoding="utf-8"), "second = 1\n")
        with self.assertRaises((ApprovalConflict, ValueError, PersistenceError)):
            self.gate.execute(operation_id)

    def test_empty_duplicate_and_unknown_patch_parameters_are_rejected(self):
        self.assertTrue(hasattr(self.gate, "propose_patch"), "patch proposal boundary is missing")
        arguments = self.arguments()
        unknown_change = {**arguments["changes"][0], "delete": True}
        for invalid in ({"changes": []}, {"changes": arguments["changes"] * 2}, {"changes": [unknown_change]}, {**arguments, "command": "ignored"}):
            with self.subTest(arguments=invalid), self.assertRaises(ValueError):
                self.gate.propose_patch(invalid)
        self.assertEqual(self.target.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
