from contextlib import contextmanager, nullcontext
from contextlib import closing
import ntpath
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from threading import RLock
from uuid import uuid4

from app.core.errors import PersistenceError as PersistenceError, PersistenceConflict as PersistenceConflict
from app.core.workspace_lock import workspace_write_scope
from app.core.storage_budget import RECOVERY_RESERVE_BYTES
from app.policy.paths import PathPolicyError, _check_existing_components, _reject_bad_component_names, _reject_device_or_unc, resolve_workspace_root


from app.agent.records import (
    RecordStore as _RecordStore,
    SCHEMA_VERSION as SCHEMA_VERSION,
    CHECKPOINT_SCHEMA_VERSION as CHECKPOINT_SCHEMA_VERSION,
    _IDENTIFIER as _IDENTIFIER,
    _POLICY_VERSION as _POLICY_VERSION,
    _SHA256 as _SHA256,
    _GIT_HEAD as _GIT_HEAD,
    _ACTIONS as _ACTIONS,
    _TOOLS as _TOOLS,
    _OPERATION_STATUSES as _OPERATION_STATUSES,
    _TERMINAL_OPERATIONS as _TERMINAL_OPERATIONS,
    _STATUSES as _STATUSES,
    _EVENT_TYPES as _EVENT_TYPES,
    _BUDGET_KEYS as _BUDGET_KEYS,
    _INTEGER_FIELDS as _INTEGER_FIELDS,
    _BOOLEAN_FIELDS as _BOOLEAN_FIELDS,
    _HASH_FIELDS as _HASH_FIELDS,
    _TRANSITIONS as _TRANSITIONS,
    _SCHEMA_V1 as _SCHEMA_V1,
    _SCHEMA as _SCHEMA,
    _INDEXES as _INDEXES,
    _COLUMNS as _COLUMNS,
    _encoded as _encoded,
    _summary as _summary,
    _identifier as _identifier,
    _policy as _policy,
    _hash as _hash,
    _integer as _integer,
    _payload as _payload,
)


def validate_state_directory(state_directory, *, workspace):
    try:
        workspace = resolve_workspace_root(workspace)
        raw = os.fspath(state_directory)
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            raise PersistenceError("Invalid state directory.")
        _reject_device_or_unc(raw)
        _reject_bad_component_names(raw)
        if ":" in ntpath.splitdrive(raw)[1]:
            raise PersistenceError("ADS paths are not allowed for the state directory.")
        candidate = Path(os.path.abspath(os.path.expanduser(raw)))
        _check_existing_components(candidate)
        directory = candidate.resolve()
        if directory.is_relative_to(workspace) or workspace.is_relative_to(directory):
            raise PersistenceError("The state directory must be separate and outside the workspace.")
        return directory
    except PersistenceError:
        raise
    except (OSError, PathPolicyError, ValueError, RuntimeError) as error:
        raise PersistenceError("Invalid state directory.") from error


class SQLiteStore(_RecordStore):
    def __init__(self, state_directory, *, workspace, read_only=False, state_max_bytes=None):
        self._lock = RLock()
        self._connection = None
        self._transaction_depth = 0
        self.read_only = bool(read_only)
        if state_max_bytes is None:
            raw_budget = os.environ.get('CODEATLAS_STATE_MAX_BYTES', str(256 * 1024 * 1024))
            if not re.fullmatch(r'[0-9]{1,12}', raw_budget):
                raise PersistenceError('Invalid state capacity configuration.')
            state_max_bytes = int(raw_budget)
        if type(state_max_bytes) is not int or not 1 <= state_max_bytes <= 64 * 1024**3:
            raise PersistenceError('Invalid state capacity configuration.')
        self.state_max_bytes = state_max_bytes
        try:
            self.workspace = resolve_workspace_root(workspace)
            self.state_directory = validate_state_directory(state_directory, workspace=self.workspace)
            with nullcontext() if self.read_only else workspace_write_scope(self.workspace):
                self._open()
        except PersistenceError:
            self.close()
            raise
        except (OSError, sqlite3.Error, PathPolicyError, ValueError, RuntimeError) as error:
            self.close()
            raise PersistenceError("Cannot safely open the state database.") from error

    def _open(self):
        if self.read_only:
            self.db_path = self.state_directory / "state.sqlite3"
            self._validate_paths()
            self._database_identity = self._identity(self.db_path)
            self._connection = sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=10, isolation_level=None, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            if self._database.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise PersistenceError("Unsupported state database version.")
            self._validate_schema()
            return
        self.state_directory.mkdir(parents=True, exist_ok=True)
        _check_existing_components(self.state_directory)
        if not self.state_directory.is_dir():
            raise PersistenceError("The state directory is not a regular directory.")
        self.db_path = self.state_directory / "state.sqlite3"
        self._validate_paths()
        existed = self.db_path.exists()
        if not existed:
            descriptor = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
        self._validate_paths()
        self._database_identity = self._identity(self.db_path)
        self._connection = sqlite3.connect(self.db_path, timeout=10, isolation_level=None, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        version = self._database.execute("PRAGMA user_version").fetchone()[0]
        tables = self._database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        if version not in (1, SCHEMA_VERSION) and (existed or version != 0 or tables):
            raise PersistenceError("Unsupported state database version.")
        if self._database.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise PersistenceError("The state database is corrupted.")
        if existed:
            self._validate_schema(version=version)
        self._database.execute("PRAGMA foreign_keys=ON")
        self._database.execute("PRAGMA synchronous=FULL")
        self._database.execute("PRAGMA journal_mode=DELETE")
        self._database.execute("PRAGMA trusted_schema=OFF")
        if existed and version == 1:
            self._migrate_v1()
        if not existed:
            with self._transaction():
                for statement in (*_SCHEMA, *_INDEXES):
                    self._database.execute(statement)
                self._database.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self._validate_schema()
        if self._database.execute("PRAGMA foreign_key_check").fetchall():
            raise PersistenceError("State database relationships are corrupted.")

    def _execute(self, query, parameters=()):
        return self._database.execute(query, parameters)

    @property
    def _database(self) -> sqlite3.Connection:
        connection = self._connection
        if connection is None:
            raise PersistenceError("The state database is closed.")
        return connection

    @staticmethod
    def _identity(path):
        metadata = path.lstat()
        return metadata.st_dev, metadata.st_ino

    def _validate_paths(self):
        try:
            _check_existing_components(self.state_directory)
            for suffix in ("", "-journal", "-wal", "-shm"):
                candidate = self.db_path.with_name(self.db_path.name + suffix)
                _check_existing_components(candidate)
                if candidate.exists():
                    metadata = candidate.lstat()
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        raise PersistenceError("The database and auxiliary files must be standalone regular files.")
            if hasattr(self, "_database_identity") and self._identity(self.db_path) != self._database_identity:
                raise PersistenceError("State database file identity changed.")
        except (OSError, PathPolicyError) as error:
            raise PersistenceError("Unsafe state database path.") from error

    def _validate_schema(self, *, version=SCHEMA_VERSION):
        schema = _SCHEMA_V1 if version == 1 else _SCHEMA
        expected_tables = {statement.split()[2] for statement in schema}
        tables = {row[0] for row in self._database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if tables != expected_tables:
            raise PersistenceError("Unsupported state database schema.")
        for table, expected in _COLUMNS.items():
            if table not in expected_tables:
                continue
            columns = {row[1] for row in self._database.execute(f"PRAGMA table_info({table})")}
            if columns != expected:
                raise PersistenceError("Unsupported state database fields.")
        actual = {row[0]: row[1] for row in self._database.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        for statement in schema:
            name = statement.split()[2]
            if " ".join(actual[name].split()) != " ".join(statement.split()):
                raise PersistenceError("Unsupported state database constraints.")
        if self._database.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            raise PersistenceError("Additional triggers are not allowed in the state database.")
        if version == SCHEMA_VERSION:
            indexes = {row[0]: row[1] for row in self._database.execute("SELECT name,sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")}
            for statement in _INDEXES:
                actual_index = indexes.get(statement.split()[2], '')
                if ' '.join(actual_index.replace('IF NOT EXISTS ', '').split()) != ' '.join(statement.split()):
                    raise PersistenceError('Unsupported state database pagination index.')

    def _migrate_v1(self):
        # Keep the old database intact for downgrade; old binaries reject schema 2.
        self.check_new_work()
        size = self.db_path.stat().st_size
        if self._state_bytes() + size >= self.state_max_bytes or shutil.disk_usage(self.state_directory).free < 1024**3 + 32 * 1024**2 + size:
            raise PersistenceError('Insufficient space for a complete backup before migration; the original database was not modified.')
        backup = self.state_directory / f"schema1-backup-{uuid4().hex}.sqlite3"
        descriptor = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with closing(sqlite3.connect(backup)) as target:
            self._database.backup(target)
            if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise PersistenceError("Backup verification failed before migration.")
        with self._transaction():
            for statement in _SCHEMA[len(_SCHEMA_V1):]:
                self._database.execute(statement)
            for statement in _INDEXES:
                self._database.execute(statement.replace("CREATE INDEX", "CREATE INDEX IF NOT EXISTS"))
            seen = set()
            rows = self._database.execute("SELECT events.*,sessions.workspace FROM events JOIN sessions USING(session_id) ORDER BY events.session_id,sequence")
            for row in rows:
                event = self._decode(row)
                self._update_task_metadata(event, backfill=True)
                if event.get("web_request_id_sha256"):
                    # Legacy first Web turns may be CLI continuations: protect both retry scopes.
                    scopes = ['create', f"continue:{event['session_id']}"] if event['session_id'] not in seen else [f"continue:{event['session_id']}"]
                    for scope in scopes:
                        try:
                            self._database.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (row['workspace'], scope, event['web_request_id_sha256'], event['web_request_sha256'], event['session_id']))
                        except sqlite3.IntegrityError as error:
                            raise PersistenceError('Legacy request IDs are ambiguous; migration was rolled back. Retain the backup and manually reconcile duplicate requests.') from error
                    seen.add(event['session_id'])
            self._database.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self._validate_schema()

    @contextmanager
    def _transaction(self, *, write=True):
        with (nullcontext() if self.read_only else workspace_write_scope(self.workspace)), self._lock:
            if self._connection is None:
                raise PersistenceError("The state database is closed.")
            nested = self._transaction_depth > 0
            savepoint = f"nested{self._transaction_depth}"
            try:
                self._validate_paths()
                if not self.read_only and write and not nested:
                    if self._state_bytes() >= self.state_max_bytes + RECOVERY_RESERVE_BYTES or not self._disk_available(RECOVERY_RESERVE_BYTES):
                        raise PersistenceError('Insufficient persistence recovery budget; existing evidence is retained.')
                self._database.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN" if self.read_only or not write else "BEGIN IMMEDIATE")
                self._transaction_depth += 1
                try:
                    yield
                finally:
                    self._transaction_depth -= 1
                self._validate_paths()
                if write and not self.read_only and not nested:
                    pending = max(0, self._database.execute('PRAGMA page_count').fetchone()[0] * self._database.execute('PRAGMA page_size').fetchone()[0] - self.db_path.stat().st_size)
                    if self._state_bytes() + pending > self.state_max_bytes + RECOVERY_RESERVE_BYTES or not self._disk_available(RECOVERY_RESERVE_BYTES + pending):
                        raise PersistenceError('The persistent write exceeds the recovery budget; the transaction was not committed.')
                self._database.execute(f"RELEASE {savepoint}" if nested else "COMMIT")
            except BaseException as error:
                try:
                    if self._connection.in_transaction:
                        self._database.execute(f"ROLLBACK TO {savepoint}" if nested else "ROLLBACK")
                        if nested:
                            self._database.execute(f"RELEASE {savepoint}")
                except sqlite3.Error as rollback_error:
                    self.close()
                    raise PersistenceError("Audit transaction rollback failed; the database connection is closed.") from rollback_error
                if isinstance(error, PersistenceError):
                    raise
                if isinstance(error, (sqlite3.Error, OSError, ValueError, TypeError)):
                    raise PersistenceError("Audit transaction failed; state was not committed.") from error
                raise

    def atomic(self):
        """Group conversation, request registration and initial event in one commit."""
        return self._transaction()

    def _state_bytes(self):
        from app.core.workspace_lock import workspace_control_directory

        total = 0
        for directory in (self.state_directory, workspace_control_directory(self.workspace)):
            for path in directory.rglob('*'):
                _check_existing_components(path)
                if path.is_file():
                    total += path.stat().st_size
        return total

    def check_new_work(self):
        self._validate_paths()
        total = self._state_bytes()
        if total >= self.state_max_bytes or not self._disk_available(1024**3 + RECOVERY_RESERVE_BYTES):
            raise PersistenceError('Insufficient state or disk budget; new tasks are denied. Existing audit and unknown-operation evidence is retained.')

    def _disk_available(self, minimum):
        from app.core.workspace_lock import workspace_control_directory
        return all(shutil.disk_usage(directory).free >= minimum for directory in (self.state_directory, workspace_control_directory(self.workspace)))

    def close(self):
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

