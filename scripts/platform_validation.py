"""Run the platform sandbox validation contract on the current runner."""

import argparse
import json
from pathlib import Path

from app.execution.platform_probe import platform_report
from app.execution.local import LocalBackend
from app.execution.backend import UnavailableBackend


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--backend", choices=("unavailable", "local"), default="unavailable")
    args = parser.parse_args()
    backend = LocalBackend() if args.backend == "local" else UnavailableBackend()
    report = platform_report(backend)
    report["runner"] = "real-host"
    report["validation_contract"] = ["files", "network", "processes", "resources", "timeout", "cancellation", "cleanup"]
    path = Path(args.report).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if report["status"] != "ready" or not report.get("verified", False):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
