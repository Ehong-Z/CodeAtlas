import hashlib
from contextlib import closing
import sqlite3
from pathlib import Path
import tempfile
import unittest

from app.agent.persistence import PersistenceError, SQLiteStore


class PersistencePagingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        self.store = SQLiteStore(self.root / 'state', workspace=self.workspace)
        self.addCleanup(self.store.close)

    def create(self, name):
        self.store.create_session(session_id=name, run_id=name, workspace=str(self.workspace), policy_version='test-v1', task='synthetic')

    def test_cursor_pages_use_sql_limit_and_keep_stable_ties(self):
        for index in range(202):
            self.create(f's{index:04}')
        with self.store._transaction():
            self.store._database.execute('UPDATE sessions SET updated_at=1')
        for limit in (1, 50, 200):
            cursor, ids = None, []
            while True:
                page = self.store.list_sessions_page(limit=limit, before=cursor)
                self.assertLessEqual(len(page['items']), limit)
                ids.extend(item['session_id'] for item in page['items'])
                cursor = page['next_cursor']
                if cursor is None:
                    break
            self.assertEqual(ids, [f's{i:04}' for i in range(202)])
        first = self.store.list_sessions_page(limit=50)
        self.create('new')
        second = self.store.list_sessions_page(limit=200, before=first['next_cursor'])
        self.assertEqual(len(second['items']), 152)
        statements = []
        self.store._database.set_trace_callback(statements.append)
        self.store.list_sessions_page(limit=1)
        self.store._database.set_trace_callback(None)
        self.assertTrue(any('LIMIT 2' in sql and 'OFFSET' not in sql for sql in statements))

    def test_invalid_and_expired_cursor_are_rejected(self):
        self.create('one')
        for cursor in ('bad', '[]', '[true,"one"]', '[1,"missing"]', '[NaN,"one"]'):
            with self.subTest(cursor=cursor), self.assertRaises(PersistenceError):
                self.store.list_sessions_page(before=cursor)
        for limit in (0, 201, True, '50'):
            with self.assertRaises(PersistenceError):
                self.store.list_sessions_page(limit=limit)

    def test_event_pages_replay_sequence_without_loading_history(self):
        self.create('one')
        for _ in range(210):
            self.store.append_event('one', 'custom', payload={'status': 'ok'})
        for limit in (1, 50, 200):
            cursor, sequences = -1, []
            while True:
                page = self.store.read_events_page('one', after=cursor, limit=limit)
                sequences.extend(item['sequence'] for item in page['items'])
                if page['next_cursor'] is None:
                    break
                cursor = page['next_cursor']
            self.assertEqual(sequences, list(range(211)))
        for after in (-2, True, 2**63, '0'):
            with self.assertRaises(PersistenceError):
                self.store.read_events_page('one', after=after)

    def test_request_record_and_task_creation_rollback_together(self):
        digest = hashlib.sha256(b'one').hexdigest()
        self.assertTrue(callable(getattr(self.store, 'atomic', None)), 'task transaction API missing')
        with self.assertRaisesRegex(RuntimeError, 'injected'):
            with self.store.atomic():
                self.create('one')
                self.store.register_request(digest, digest, 'create', 'one')
                raise RuntimeError('injected')
        self.assertEqual(self.store.list_sessions(), [])
        self.assertIsNone(self.store.find_request(digest, 'create'))
        self.create('one')
        self.store.register_request(digest, digest, 'create', 'one')
        self.assertEqual(self.store.find_request(digest, 'create')['session_id'], 'one')
        with self.assertRaises(PersistenceError):
            self.store.register_request(digest, digest, 'create', 'one')
        self.store.close()
        with SQLiteStore(self.root / 'state', workspace=self.workspace) as reopened:
            self.assertEqual(reopened.find_request(digest, 'create')['payload_sha256'], digest)

    def test_schema_one_migration_keeps_records_and_requires_backup(self):
        self.create('one')
        self.store.close()
        database = self.root / 'state' / 'state.sqlite3'
        with closing(sqlite3.connect(database)) as connection, connection:
            for table in ('requests', 'task_metadata'):
                connection.execute(f'DROP TABLE IF EXISTS {table}')
            connection.execute('PRAGMA user_version=1')
        with SQLiteStore(self.root / 'state', workspace=self.workspace) as migrated:
            self.assertEqual(migrated._database.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(migrated.list_sessions()[0]['session_id'], 'one')
        backups = list((self.root / 'state').glob('schema1-backup-*.sqlite3'))
        self.assertEqual(len(backups), 1)
        with closing(sqlite3.connect(backups[0])) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 1)

    def test_missing_pagination_index_is_rejected(self):
        self.store.close()
        with closing(sqlite3.connect(self.root / 'state' / 'state.sqlite3')) as connection, connection:
            connection.execute('DROP INDEX sessions_page')
        with self.assertRaises(PersistenceError):
            SQLiteStore(self.root / 'state', workspace=self.workspace)

    def test_migration_refuses_backup_that_would_exhaust_state_budget(self):
        self.create('one')
        self.store.close()
        database = self.root / 'state' / 'state.sqlite3'
        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute('DROP TABLE requests')
            connection.execute('DROP TABLE task_metadata')
            connection.execute('PRAGMA user_version=1')
        with self.assertRaises(PersistenceError):
            SQLiteStore(self.root / 'state', workspace=self.workspace, state_max_bytes=1)
        self.assertEqual(list((self.root / 'state').glob('schema1-backup-*')), [])


if __name__ == '__main__':
    unittest.main()
