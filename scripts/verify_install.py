"""Install a wheel in a fresh environment and check it outside the source tree."""

import argparse
from email.parser import BytesParser
import json
import os
from pathlib import Path
import subprocess
import tempfile
import venv
import zipfile


INSTALLED_CHECK = """
from importlib import metadata, resources
import json
from pathlib import Path
import sys

import app
from app.core.config import CodeAtlasConfig
from app.core.version import build_info
from app.execution.backend import UnavailableBackend
from app.tui.application import TerminalUI
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

assert Path(app.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert build_info()['kind'] == 'installed'
assert build_info()['version'] == metadata.version('codeatlas')
assets = resources.files('app.tui').joinpath('assets')
assert json.loads(assets.joinpath('compass.json').read_text('utf-8'))
assert assets.joinpath('wordmark.txt').read_text('utf-8').strip()
assert assets.joinpath('THIRD_PARTY_NOTICES.txt').is_file()
with create_pipe_input() as pipe:
    ui = TerminalUI(Path.cwd(), CodeAtlasConfig(), UnavailableBackend(),
                    input=pipe, output=DummyOutput())
    assert ui._welcome(120, 40)
print('Installed imports, version, assets and TUI construction passed.')
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wheel-dir", required=True, type=Path)
    args = parser.parse_args()
    wheels = list(args.wheel_dir.resolve().glob("codeatlas-*.whl"))
    if len(wheels) != 1:
        parser.error("wheel directory must contain exactly one CodeAtlas wheel")
    with zipfile.ZipFile(wheels[0]) as archive:
        names = archive.namelist()
        metadata_paths = [name for name in names if name.endswith(".dist-info/METADATA")]
        assert len(metadata_paths) == 1, "distribution metadata missing"
        metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
        assert metadata["Name"] == "codeatlas"
        assert metadata["License-Expression"] == "Apache-2.0"
        license_root = metadata_paths[0].removesuffix("METADATA") + "licenses/"
        license_files = metadata.get_all("License-File", [])
        assert "LICENSE" in license_files
        assert "app/tui/assets/THIRD_PARTY_NOTICES.txt" in license_files
        for name in license_files:
            assert license_root + name in names, f"license missing: {name}"
        assert all(name.startswith(("app/", "codeatlas-")) for name in names)
        assert not any(part.startswith(".env") or part in {".venv", ".aws", ".ssh", ".codex", "data", "tests"}
                       for name in names for part in Path(name).parts)
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("CODEATLAS_", "CODING_"))
                   and key.upper() not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}}
    environment["PYTHONUTF8"] = "1"
    with tempfile.TemporaryDirectory(prefix="codeatlas-install-") as directory:
        root = Path(directory)
        venv.EnvBuilder(with_pip=True).create(root / "venv")
        scripts = root / "venv" / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        command = scripts / ("codeatlas.exe" if os.name == "nt" else "codeatlas")

        def run(arguments):
            return subprocess.run(arguments, cwd=root, env=environment, check=True,
                                  capture_output=True, text=True, encoding="utf-8", timeout=180)

        run([str(python), "-m", "pip", "install", "--disable-pip-version-check", str(wheels[0])])
        print(run([str(python), "-I", "-c", INSTALLED_CHECK]).stdout.strip())
        version = run([str(command), "--version"]).stdout.strip()
        assert version == "CodeAtlas " + metadata["Version"]
        (root / "config.toml").write_text("", "utf-8")
        common = [str(command), "--config", str(root / "config.toml"),
                  "--execution-mode", "disabled", "--no-persist"]
        check = json.loads(run([*common, "--check"]).stdout)
        assert check["status"] == "ok"
        assert check["execution_enabled"] is False
        (root / "fixture.txt").write_text("installed-wheel-fixture\n", "utf-8")
        result = json.loads(run([*common, "--read", "fixture.txt"]).stdout)
        assert result["status"] == "ok"
        assert "installed-wheel-fixture" in json.dumps(result)
        print(version + ": clean installation, CLI check and file read passed.")


if __name__ == "__main__":
    main()
