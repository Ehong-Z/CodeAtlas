from contextlib import contextmanager
from functools import wraps
import hashlib
import os
from pathlib import Path
import stat
import sys
import threading

from app.policy.paths import _check_existing_components, resolve_workspace_root


class WorkspaceBusyError(RuntimeError):
    code = "workspace_busy"
    status_code = 409


def ownership_root():
    # Use the OS account's directory, never a caller's state-dir or XDG override.
    if sys.platform == "win32":
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, buffer) != 0:
            raise OSError("Cannot determine the fixed state directory for the current user.")
        root = Path(buffer.value)
    else:
        import pwd
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        root = home / "Library" / "Application Support" if sys.platform == "darwin" else home / ".local" / "state"
    return root / "codeatlas" / "workspace-ownership"


def workspace_identity(workspace):
    return os.path.normcase(str(resolve_workspace_root(workspace)))


def workspace_control_directory(workspace):
    root = ownership_root()
    _check_existing_components(root)
    root = root.resolve()
    workspace = Path(workspace_identity(workspace))
    if root.is_relative_to(workspace) or workspace.is_relative_to(root):
        raise ValueError("The workspace must neither contain nor be inside the ownership directory.")
    _check_existing_components(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_existing_components(root)
    if sys.platform != "win32" and (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022):
        raise OSError("The workspace lock root must be managed exclusively by the current user.")
    directory = root / hashlib.sha256(workspace_identity(workspace).encode("utf-8")).hexdigest()
    _check_existing_components(directory)
    directory.mkdir(mode=0o700, exist_ok=True)
    _check_existing_components(directory)
    return directory


_guard = threading.RLock()
_held: dict[str, "WorkspaceWriteLease"] = {}


def _after_fork():
    global _guard
    # fork inherits descriptors even when close-on-exec is set.
    for lease in _held.values():
        if lease._descriptor is not None:
            os.close(lease._descriptor)
            lease._descriptor = None
        lease._released = True
    _held.clear()
    _guard = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class WorkspaceWriteLease:
    def __init__(self, workspace):
        self.workspace = workspace_identity(workspace)
        self._descriptor = None
        self._pid = os.getpid()
        self._references = 0
        self._released = True
        self._mutex = threading.RLock()

    def acquire(self):
        with _guard:
            if not self._released or self.workspace in _held:
                raise WorkspaceBusyError("The workspace is in use by another writer.")
            path = workspace_control_directory(self.workspace) / "write.lock"
            _check_existing_components(path)
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                metadata = os.fstat(descriptor)
                current = path.lstat()
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or (metadata.st_dev, metadata.st_ino) != (current.st_dev, current.st_ino):
                    raise OSError("Invalid workspace lock file identity.")
                os.set_inheritable(descriptor, False)
                if metadata.st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    if sys.platform == "win32":
                        import msvcrt
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as error:
                    raise WorkspaceBusyError("The workspace is in use by another process.") from error
                self._descriptor = descriptor
                self._references = 1
                self._released = False
                self._pid = os.getpid()
                _held[self.workspace] = self
            except BaseException:
                os.close(descriptor)
                raise
        return self

    def _drop(self):
        with _guard:
            if self._pid != os.getpid():
                return
            self._references -= 1
            if self._references == 0:
                # Never unlink: another process may already have opened this inode.
                if self._descriptor is not None:
                    os.close(self._descriptor)
                self._descriptor = None
                _held.pop(self.workspace, None)

    def release(self):
        with _guard:
            if not self._released and self._pid == os.getpid():
                self._released = True
                self._drop()

    def assert_owned(self, workspace):
        with _guard:
            if self._released or self._pid != os.getpid() or _held.get(workspace_identity(workspace)) is not self:
                raise WorkspaceBusyError("Workspace ownership is no longer valid.")

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.release()


@contextmanager
def workspace_write_scope(workspace):
    identity = workspace_identity(workspace)
    with _guard:
        lease = _held.get(identity)
        if lease is None:
            lease = WorkspaceWriteLease(workspace).acquire()
            lease._released = True  # This scope owns the initial reference.
        else:
            if lease._pid != os.getpid():
                raise WorkspaceBusyError("Workspace ownership cannot be inherited from another process.")
            lease._references += 1
    try:
        yield lease
    finally:
        lease._drop()


def workspace_writer(method):
    @wraps(method)
    def owned(self, *args, **kwargs):
        workspace = self.workspace if hasattr(self, "workspace") else self.store.workspace
        with workspace_write_scope(workspace):
            return method(self, *args, **kwargs)
    return owned


def workspace_serialized(method):
    @wraps(method)
    def owned(self, *args, **kwargs):
        workspace = self.workspace if hasattr(self, "workspace") else self.store.workspace
        with workspace_write_scope(workspace) as lease:
            with lease._mutex:
                return method(self, *args, **kwargs)
    return owned
