import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.execution.snapshot import CapturedWorkspace, capture_snapshot
from app.harness.checkpoint import build_checkpoint


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def repository(self, head="ref: refs/heads/main\n"):
        marker = self.root / ".git"
        marker.mkdir()
        (marker / "HEAD").write_text(head, encoding="utf-8")
        return marker

    def test_snapshot_projects_only_manifest_hashes_and_metadata(self):
        (self.root / "src").mkdir()
        body = b"credential-body-must-not-persist\n"
        (self.root / "src" / "main.py").write_bytes(body)
        snapshot = capture_snapshot(self.root, ["src"])
        checkpoint = build_checkpoint(self.root, "phase4a-v1", snapshot=snapshot, budgets={"model_calls": 2, "repair_attempts": 0})
        self.assertEqual(checkpoint["workspace"], str(self.root.resolve()))
        self.assertEqual(checkpoint["schema_version"], 1)
        self.assertEqual(checkpoint["policy_version"], "phase4a-v1")
        self.assertEqual(checkpoint["snapshot_status"], "captured")
        self.assertEqual(checkpoint["snapshot_sha256"], snapshot.fingerprint)
        self.assertEqual(checkpoint["files"], [{"path": "src/main.py", "sha256": hashlib.sha256(body).hexdigest(), "size_bytes": len(body), "mode": snapshot.manifest()["files"][0]["mode"]}])
        self.assertEqual(checkpoint["directories"], [".", "src"])
        self.assertEqual(checkpoint["budgets"], {"model_calls": 2, "repair_attempts": 0})
        self.assertNotIn(body.decode(), json.dumps(checkpoint))
        checkpoint["files"][0]["path"] = "changed"
        self.assertEqual(snapshot.manifest()["files"][0]["path"], "src/main.py")

    def test_missing_snapshot_does_not_scan_source_or_run_any_process(self):
        (self.root / ".env").write_text("TOKEN=never-read", encoding="utf-8")
        with patch("app.execution.snapshot.capture_snapshot") as capture, patch("app.execution.process.run_bounded_process") as process, patch("os.scandir") as scan:
            checkpoint = build_checkpoint(self.root, "phase4a-v1")
        capture.assert_not_called()
        process.assert_not_called()
        scan.assert_not_called()
        self.assertEqual(checkpoint["snapshot_status"], "not_captured")
        self.assertIsNone(checkpoint["snapshot_sha256"])
        self.assertEqual(checkpoint["files"], [])
        self.assertEqual(checkpoint["directories"], [])
        self.assertEqual(checkpoint["git_head_status"], "not_repository")
        self.assertIsNone(checkpoint["git_head"])

    def test_parent_repository_is_not_used(self):
        self.repository("a" * 40 + "\n")
        child = self.root / "child"
        child.mkdir()
        checkpoint = build_checkpoint(child, "phase4a-v1")
        self.assertEqual(checkpoint["git_head_status"], "not_repository")
        self.assertIsNone(checkpoint["git_head"])

    def test_git_head_is_resolved_without_retaining_branch_or_config(self):
        marker = self.repository("ref: refs/heads/private-branch-name\n")
        branch = marker / "refs" / "heads" / "private-branch-name"
        branch.parent.mkdir(parents=True)
        branch.write_text("b" * 40 + "\n", encoding="ascii")
        (marker / "config").write_text("secret_config=credential-sentinel", encoding="utf-8")
        checkpoint = build_checkpoint(self.root, "phase4a-v1")
        self.assertEqual(checkpoint["git_head_status"], "captured")
        self.assertEqual(checkpoint["git_head"], "b" * 40)
        self.assertNotIn("private-branch-name", json.dumps(checkpoint))
        self.assertNotIn("credential-sentinel", json.dumps(checkpoint))

    def test_unborn_and_detached_sha256_head(self):
        marker = self.repository()
        unborn = build_checkpoint(self.root, "phase4a-v1")
        self.assertEqual(unborn["git_head_status"], "unborn")
        self.assertIsNone(unborn["git_head"])
        (marker / "HEAD").write_text("c" * 64 + "\n", encoding="ascii")
        self.assertEqual(build_checkpoint(self.root, "phase4a-v1")["git_head"], "c" * 64)

    def test_packed_ref_head_is_resolved(self):
        marker = self.repository()
        (marker / "packed-refs").write_text("# pack-refs\n" + "d" * 40 + " refs/heads/main\n", encoding="ascii")
        self.assertEqual(build_checkpoint(self.root, "phase4a-v1")["git_head"], "d" * 40)

    def test_malformed_or_oversized_head_is_unavailable(self):
        marker = self.repository()
        for content in (b"ref: refs/../../outside\n", b"invalid head\n", b"x" * 4097, b"\xff"):
            with self.subTest(content=content[:20]):
                (marker / "HEAD").write_bytes(content)
                checkpoint = build_checkpoint(self.root, "phase4a-v1")
                self.assertEqual(checkpoint["git_head_status"], "unavailable")
                self.assertIsNone(checkpoint["git_head"])

    def test_symlink_git_head_is_unavailable(self):
        marker = self.repository()
        original = self.root / "ordinary.txt"
        original.write_text("e" * 40 + "\n", encoding="ascii")
        (marker / "HEAD").unlink()
        try:
            (marker / "HEAD").symlink_to(original)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic link creation is unavailable.")
        self.assertEqual(build_checkpoint(self.root, "phase4a-v1")["git_head_status"], "unavailable")

    def test_hard_link_git_head_is_unavailable(self):
        marker = self.repository("f" * 40 + "\n")
        try:
            os.link(marker / "HEAD", self.root / "alias.txt")
        except (OSError, NotImplementedError):
            self.skipTest("Hard link creation is unavailable.")
        self.assertEqual(build_checkpoint(self.root, "phase4a-v1")["git_head_status"], "unavailable")

    def test_different_workspace_or_non_snapshot_object_is_rejected(self):
        (self.root / "main.py").write_text("fixture", encoding="utf-8")
        snapshot = capture_snapshot(self.root, ["main.py"])
        other = self.root / "other"
        other.mkdir()
        for value, workspace in ((snapshot, other), ({"files": []}, self.root)):
            with self.subTest(workspace=workspace), self.assertRaises(ValueError):
                build_checkpoint(workspace, "phase4a-v1", snapshot=value)

    def test_mutated_manifest_is_rejected(self):
        (self.root / "main.py").write_text("fixture", encoding="utf-8")
        snapshot = capture_snapshot(self.root, ["main.py"])
        altered = snapshot.manifest()
        altered["files"][0]["sha256"] = "a" * 64
        forged = CapturedWorkspace(snapshot.workspace_root, snapshot._files, snapshot._directories, altered)
        with self.assertRaises(ValueError):
            build_checkpoint(self.root, "phase4a-v1", snapshot=forged)

    def test_budget_unknown_keys_values_and_booleans_are_rejected(self):
        for budgets in ({"token": "private-sentinel"}, {"model_calls": "private-sentinel"}, {"tool_calls": True}, {"repair_attempts": -1}, []):
            with self.subTest(budgets=budgets), self.assertRaises(ValueError) as raised:
                build_checkpoint(self.root, "phase4a-v1", budgets=budgets)
            self.assertNotIn("private-sentinel", str(raised.exception))

    def test_snapshot_status_is_fixed_metadata(self):
        for status in ("unavailable", "cancelled", "timeout"):
            self.assertEqual(build_checkpoint(self.root, "phase4a-v1", snapshot_status=status)["snapshot_status"], status)
        for status in ("captured", "token=private-sentinel", [], True):
            with self.subTest(status=status), self.assertRaises(ValueError):
                build_checkpoint(self.root, "phase4a-v1", snapshot_status=status)

    def test_invalid_policy_version_is_rejected(self):
        for policy in ("", " ", "v1\nprivate", "x" * 129, None, "token=private-sentinel"):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                build_checkpoint(self.root, policy)


if __name__ == "__main__":
    unittest.main()
