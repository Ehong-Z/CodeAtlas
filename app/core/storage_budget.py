"""Account-wide temporary admission: preserve unverified leftovers and count them."""

from contextlib import contextmanager
from pathlib import Path
import shutil
import tempfile

from app.core.workspace_lock import workspace_write_scope
from app.policy.paths import _check_existing_components


MAX_TEMPORARY_BYTES = 128 * 1024**2
RECOVERY_RESERVE_BYTES = 32 * 1024**2


@contextmanager
def temporary_write(size=0):
    root = Path(tempfile.gettempdir()).resolve()
    # All controllers using this account and temp root share the existing OS lock.
    with workspace_write_scope(root) as lease, lease._mutex:
        total = 0
        for directory in root.iterdir():
            if not directory.name.startswith(('codeatlas-artifacts-', 'codeatlas-docker-config-')):
                continue
            _check_existing_components(directory)
            for path in directory.rglob('*'):
                _check_existing_components(path)
                if path.is_file():
                    total += path.stat().st_size
        if total + size > MAX_TEMPORARY_BYTES or shutil.disk_usage(root).free < 1024**3 + RECOVERY_RESERVE_BYTES:
            raise OSError('application_temporary_budget_exhausted')
        yield
