import ntpath
import os
from pathlib import Path


REPARSE_POINT = 0x400
_DEVICE_PREFIXES = ("\\\\?\\", "\\\\.\\", "//?/", "//./")
_WINDOWS_DEVICE_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}


class PathPolicyError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _is_reparse_point(path):
    try:
        if path.is_symlink():
            return True
        checker = getattr(path, "is_junction", None)
        if callable(checker) and checker():
            return True
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError as error:
        raise PathPolicyError("path_unavailable", "Path inaccessible.") from error
    return bool(attributes & REPARSE_POINT)


def _raw_text(value):
    try:
        raw = os.fspath(value)
    except TypeError as error:
        raise PathPolicyError("invalid_path", "Paths must be strings or PathLike objects.") from error
    if not isinstance(raw, str) or "\x00" in raw:
        raise PathPolicyError("invalid_path", "Invalid path.")
    return raw


def _reject_device_or_unc(raw):
    if raw.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./", "\\\\", "//")):
        raise PathPolicyError("invalid_path", "Device and UNC paths are denied by default.")


def _reject_bad_component_names(raw):
    for component in raw.replace("\\", "/").split("/"):
        if component in ("", "."):
            continue
        if component.endswith((".", " ")):
            raise PathPolicyError("invalid_path", "Path components must not end in a dot or space.")
        stem = component.split(".", 1)[0].casefold()
        if stem in _WINDOWS_DEVICE_NAMES:
            raise PathPolicyError("invalid_path", "Windows device names are denied by default.")


def _is_reparse_or_missing(path):
    try:
        exists = path.exists() or path.is_symlink()
    except OSError as error:
        raise PathPolicyError("path_unavailable", "Path inaccessible.") from error
    if not exists:
        return False
    return _is_reparse_point(path)


def _check_existing_components(path):
    parts = Path(path).parts
    if not parts:
        return
    current = Path(parts[0])
    if _is_reparse_or_missing(current):
        raise PathPolicyError("reparse_point", "Workspace paths must not contain symbolic links or reparse points.")
    for part in parts[1:]:
        current /= part
        if _is_reparse_or_missing(current):
            raise PathPolicyError("reparse_point", "Workspace paths must not contain symbolic links or reparse points.")


def is_sensitive_path(path):
    raw = _raw_text(path)
    parts = [part.casefold() for part in raw.replace("\\", "/").split("/") if part not in ("", ".")]
    sensitive_directories = {".git", ".ssh", ".aws", ".azure", ".gnupg", ".migration-backups", ".codeatlas", ".coding-agent"}
    sensitive_suffixes = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
    for part in parts:
        if part in sensitive_directories or part == ".env" or part.startswith(".env."):
            return True
        if part.endswith(sensitive_suffixes):
            return True
        if part.startswith(("credentials", "secret", "token", "password", "passwd", "cookie")):
            return True
        if part.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "known_hosts")):
            return True
        if part in {".npmrc", ".pypirc", ".netrc"}:
            return True
    return False


def resolve_workspace_root(value):
    raw = _raw_text(value)
    _reject_device_or_unc(raw)
    _reject_bad_component_names(raw)
    _, tail = ntpath.splitdrive(raw)
    if ":" in tail:
        raise PathPolicyError("invalid_path", "Workspace paths must not contain ADS colons.")
    if raw.startswith(("/", "\\")) and not Path(raw).is_absolute():
        raise PathPolicyError("invalid_path", "Cross-platform root paths are denied by default.")
    try:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        _check_existing_components(path)
        resolved = path.resolve(strict=True)
    except PathPolicyError:
        raise
    except (OSError, RuntimeError) as error:
        raise PathPolicyError("invalid_workspace", "workspace_root must be an existing directory.") from error
    if not resolved.is_dir():
        raise PathPolicyError("invalid_workspace", "workspace_root must be an existing directory.")
    return resolved


def _relative_path(value):
    raw = _raw_text(value)
    _reject_device_or_unc(raw)
    _reject_bad_component_names(raw)
    if ":" in raw:
        raise PathPolicyError("invalid_path", "Target paths must not contain drive or ADS colons.")
    if ntpath.isabs(raw) or raw.startswith("/"):
        raise PathPolicyError("path_outside_workspace", "Target paths must be within the workspace.")
    path = Path(raw)
    if path.is_absolute() or path.drive or path.anchor or any(part == ".." for part in path.parts):
        raise PathPolicyError("path_outside_workspace", "Target paths must be within the workspace.")
    return path


def resolve_workspace_path(workspace_root, value, *, expect=None):
    if expect not in (None, "file", "directory"):
        raise PathPolicyError("invalid_expect", "expect must be file, directory, or None.")
    root = resolve_workspace_root(workspace_root)
    relative = _relative_path(value)
    if is_sensitive_path(relative):
        raise PathPolicyError("sensitive_path", "Access to sensitive paths is denied by default.")
    target = root / relative
    _check_existing_components(target)
    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise PathPolicyError("path_not_found", "The target path does not exist or is inaccessible.") from error
    try:
        resolved.relative_to(root)
    except ValueError as error:
        raise PathPolicyError("path_outside_workspace", "Target paths must be within the workspace.") from error
    if expect == "file" and not resolved.is_file():
        raise PathPolicyError("not_file", "The target path is not a file.")
    if expect == "directory" and not resolved.is_dir():
        raise PathPolicyError("not_directory", "The target path is not a directory.")
    return resolved


def display_workspace_path(workspace_root, path):
    root = resolve_workspace_root(workspace_root)
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / _relative_path(candidate)
    _reject_bad_component_names(str(candidate))
    _check_existing_components(candidate)
    try:
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
    except PathPolicyError:
        raise
    except (OSError, RuntimeError) as error:
        raise PathPolicyError("path_not_found", "The target path does not exist or is inaccessible.") from error
    except ValueError as error:
        raise PathPolicyError("path_outside_workspace", "Target paths must be within the workspace.") from error
    return "." if str(relative) == "." else relative.as_posix()
