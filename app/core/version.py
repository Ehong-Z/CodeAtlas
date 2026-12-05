"""Version identity comes from this checkout or its installed distribution."""
from importlib.metadata import Distribution
from pathlib import Path
import tomllib


def build_info():
    root = Path(__file__).resolve().parents[2]
    project = root / "pyproject.toml"
    if project.is_file():
        metadata = tomllib.loads(project.read_text("utf-8"))["project"]
        if metadata.get("name") == "codeatlas":
            return {"version": metadata["version"], "kind": "development", "source_revision": None, "source_sha256": None}
    owning = [Distribution.at(path) for path in root.glob("codeatlas-*.dist-info") if path.is_dir()]
    if len(owning) != 1 or owning[0].metadata["Name"] != "codeatlas":
        raise ValueError("build_distribution_missing")
    return {"version": owning[0].version, "kind": "installed", "source_revision": None, "source_sha256": None}
