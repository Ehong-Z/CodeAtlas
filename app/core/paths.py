import hashlib
import os
from pathlib import Path
import sys

from app.policy.paths import resolve_workspace_root


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = PROJECT_ROOT / "data"
ARTIFACT_ROOT = PROJECT_ROOT / ".codeatlas"


def _user_directory(environ, variable, fallback):
    value = environ.get(variable)
    if value is None:
        return fallback
    if not isinstance(value, str) or not value.strip():
        raise ValueError(variable)
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(variable)
    return path


def default_config_path(environ=None, *, platform=None, home=None):
    values = os.environ if environ is None else environ
    selected_platform = sys.platform if platform is None else platform
    user_home = Path.home() if home is None else Path(home)
    if selected_platform == "win32":
        root = _user_directory(values, "APPDATA", user_home / "AppData" / "Roaming")
    else:
        root = _user_directory(values, "XDG_CONFIG_HOME", user_home / ".config")
    return root / "codeatlas" / "config.toml"


def default_state_directory(workspace, environ=None, *, platform=None, home=None):
    values = os.environ if environ is None else environ
    selected_platform = sys.platform if platform is None else platform
    user_home = Path.home() if home is None else Path(home)
    if selected_platform == "win32":
        root = _user_directory(values, "LOCALAPPDATA", user_home / "AppData" / "Local")
    elif selected_platform == "darwin":
        root = user_home / "Library" / "Application Support"
    else:
        root = _user_directory(values, "XDG_STATE_HOME", user_home / ".local" / "state")
    identity = os.path.normcase(str(resolve_workspace_root(workspace)))
    fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return root / "codeatlas" / "workspaces" / fingerprint
