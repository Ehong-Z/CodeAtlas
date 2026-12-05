"""Stopped-writer backup and verified restore to a NEW state directory only."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from contextlib import closing

from app.core.workspace_lock import WorkspaceWriteLease, workspace_control_directory, workspace_identity
from app.agent.persistence import validate_state_directory
from app.core.workspace_recovery import WorkspaceRecoveryError, WorkspaceRecoveryRegistry
from app.policy.paths import _check_existing_components


def _files(directory, *, exclude=()):
    result = {}
    _check_existing_components(directory)
    for path in sorted(directory.rglob('*')):
        _check_existing_components(path)
        if path.is_file() and path.relative_to(directory).as_posix() not in exclude:
            if path.stat().st_nlink != 1:
                raise ValueError('backup_hardlink_refused')
            with path.open('rb') as stream:
                result[path.relative_to(directory).as_posix()] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return result


def _destination(path, sources):
    _check_existing_components(path)
    path = Path(path).resolve()
    if path.exists():
        raise FileExistsError(path)
    if any(path.is_relative_to(source) or source.is_relative_to(path) for source in sources):
        raise ValueError('backup_directories_overlap')
    return path


def backup_state(workspace, state, destination):
    state = validate_state_directory(state, workspace=workspace)
    authority = workspace_control_directory(workspace)
    destination = _destination(destination, [state, authority, Path(workspace).resolve()])
    with WorkspaceWriteLease(workspace):
        if not state.is_dir() or not (state / 'state.sqlite3').is_file():
            raise ValueError('backup_source_missing')
        # Read-only inspection must not migrate the source or create missing state.
        with closing(sqlite3.connect((state / 'state.sqlite3').as_uri() + '?mode=ro', uri=True)) as database:
            if database.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('backup_database_corrupt')
            if database.execute('PRAGMA user_version').fetchone()[0] not in (1, 2):
                raise ValueError('backup_database_version')
            if any(row[0] != str(Path(workspace).resolve()) for row in database.execute('SELECT DISTINCT workspace FROM sessions')):
                raise ValueError('backup_workspace_mismatch')
        before = _files(state)
        authority_before = _files(authority, exclude=('write.lock',))
        destination.mkdir(mode=0o700)
        shutil.copytree(state, destination / 'state')
        shutil.copytree(authority, destination / 'authority', ignore=shutil.ignore_patterns('write.lock'))
        with (authority / 'write.lock').open('rb') as stream:
            stream.seek(1)
            marker = stream.read(2).hex()
        (destination / 'authority-marker.json').write_text(json.dumps({'marker_hex': marker}), encoding='utf-8')
        if _files(state) != before or _files(authority, exclude=('write.lock',)) != authority_before:
            raise ValueError('backup_source_changed')
        if _files(destination / 'state') != before or _files(destination / 'authority') != authority_before:
            raise ValueError('backup_copy_mismatch')
        manifest = {'version': 1, 'workspace': workspace_identity(workspace), 'source': str(state), 'files': _files(destination)}
        (destination / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        verify_backup(destination)
        return manifest


def verify_backup(backup):
    _check_existing_components(Path(backup))
    backup = Path(backup).resolve()
    _check_existing_components(backup / 'manifest.json')
    manifest = json.loads((backup / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('version') != 1 or not isinstance(manifest.get('files'), dict) or not manifest['files']:
        raise ValueError('backup_manifest_invalid')
    if _files(backup, exclude=('manifest.json',)) != manifest['files']:
        raise ValueError('backup_hash_mismatch')
    return manifest


def restore_state(workspace, backup, destination):
    manifest = verify_backup(backup)
    backup = Path(backup).resolve()
    if manifest['workspace'] != workspace_identity(workspace):
        raise ValueError('backup_workspace_mismatch')
    destination = validate_state_directory(destination, workspace=workspace)
    authority = workspace_control_directory(workspace)
    destination = _destination(destination, [backup, authority, Path(manifest['source']).resolve()])
    with WorkspaceWriteLease(workspace):
        marker = json.loads((backup / 'authority-marker.json').read_text(encoding='utf-8'))['marker_hex']
        if marker == b'C'.hex():
            with (authority / 'write.lock').open('rb') as stream:
                stream.seek(1)
                if stream.read(2) != b'C':
                    raise WorkspaceRecoveryError('已初始化的工作区权威登记丢失；恢复拒绝，需人工核对。')
            WorkspaceRecoveryRegistry(workspace).pending()
        shutil.copytree(backup / 'state', destination)
        expected = {key[len('state/'):]: value for key, value in manifest['files'].items() if key.startswith('state/')}
        if _files(destination) != expected:
            raise ValueError('restore_hash_mismatch')
        # The newest account-wide recovery registry remains authoritative.
        # Never roll it back: doing so could revive an unknown operation.
    return {'state_directory': str(destination), 'files': len(expected), 'authority_restored': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('backup', 'verify', 'restore'))
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--state')
    parser.add_argument('--backup', required=True)
    args = parser.parse_args()
    if args.command == 'verify':
        result = verify_backup(args.backup)
    elif args.command == 'backup':
        result = backup_state(args.workspace, args.state, args.backup)
    else:
        result = restore_state(args.workspace, args.backup, args.state)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
