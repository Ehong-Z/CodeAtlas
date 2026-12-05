import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.core.workspace_lock import WorkspaceBusyError, WorkspaceWriteLease, workspace_write_scope, ownership_root, workspace_control_directory


class WorkspaceLockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.patcher = patch("app.core.workspace_lock.ownership_root", return_value=self.root / "locks")
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_exclusive_owner_and_nested_internal_scopes(self):
        with WorkspaceWriteLease(self.workspace):
            with workspace_write_scope(self.workspace):
                with self.assertRaises(WorkspaceBusyError):
                    WorkspaceWriteLease(self.workspace).acquire()
        with WorkspaceWriteLease(self.workspace):
            pass

    def test_different_workspaces_are_independent(self):
        other = self.root / "other"
        other.mkdir()
        with WorkspaceWriteLease(self.workspace), WorkspaceWriteLease(other):
            pass

    def test_workspace_cannot_expose_ownership_root_or_its_children(self):
        with self.assertRaises(ValueError):
            WorkspaceWriteLease(self.root).acquire()
        self.assertFalse((self.root / "locks").exists())
        child = self.root / "locks" / "project"
        child.mkdir(parents=True)
        with self.assertRaises(ValueError):
            WorkspaceWriteLease(child).acquire()
        self.assertEqual(list((self.root / "locks").rglob("write.lock")), [])

    def test_borrowed_scope_keeps_ownership_until_last_reference_and_release_is_idempotent(self):
        lease = WorkspaceWriteLease(self.workspace).acquire()
        lease.assert_owned(self.workspace)
        with workspace_write_scope(self.workspace):
            lease.release()
            lease.release()
            with self.assertRaises(WorkspaceBusyError):
                lease.assert_owned(self.workspace)
            with self.assertRaises(WorkspaceBusyError):
                WorkspaceWriteLease(self.workspace).acquire()
        with WorkspaceWriteLease(self.workspace):
            pass

    def test_hardlinked_lock_is_rejected_without_damaging_link(self):
        control = workspace_control_directory(self.workspace)
        original = self.root / "original"
        original.write_bytes(b"sentinel")
        os.link(original, control / "write.lock")
        with self.assertRaises(OSError):
            WorkspaceWriteLease(self.workspace).acquire()
        self.assertEqual(original.read_bytes(), b"sentinel")

    def test_os_lock_failure_is_a_busy_error(self):
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with patch(target, side_effect=OSError("busy")), self.assertRaises(WorkspaceBusyError):
            WorkspaceWriteLease(self.workspace).acquire()
        with WorkspaceWriteLease(self.workspace):
            pass

    def test_inherited_scope_cannot_borrow_or_release_new_process_ownership(self):
        lease = WorkspaceWriteLease(self.workspace).acquire()
        try:
            with patch.object(lease, "_pid", -1):
                with self.assertRaises(WorkspaceBusyError):
                    with workspace_write_scope(self.workspace):
                        pass
                lease._drop()
            lease.assert_owned(self.workspace)
        finally:
            lease.release()

    def test_fork_reset_closes_inherited_handles_and_clears_mapping(self):
        from app.core.workspace_lock import _after_fork
        leases = {"first": SimpleNamespace(_descriptor=123, _released=False), "second": SimpleNamespace(_descriptor=None, _released=False)}
        with patch("app.core.workspace_lock._held", leases), patch("app.core.workspace_lock.os.close") as close:
            _after_fork()
            close.assert_called_once_with(123)
            self.assertEqual(leases, {})

    def test_fixed_root_does_not_follow_environment_overrides(self):
        before = ownership_root()
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "XDG_STATE_HOME": str(self.root), "HOME": str(self.root)}):
            self.assertEqual(ownership_root(), before)

    def test_os_account_directory_lookup_failure_is_not_silently_replaced(self):
        if os.name != "nt":
            return
        with patch("ctypes.windll.shell32.SHGetFolderPathW", return_value=1), self.assertRaises(OSError):
            ownership_root()

    def test_posix_shared_writable_lock_root_is_rejected(self):
        if os.name == "nt":
            return
        directory = self.root / "locks"
        directory.mkdir(mode=0o777)
        directory.chmod(0o777)
        with self.assertRaises(OSError):
            WorkspaceWriteLease(self.workspace).acquire()

    def test_windows_case_equivalence(self):
        if os.name != "nt":
            return
        with WorkspaceWriteLease(self.workspace):
            with self.assertRaises(WorkspaceBusyError):
                WorkspaceWriteLease(str(self.workspace).upper()).acquire()

