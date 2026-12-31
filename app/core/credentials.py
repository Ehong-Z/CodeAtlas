"""Current-user OS credentials; no file or environment fallback."""

import ctypes
from ctypes import wintypes
import hashlib
from importlib import import_module
import sys

from app.core.model_settings import validate_endpoint


class CredentialError(OSError):
    def __init__(self):
        super().__init__("The system credential store is unavailable; the key is valid for this session only.")


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def credential_target(endpoint, protocol):
    identity = protocol + "\n" + validate_endpoint(endpoint, protocol)
    return "CodeAtlas:model:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _api():
    if sys.platform != "win32":
        raise CredentialError()
    try:
        library = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        pointer = ctypes.POINTER(_Credential)
        library.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer)]
        library.CredWriteW.argtypes = [pointer, wintypes.DWORD]
        library.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        for name in ("CredReadW", "CredWriteW", "CredDeleteW"):
            getattr(library, name).restype = wintypes.BOOL
        library.CredFree.argtypes = [ctypes.c_void_p]
        library.CredFree.restype = None
        return library
    except (OSError, AttributeError):
        raise CredentialError() from None


def _read(target):
    if sys.platform != "win32":
        return _keyring_operation("read", target)
    library = _api()
    pointer = ctypes.POINTER(_Credential)()
    if not library.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        if sys.platform == "win32" and ctypes.get_last_error() == 1168:
            return None
        raise CredentialError()
    try:
        value = pointer.contents
        if not 0 < value.CredentialBlobSize <= 2560:
            raise CredentialError()
        try:
            key = ctypes.string_at(value.CredentialBlob, value.CredentialBlobSize).decode("ascii")
            if any(ord(character) < 33 or ord(character) > 126 for character in key):
                raise CredentialError()
            return key
        except UnicodeError:
            raise CredentialError() from None
    finally:
        if pointer.contents.CredentialBlob and pointer.contents.CredentialBlobSize <= 2560:
            ctypes.memset(pointer.contents.CredentialBlob, 0, pointer.contents.CredentialBlobSize)
        library.CredFree(pointer)


def _write(target, key):
    if sys.platform != "win32":
        _keyring_operation("write", target, key)
        return
    library = _api()
    blob = ctypes.create_string_buffer(key.encode("ascii"))
    value = _Credential(Type=1, TargetName=target, CredentialBlobSize=len(key),
        CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte)), Persist=2, UserName="CodeAtlas")
    try:
        if not library.CredWriteW(ctypes.byref(value), 0):
            raise CredentialError()
    finally:
        ctypes.memset(blob, 0, ctypes.sizeof(blob))


def _delete(target):
    if sys.platform != "win32":
        _keyring_operation("delete", target)
        return
    library = _api()
    if not library.CredDeleteW(target, 1, 0) and (sys.platform != "win32" or ctypes.get_last_error() != 1168):
        raise CredentialError()


def _keyring_operation(action, target, key=None):
    module = {"darwin": "keyring.backends.macOS", "linux": "keyring.backends.SecretService"}.get(sys.platform)
    if module is None:
        raise CredentialError()
    try:
        backend = import_module(module).Keyring()
        if action == "write":
            backend.set_password(target, "CodeAtlas", key)
        elif action == "delete":
            if backend.get_password(target, "CodeAtlas") is not None:
                backend.delete_password(target, "CodeAtlas")
        else:
            return backend.get_password(target, "CodeAtlas")
    except Exception:
        raise CredentialError() from None
    return None


def load_api_key(endpoint, protocol):
    key = _read(credential_target(endpoint, protocol))
    if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 2560 or any(ord(character) < 33 or ord(character) > 126 for character in key)):
        raise CredentialError()
    return key


def save_api_key(endpoint, protocol, key):
    if not isinstance(key, str) or not 1 <= len(key) <= 2560 or any(ord(character) < 33 or ord(character) > 126 for character in key):
        raise CredentialError()
    _write(credential_target(endpoint, protocol), key)


def delete_api_key(endpoint, protocol):
    _delete(credential_target(endpoint, protocol))
