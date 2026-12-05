from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.agent.persistence import PersistenceError, SQLiteStore


class StorageBudgetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.store = SQLiteStore(self.root / 'state', workspace=self.workspace)
        self.addCleanup(self.store.close)

    def test_full_state_refuses_new_work_preserves_unknown_and_allows_receipt_reserve(self):
        unknown = self.store.state_directory / 'unknown-evidence'
        unknown.write_bytes(b'preserve')
        with patch.object(self.store, 'state_max_bytes', 1, create=True):
            with self.assertRaises(PersistenceError):
                self.store.create_session(session_id='refused', run_id='run', workspace=str(self.workspace), policy_version='test-v1')
        self.assertEqual(unknown.read_bytes(), b'preserve')
        self.assertEqual(self.store.list_sessions(), [])

    def test_low_disk_refuses_new_work_without_creating_session(self):
        with patch('app.agent.persistence.shutil.disk_usage') as usage:
            usage.return_value.free = 1024
            with self.assertRaises(PersistenceError):
                self.store.create_session(session_id='refused', run_id='run', workspace=str(self.workspace), policy_version='test-v1')
        self.assertEqual(self.store.list_sessions(), [])

    def test_existing_session_can_record_final_receipt_inside_reserved_budget(self):
        self.store.create_session(session_id='existing', run_id='run', workspace=str(self.workspace), policy_version='test-v1')
        with patch.object(self.store, 'state_max_bytes', 1):
            self.store.append_event('existing', 'custom', payload={'status': 'unknown'})
            with self.assertRaises(PersistenceError):
                self.store.check_new_work()
        self.assertEqual(self.store.read_events('existing')['events'][-1]['status'], 'unknown')

    def test_every_write_rechecks_recovery_reserve(self):
        self.store.create_session(session_id='existing', run_id='run', workspace=str(self.workspace), policy_version='test-v1')
        before = self.store.read_events('existing')
        with patch('app.agent.persistence.shutil.disk_usage') as usage:
            usage.return_value.free = 1
            with self.assertRaises(PersistenceError):
                self.store.append_event('existing', 'custom', payload={'status': 'unknown'})
        self.assertEqual(self.store.read_events('existing'), before)

    def test_temporary_usage_counts_other_stores_and_preserves_unknown_files(self):
        from app.tools.artifacts import ArtifactError, ArtifactStore
        with ArtifactStore(self.workspace, 'one') as first, ArtifactStore(self.workspace, 'two') as second:
            first.put({'result': 'synthetic'})
            with patch('app.core.storage_budget.MAX_TEMPORARY_BYTES', 1):
                with self.assertRaises(ArtifactError):
                    second.put({'result': 'more'})
            self.assertEqual(len(first._records), 1)
            self.assertEqual(len(second._records), 0)

    def test_explicit_rated_capacity_validated_before_open(self):
        for value in (True, 0, -1, '4096'):
            with self.assertRaises((ValueError, PersistenceError)):
                SQLiteStore(self.root / 'invalid', workspace=self.workspace, state_max_bytes=value)
        self.assertFalse((self.root / 'invalid').exists())

    def test_archive_over_twenty_mib_is_refused(self):
        from app.execution.snapshot import CapturedWorkspace, SnapshotError
        captured = CapturedWorkspace(self.workspace, (('large', b'x' * (20 * 1024**2), 0o600),), ('.',), {})
        with self.assertRaises(SnapshotError) as failure:
            captured.as_tar()
        self.assertEqual(failure.exception.code, 'archive_budget_exhausted')


if __name__ == '__main__':
    unittest.main()
