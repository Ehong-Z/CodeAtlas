"""Capture local startup facts for exported welcome screens without a model call.

Run with the project's Python environment before export_delivery.py. No session,
database, or container is created by this capture.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[2]
sys.path.insert(0, str(PROJECT))

from app.core.config import ConfigurationError, load_cli_settings
from app.execution.backend import UnavailableBackend
from app.execution.docker import DockerBackend
from app.tui.inspection import InspectionService
from app.tui.startup_status import startup_labels
from app.tui.text import safe_text


def capture():
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        settings = load_cli_settings({"workspace": str(PROJECT)}, cwd=PROJECT, default_persist=True)
    except ConfigurationError:
        return {
            "source": "local_configuration", "observedAt": observed_at,
            "workspace": str(PROJECT), "modelRequestMade": False,
            "sessionCreated": False, "containerStarted": False,
            "labels": {"model": "配置错误", "session": "未启动", "execution": "未检测"},
        }
    backend = (UnavailableBackend() if settings.sandbox_image_id is None else
               DockerBackend(settings.sandbox_image_id, executable=settings.docker_executable))
    # UnavailableBackend.check is a pure local result. Docker.check launches a
    # runtime probe, so only its configured identity is observed during export.
    observed = InspectionService(settings.workspace, config=settings.config, backend=backend).backend_status(
        check=isinstance(backend, UnavailableBackend))
    identity = observed.get("identity") or {}
    backend_facts = {"status": observed.get("status"), "checked": observed.get("checked", False),
                     "identity": {"name": safe_text(identity.get("name", ""))}}
    if "execution_enabled" in observed:
        backend_facts["execution_enabled"] = observed["execution_enabled"]
    labels = startup_labels(model_name=settings.config.model_name,
                            model_configured=bool(settings.config.model_endpoint),
                            session_status="not_started", backend=observed)
    return {
        "source": "local_configuration_and_backend_identity", "observedAt": observed_at,
        "workspace": str(settings.workspace), "modelRequestMade": False,
        "sessionCreated": False, "containerStarted": False,
        "model": {"name": safe_text(settings.config.model_name),
                  "configured": bool(settings.config.model_endpoint), "checked": False},
        "session": {"status": "not_started"}, "execution": backend_facts, "labels": labels,
    }


def main():
    snapshot = capture()
    (ROOT / "startup-observation.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"source": snapshot["source"], "observedAt": snapshot["observedAt"],
                      "labels": snapshot["labels"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
