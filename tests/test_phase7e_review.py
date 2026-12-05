from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from app.core.workspace_lock import WorkspaceBusyError, workspace_control_directory
from app.core.workspace_recovery import WorkspaceRecoveryRegistry
from app.agent.persistence import PersistenceError, SQLiteStore
from app.tools.artifacts import ArtifactError, ArtifactStore
from scripts.state_backup import backup_state, restore_state


class Phase7EReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.state = self.root / 'state'

    def test_migration_all_workspaces_preserves_rows_and_legacy_retry_scopes(self):
        other = self.root / 'other'
        other.mkdir()
        for index, workspace in enumerate((self.workspace, other)):
            with SQLiteStore(self.state, workspace=workspace) as store:
                name = f's{index}'
                store.create_session(session_id=name, run_id=name, workspace=workspace, policy_version='test-v1')
                store.append_event(name, 'custom', payload={'web_status': 'running', 'web_event_type': 'task_started', 'web_request_id_sha256': str(index) * 64, 'web_request_sha256': 'a' * 64})
        with closing(sqlite3.connect(self.state / 'state.sqlite3')) as database, database:
            database.execute('DROP TABLE requests')
            database.execute('DROP TABLE task_metadata')
            database.execute('PRAGMA user_version=1')
            before = database.execute('SELECT * FROM sessions ORDER BY session_id').fetchall()
        with SQLiteStore(self.state, workspace=self.workspace):
            pass
        for index, workspace in enumerate((self.workspace, other)):
            with SQLiteStore(self.state, workspace=workspace) as store:
                for scope in ('create', f'continue:s{index}'):
                    self.assertIsNotNone(store.find_request(str(index) * 64, scope))
                self.assertEqual([tuple(row) for row in store._database.execute('SELECT * FROM sessions ORDER BY session_id')], before)

    def test_restore_refuses_missing_authority_and_original_state_descendant(self):
        with SQLiteStore(self.state, workspace=self.workspace):
            pass
        registry = WorkspaceRecoveryRegistry(self.workspace)
        registry.record_intent('pending', state_dir=None, session_id='run', backend_identity={'action': 'apply_patch'})
        backup_state(self.workspace, self.state, self.root / 'backup')
        with self.assertRaises(ValueError):
            restore_state(self.workspace, self.root / 'backup', self.state / 'nested')
        authority = workspace_control_directory(self.workspace)
        moved = authority.with_name(authority.name + '-review')
        authority.rename(moved)
        self.addCleanup(lambda: shutil.rmtree(moved, ignore_errors=True))
        with self.assertRaises(PersistenceError):
            restore_state(self.workspace, self.root / 'backup', self.root / 'restored')
        self.assertFalse((self.root / 'restored').exists())

    def test_backup_verifies_copy_against_source(self):
        with SQLiteStore(self.state, workspace=self.workspace):
            pass
        (self.state / 'evidence').write_bytes(b'original')
        original = shutil.copytree

        def damaged(source, destination, **kwargs):
            result = original(source, destination, **kwargs)
            if Path(source) == self.state:
                (Path(destination) / 'evidence').write_bytes(b'bad')
            return result

        with patch('scripts.state_backup.shutil.copytree', side_effect=damaged), self.assertRaises(ValueError):
            backup_state(self.workspace, self.state, self.root / 'backup')

    def test_temporary_admission_serializes_threads_and_contention_creates_no_file(self):
        from app.core.storage_budget import temporary_write
        active = 0
        maximum = 0
        barrier = threading.Barrier(2)

        def writer():
            nonlocal active, maximum
            barrier.wait()
            with temporary_write():
                active += 1
                maximum = max(maximum, active)
                time.sleep(.05)
                active -= 1

        threads = [threading.Thread(target=writer) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(maximum, 1)
        with ArtifactStore(self.workspace, 'review') as store:
            with patch('app.tools.artifacts.temporary_write', side_effect=WorkspaceBusyError('busy')):
                with self.assertRaises((WorkspaceBusyError, ArtifactError)):
                    store.put({'value': 'test'})
            self.assertEqual(list(store._directory.iterdir()), [])

    def test_cached_sqlite_growth_cannot_commit_beyond_hard_limit(self):
        with SQLiteStore(self.state, workspace=self.workspace) as store:
            store.create_session(session_id='one', run_id='one', workspace=self.workspace, policy_version='test-v1')
            with patch.object(store, 'state_max_bytes', 1), patch('app.agent.persistence.RECOVERY_RESERVE_BYTES', store._state_bytes() + 8192, create=True):
                with self.assertRaises(PersistenceError):
                    with store.atomic():
                        store._database.execute('UPDATE sessions SET data=?', ('x' * 100000,))
            self.assertNotEqual(store._database.execute('SELECT data FROM sessions').fetchone()[0], 'x' * 100000)

    def test_backend_probe_refused_at_authority_budget(self):
        registry = WorkspaceRecoveryRegistry(self.workspace)
        registry.ensure_clear()
        with patch.dict('os.environ', {'CODEATLAS_STATE_MAX_BYTES': '1'}), self.assertRaises(PersistenceError):
            registry.check_backend(unittest.mock.Mock(identity=lambda: {'name': 'fixture'}, check=lambda: {'status': 'unavailable'}))

    def test_no_store_execution_refuses_full_authority_without_consuming_approval(self):
        from app.execution.gate import ExecutionGate
        from app.policy.authorization import AuthorizationContext
        from tests.test_execution_gate import RecordingBackend
        (self.workspace / 'tests').mkdir()
        (self.workspace / 'tests' / 'test_fixture.py').write_text('synthetic', encoding='utf-8')
        backend = RecordingBackend()
        gate = ExecutionGate(AuthorizationContext('user', 'run', str(self.workspace)), backend)
        self.addCleanup(gate.close)
        operation = gate.propose_tests({'paths': ['tests']})['operation_id']
        gate.preview(operation, emit=lambda value: None)
        gate.confirm(operation)
        with patch.dict('os.environ', {'CODEATLAS_STATE_MAX_BYTES': '1'}), self.assertRaises(PersistenceError):
            gate.execute(operation)
        self.assertEqual(backend.calls, [])
        self.assertEqual(gate.approvals.inspect(operation)['status'], 'approved')


if __name__ == '__main__':
    unittest.main()
