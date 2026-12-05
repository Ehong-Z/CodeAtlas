from pathlib import Path
import tempfile
import unittest

from app.core.workspace_lock import WorkspaceBusyError, WorkspaceWriteLease
from app.agent.persistence import SQLiteStore
from scripts.state_backup import backup_state, restore_state, verify_backup


class StateBackupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.state = self.root / 'state'
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            store.create_session(session_id='confirmed', run_id='run', workspace=self.workspace, policy_version='test-v1')
        from app.core.workspace_recovery import WorkspaceRecoveryRegistry
        WorkspaceRecoveryRegistry(self.workspace).ensure_clear()
        (self.state / 'unknown').write_bytes(b'preserve')

    def test_stopped_backup_hash_restore_and_tamper_refusal(self):
        target = self.root / 'backup'
        manifest = backup_state(self.workspace, self.state, target)
        self.assertTrue(any(item.startswith('authority/') for item in manifest['files']))
        verify_backup(target)
        restored = self.root / 'restored'
        restore_state(self.workspace, target, restored)
        self.assertEqual((restored / 'unknown').read_bytes(), b'preserve')
        with SQLiteStore(restored, workspace=self.workspace) as store:
            self.assertEqual(store.list_sessions()[0]['session_id'], 'confirmed')
        with self.assertRaises(FileExistsError):
            restore_state(self.workspace, target, restored)
        (target / 'state' / 'unknown').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            restore_state(self.workspace, target, self.root / 'refused')
        self.assertFalse((self.root / 'refused').exists())

    def test_active_writer_missing_source_and_foreign_workspace_are_rejected(self):
        with WorkspaceWriteLease(self.workspace):
            with self.assertRaises(WorkspaceBusyError):
                backup_state(self.workspace, self.state, self.root / 'busy')
        with self.assertRaises((OSError, ValueError)):
            backup_state(self.workspace, self.root / 'missing', self.root / 'missing-backup')
        self.assertFalse((self.root / 'missing').exists())
        backup_state(self.workspace, self.state, self.root / 'backup')
        foreign = self.root / 'foreign'
        foreign.mkdir()
        with self.assertRaises(ValueError):
            restore_state(foreign, self.root / 'backup', self.root / 'foreign-state')


if __name__ == '__main__':
    unittest.main()
